"""HTML → page document (semantic HTML such as mammoth's DOCX output). Unknown tags keep their text."""

import re
import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser

from app.domains.knowledge_base.content.schema import JSON, Node, doc_from_blocks

VOID = frozenset({"br", "hr", "img", "meta", "link", "input", "col", "wbr", "source"})
SKIP = frozenset({"script", "style", "head", "title", "template", "noscript"})
BLOCK_TAGS = frozenset(
    {
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "ul",
        "ol",
        "li",
        "blockquote",
        "pre",
        "table",
        "hr",
        "div",
        "img",
    }
)
MARK_TAGS = {
    "strong": "bold",
    "b": "bold",
    "em": "italic",
    "i": "italic",
    "u": "underline",
    "s": "strike",
    "strike": "strike",
    "del": "strike",
    "code": "code",
}
_SPACE = re.compile(r"\s+")


@dataclass(slots=True)
class _El:
    tag: str
    attrs: dict[str, str]
    children: list[_El | str] = field(default_factory=list)


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _El("root", {})
        self.stack = [self.root]
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in SKIP:
            self.skipping += 1
            return
        if self.skipping:
            return
        element = _El(tag, {k: v or "" for k, v in attrs})
        self.stack[-1].children.append(element)
        if tag not in VOID:
            self.stack.append(element)

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP:
            self.skipping = max(0, self.skipping - 1)
            return
        if self.skipping:
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if not self.skipping and data:
            self.stack[-1].children.append(data)


def _file_id(src: str) -> str | None:
    if not src.startswith("kbfile:"):
        return None
    try:
        return str(uuid.UUID(src.removeprefix("kbfile:")))
    except ValueError:
        return None


class _Converter:
    def inline(
        self, items: list[_El | str], marks: tuple[str, ...] = (), href: str | None = None
    ) -> list[Node]:
        nodes: list[Node] = []
        for item in items:
            if isinstance(item, str):
                text = _SPACE.sub(" ", item)
                if text:
                    node: Node = {"type": "text", "text": text}
                    applied: list[JSON] = [{"type": m} for m in marks]
                    if href:
                        applied.append({"type": "link", "attrs": {"href": href}})
                    if applied:
                        node["marks"] = applied
                    nodes.append(node)
                continue
            if item.tag == "br":
                nodes.append({"type": "hardBreak"})
            elif item.tag in MARK_TAGS:
                mark = MARK_TAGS[item.tag]
                nodes.extend(self.inline(item.children, marks if mark in marks else (*marks, mark), href))
            elif item.tag == "a":
                link = item.attrs.get("href", "")
                safe = link if re.match(r"^(https?://|mailto:)", link, re.IGNORECASE) else href
                nodes.extend(self.inline(item.children, marks, safe))
            elif item.tag != "img":
                nodes.extend(self.inline(item.children, marks, href))
        return nodes

    def _images(self, items: list[_El | str]) -> list[Node]:
        result: list[Node] = []
        for item in items:
            if isinstance(item, str):
                continue
            if item.tag == "img":
                file_id = _file_id(item.attrs.get("src", ""))
                if file_id:
                    result.append(
                        {"type": "image", "attrs": {"fileId": file_id, "alt": item.attrs.get("alt") or None}}
                    )
            else:
                result.extend(self._images(item.children))
        return result

    def _text_block(
        self, element: _El, node_type: str = "paragraph", attrs: dict[str, JSON] | None = None
    ) -> list[Node]:
        content = _trim(self.inline(element.children))
        images = self._images(element.children)
        result: list[Node] = []
        if content or not images:
            block: Node = {"type": node_type, "content": list(content)}
            if attrs:
                block["attrs"] = attrs
            result.append(block)
        return result + images

    def blocks(self, items: list[_El | str]) -> list[Node]:
        result: list[Node] = []
        pending: list[_El | str] = []

        def flush() -> None:
            if pending:
                content = _trim(self.inline(pending))
                if content:
                    result.append({"type": "paragraph", "content": list(content)})
                result.extend(self._images(pending))
                pending.clear()

        for item in items:
            if isinstance(item, str) or item.tag not in BLOCK_TAGS:
                if isinstance(item, _El) and _has_block(item):
                    flush()
                    result.extend(self.blocks(item.children))
                else:
                    pending.append(item)
                continue
            flush()
            result.extend(self.block(item))
        flush()
        return result

    def block(self, element: _El) -> list[Node]:
        tag = element.tag
        if tag == "p":
            return self._text_block(element)
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            return self._text_block(element, "heading", {"level": min(int(tag[1]), 3)})
        if tag in ("ul", "ol"):
            items = [c for c in element.children if isinstance(c, _El) and c.tag == "li"]
            node: Node = {
                "type": "orderedList" if tag == "ol" else "bulletList",
                "content": [
                    {"type": "listItem", "content": self.blocks(li.children) or [{"type": "paragraph"}]}
                    for li in items
                ],
            }
            return [node] if items else []
        if tag == "li":
            return self.blocks(element.children)
        if tag == "blockquote":
            return [{"type": "blockquote", "content": self.blocks(element.children)}]
        if tag == "pre":
            text = _all_text(element).strip("\n")
            return [{"type": "codeBlock", "content": [{"type": "text", "text": text}] if text else []}]
        if tag == "hr":
            return [{"type": "horizontalRule"}]
        if tag == "img":
            return self._images([element])
        if tag == "table":
            return self._table(element)
        return self.blocks(element.children)

    def _table(self, element: _El) -> list[Node]:
        rows: list[JSON] = []
        for row in _find(element, "tr"):
            cells: list[JSON] = []
            for cell in row.children:
                if not isinstance(cell, _El) or cell.tag not in ("td", "th"):
                    continue
                content = self.blocks(cell.children) or [{"type": "paragraph"}]
                attrs: dict[str, JSON] = {}
                for key in ("colspan", "rowspan"):
                    value = cell.attrs.get(key, "")
                    if value.isdigit():
                        attrs[key] = int(value)
                cells.append(
                    {
                        "type": "tableHeader" if cell.tag == "th" else "tableCell",
                        "attrs": attrs,
                        "content": content,
                    }
                )
            if cells:
                rows.append({"type": "tableRow", "content": cells})
        return [{"type": "table", "content": rows}] if rows else []


def _find(element: _El, tag: str) -> list[_El]:
    found: list[_El] = []
    for child in element.children:
        if isinstance(child, _El):
            if child.tag == tag:
                found.append(child)
            elif child.tag != "table":
                found.extend(_find(child, tag))
    return found


def _has_block(element: _El) -> bool:
    return any(isinstance(c, _El) and (c.tag in BLOCK_TAGS or _has_block(c)) for c in element.children)


def _all_text(element: _El) -> str:
    return "".join(
        c if isinstance(c, str) else ("\n" if c.tag == "br" else _all_text(c)) for c in element.children
    )


def _trim(nodes: list[Node]) -> list[Node]:
    if nodes and nodes[0].get("type") == "text":
        nodes[0]["text"] = str(nodes[0]["text"]).lstrip()
        if not nodes[0]["text"]:
            nodes = nodes[1:]
    if nodes and nodes[-1].get("type") == "text":
        nodes[-1]["text"] = str(nodes[-1]["text"]).rstrip()
        if not nodes[-1]["text"]:
            nodes = nodes[:-1]
    return nodes


def parse(html: str) -> Node:
    builder = _Builder()
    builder.feed(html)
    builder.close()
    return doc_from_blocks(_Converter().blocks(builder.root.children))
