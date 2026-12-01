"""Markdown → page document. Used for imported .md files and for blocks written by the AI.

CommonMark + GFM tables and strikethrough, task lists (`- [ ]`), Obsidian callouts (`> [!info]`) and
toggles (`> [!toggle] Summary`), wiki links `[[Title]]` / `[[doc:<id>|Title]]`, embeds `![[doc:<id>]]` and
`![[file:<id>|name]]`, images `![alt](kbfile:<id>)`. Raw HTML is treated as text; external images are not
downloaded (their link is kept as text).
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

from app.domains.knowledge_base.content.schema import JSON, Node, doc_from_blocks

_WIKI = re.compile(r"!?\[\[([^\[\]\n|]{1,300})(?:\|([^\[\]\n]{0,300}))?\]\]")
_TASK = re.compile(r"^\[([ xX])\]\s+")
_CALLOUT = re.compile(r"^\[!([A-Za-z-]+)\][ \t]*")
_CALLOUT_TITLE = re.compile(r"^([ \t]*>[ \t]*)\[!([A-Za-z-]+)\][ \t]+(\S[^\n]*)$", re.MULTILINE)
CALLOUT_KINDS = {
    "info": "info",
    "note": "info",
    "tip": "info",
    "abstract": "info",
    "question": "info",
    "warning": "warning",
    "caution": "warning",
    "important": "warning",
    "attention": "warning",
    "success": "success",
    "check": "success",
    "done": "success",
    "danger": "danger",
    "error": "danger",
    "bug": "danger",
    "failure": "danger",
}

type TitleResolver = Callable[[str], str | None]


def _wikilink_rule(state: StateInline, silent: bool) -> bool:
    match = _WIKI.match(state.src, state.pos)
    if match is None:
        return False
    if not silent:
        token = state.push("wikilink", "", 0)
        token.meta = {
            "embed": match.group(0).startswith("!"),
            "target": match.group(1).strip(),
            "alias": (match.group(2) or "").strip(),
        }
    state.pos = match.end()
    return True


def _parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
    md.inline.ruler.before("link", "wikilink", _wikilink_rule)
    return md


_MD = _parser()


def wiki_titles(text: str) -> set[str]:
    """Titles referenced as `[[Title]]` (not `[[doc:<id>]]`) — to be resolved before parsing."""
    return {
        m.group(1).strip()
        for m in _WIKI.finditer(text)
        if not m.group(1).strip().startswith(("doc:", "file:"))
    }


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


@dataclass(slots=True)
class _Tree:
    token: Token | None
    items: list[_Tree | Token] = field(default_factory=list)


def _tree(tokens: list[Token]) -> _Tree:
    root = _Tree(None)
    stack = [root]
    for token in tokens:
        if token.nesting == 1:
            node = _Tree(token)
            stack[-1].items.append(node)
            stack.append(node)
        elif token.nesting == -1:
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].items.append(token)
    return root


class _Converter:
    def __init__(self, resolve: TitleResolver | None) -> None:
        self.resolve = resolve

    # ---------------------------------------------------------------- inline

    def inline(self, token: Token) -> tuple[list[Node], list[Node]]:
        """Inline nodes and block nodes that must be lifted out of the paragraph (images, embeds)."""
        nodes: list[Node] = []
        lifted: list[Node] = []
        marks: list[str] = []
        links: list[str | None] = []

        def push_text(text: str) -> None:
            if not text:
                return
            node: Node = {"type": "text", "text": text}
            applied: list[JSON] = [{"type": m} for m in marks]
            href = next((h for h in reversed(links) if h), None)
            if href:
                applied.append({"type": "link", "attrs": {"href": href}})
            if applied:
                node["marks"] = applied
            nodes.append(node)

        for child in token.children or []:
            match child.type:
                case "text":
                    push_text(child.content)
                case "softbreak":
                    push_text(" ")
                case "hardbreak":
                    nodes.append({"type": "hardBreak"})
                case "strong_open":
                    marks.append("bold")
                case "em_open":
                    marks.append("italic")
                case "s_open":
                    marks.append("strike")
                case "strong_close" | "em_close" | "s_close":
                    if marks:
                        marks.pop()
                case "code_inline":
                    marks.append("code")
                    push_text(child.content)
                    marks.pop()
                case "link_open":
                    href = str(child.attrs.get("href") or "")
                    links.append(href if re.match(r"^(https?://|mailto:)", href, re.IGNORECASE) else None)
                case "link_close":
                    if links:
                        links.pop()
                case "image":
                    src = str(child.attrs.get("src") or "")
                    alt = child.content or ""
                    file_id = _uuid(src.removeprefix("kbfile:")) if src.startswith("kbfile:") else None
                    if file_id:
                        lifted.append({"type": "image", "attrs": {"fileId": file_id, "alt": alt or None}})
                    else:
                        push_text(f"{alt} ({src})" if alt else src)
                case "wikilink":
                    self._wikilink(child.meta, nodes, lifted, push_text)
                case "html_inline":
                    push_text(child.content)
        return nodes, lifted

    def _wikilink(
        self,
        meta: dict[str, object],
        nodes: list[Node],
        lifted: list[Node],
        push_text: Callable[[str], None],
    ) -> None:
        target = str(meta.get("target") or "")
        alias = str(meta.get("alias") or "")
        embed = meta.get("embed") is True
        if target.startswith("file:"):
            file_id = _uuid(target.removeprefix("file:"))
            if file_id and embed:
                lifted.append(
                    {"type": "fileAttachment", "attrs": {"fileId": file_id, "name": alias or "file"}}
                )
            else:
                push_text(alias or target)
            return
        document_id = _uuid(target.removeprefix("doc:")) if target.startswith("doc:") else None
        if document_id is None and self.resolve is not None and not target.startswith("doc:"):
            document_id = self.resolve(target)
        if document_id is None:
            push_text(f"[[{target}{'|' + alias if alias else ''}]]")
            return
        label = alias or (target if not target.startswith("doc:") else "")
        attrs: dict[str, JSON] = {"documentId": document_id, "label": label or None}
        if embed:
            lifted.append({"type": "docLink", "attrs": attrs})
        else:
            nodes.append({"type": "docMention", "attrs": attrs})

    # ---------------------------------------------------------------- blocks

    def _paragraph(
        self, tree: _Tree, node_type: str = "paragraph", attrs: dict[str, JSON] | None = None
    ) -> list[Node]:
        inline = next((i for i in tree.items if isinstance(i, Token) and i.type == "inline"), None)
        nodes, lifted = self.inline(inline) if inline else ([], [])
        result: list[Node] = []
        if nodes or not lifted:
            block: Node = {"type": node_type, "content": list(nodes)}
            if attrs:
                block["attrs"] = attrs
            result.append(block)
        return result + lifted

    def blocks(self, tree: _Tree) -> list[Node]:
        result: list[Node] = []
        for item in tree.items:
            if isinstance(item, Token):
                result.extend(self._leaf(item))
            else:
                result.extend(self._container(item))
        return result

    def _leaf(self, token: Token) -> list[Node]:
        match token.type:
            case "fence" | "code_block":
                language = (token.info or "").strip().split(" ")[0].lower() or None
                content = token.content.rstrip("\n")
                text: list[JSON] = [{"type": "text", "text": content}] if content else []
                return [{"type": "codeBlock", "attrs": {"language": language}, "content": text}]
            case "hr":
                return [{"type": "horizontalRule"}]
            case "html_block":
                text_content = token.content.strip()
                return (
                    [{"type": "paragraph", "content": [{"type": "text", "text": text_content}]}]
                    if text_content
                    else []
                )
        return []

    def _container(self, tree: _Tree) -> list[Node]:
        token = tree.token
        if token is None:
            return self.blocks(tree)
        match token.type:
            case "paragraph_open":
                return self._paragraph(tree)
            case "heading_open":
                level = min(int(token.tag[1:]), 3) if token.tag[1:].isdigit() else 2
                return self._paragraph(tree, "heading", {"level": level})
            case "bullet_list_open" | "ordered_list_open":
                return [self._list(tree)]
            case "blockquote_open":
                return [self._quote(tree)]
            case "table_open":
                return [self._table(tree)]
        return self.blocks(tree)

    def _list(self, tree: _Tree) -> Node:
        token = tree.token
        ordered = token is not None and token.type == "ordered_list_open"
        items = [i for i in tree.items if isinstance(i, _Tree)]
        contents = [self.blocks(item) for item in items]
        checks: list[bool | None] = []
        for content in contents:
            first = content[0] if content else None
            first_children = first.get("content") if first and first.get("type") == "paragraph" else None
            text_node = first_children[0] if isinstance(first_children, list) and first_children else None
            text = text_node.get("text") if isinstance(text_node, dict) else None
            match = _TASK.match(text) if isinstance(text, str) else None
            checks.append(match.group(1).lower() == "x" if match else None)
        if items and not ordered and all(c is not None for c in checks):
            for content in contents:
                first_children = content[0]["content"]
                if isinstance(first_children, list) and isinstance(first_children[0], dict):
                    text_node = first_children[0]
                    text_node["text"] = _TASK.sub("", str(text_node.get("text") or ""), count=1)
                    if not text_node["text"]:
                        first_children.pop(0)
            return {
                "type": "taskList",
                "content": [
                    {"type": "taskItem", "attrs": {"checked": bool(c)}, "content": list(content)}
                    for c, content in zip(checks, contents, strict=True)
                ],
            }
        node: Node = {
            "type": "orderedList" if ordered else "bulletList",
            "content": [{"type": "listItem", "content": list(content)} for content in contents],
        }
        if ordered and token is not None:
            start = token.attrs.get("start")
            node["attrs"] = {
                "start": int(start) if isinstance(start, (int, str)) and str(start).isdigit() else 1
            }
        return node

    def _quote(self, tree: _Tree) -> Node:
        content = self.blocks(tree)
        first = content[0] if content else None
        first_children = first.get("content") if first and first.get("type") == "paragraph" else None
        text_node = first_children[0] if isinstance(first_children, list) and first_children else None
        text = text_node.get("text") if isinstance(text_node, dict) else None
        match = _CALLOUT.match(text) if isinstance(text, str) else None
        kind = match.group(1).lower() if match else None
        if match is None or kind is None or (kind != "toggle" and kind not in CALLOUT_KINDS):
            return {"type": "blockquote", "content": list(content)}
        assert isinstance(text_node, dict) and isinstance(first_children, list) and first is not None
        text_node["text"] = str(text_node.get("text") or "")[match.end() :]
        if not text_node["text"]:
            first_children.pop(0)
        if kind == "toggle":
            summary = list(first_children)
            body = content[1:] or [{"type": "paragraph", "content": []}]
            return {
                "type": "details",
                "content": [
                    {"type": "detailsSummary", "content": summary},
                    {"type": "detailsContent", "content": list(body)},
                ],
            }
        body = [b for b in content if b is not first or first_children]
        return {"type": "callout", "attrs": {"variant": CALLOUT_KINDS[kind]}, "content": list(body)}

    def _table(self, tree: _Tree) -> Node:
        rows: list[JSON] = []
        for section in tree.items:
            if not isinstance(section, _Tree):
                continue
            for row in section.items:
                if not isinstance(row, _Tree):
                    continue
                cells: list[JSON] = []
                for cell in row.items:
                    if not isinstance(cell, _Tree) or cell.token is None:
                        continue
                    cell_type = "tableHeader" if cell.token.type == "th_open" else "tableCell"
                    cells.append({"type": cell_type, "content": self._paragraph(cell)})
                if cells:
                    rows.append({"type": "tableRow", "content": cells})
        return {"type": "table", "content": rows}


def _titled_callouts(text: str) -> str:
    """`> [!warning] Title` → the title becomes its own bold paragraph of the callout (toggles keep it)."""

    def split(m: re.Match[str]) -> str:
        if m.group(2).lower() == "toggle":
            return m.group(0)
        return f"{m.group(1)}[!{m.group(2)}] **{m.group(3).strip()}**\n{m.group(1).rstrip()}"

    return _CALLOUT_TITLE.sub(split, text)


def parse_blocks(text: str, resolve: TitleResolver | None = None) -> list[Node]:
    """Raw (not yet normalised) blocks of a Markdown text."""
    return _Converter(resolve).blocks(_tree(_MD.parse(_titled_callouts(text))))


def parse(text: str, resolve: TitleResolver | None = None) -> Node:
    return doc_from_blocks(parse_blocks(text, resolve))
