"""Page document → plain text (search index, previews) and → Markdown (what the AI reads).

Markdown extensions understood by `markdown.parse` on the way back:
`[[doc:<id>|Title]]` mention, `![[doc:<id>|Title]]` document card, `![[file:<id>|name]]` attachment,
`![alt](kbfile:<id>)` image, `> [!info]` callout (info/warning/success/danger), `> [!toggle] Summary` toggle.
"""

import re

from app.domains.knowledge_base.content.schema import Node, attr, block_id, children, top_blocks

_ESCAPE = re.compile(r"([\\`*_\[\]~|])")


def _escape(text: str) -> str:
    return _ESCAPE.sub(r"\\\1", text)


def _label(node: Node) -> str:
    label = attr(node, "label")
    return str(label) if label else "документ"


# ------------------------------------------------------------------ plain text


def inline_text(node: Node) -> str:
    parts: list[str] = []
    for child in children(node):
        match child.get("type"):
            case "text":
                parts.append(str(child.get("text") or ""))
            case "hardBreak":
                parts.append("\n")
            case "docMention":
                parts.append(_label(child))
    return "".join(parts)


def block_text(node: Node) -> str:
    """Text of a block and everything inside it."""
    node_type = node.get("type")
    match node_type:
        case "paragraph" | "heading" | "detailsSummary":
            return inline_text(node)
        case "codeBlock":
            return inline_text(node)
        case "image":
            alt = attr(node, "alt")
            return f"[Изображение: {alt}]" if alt else ""
        case "fileAttachment":
            return f"[Файл: {attr(node, 'name')}]"
        case "docLink":
            return f"[Документ: {_label(node)}]"
        case "horizontalRule":
            return ""
        case "table":
            rows = []
            for row in children(node):
                rows.append(" | ".join(block_text(cell).replace("\n", " ") for cell in children(row)))
            return "\n".join(rows)
        case "taskItem":
            mark = "[x]" if attr(node, "checked") else "[ ]"
            return f"{mark} " + "\n".join(t for t in (block_text(c) for c in children(node)) if t)
        case "listItem":
            return "- " + "\n".join(t for t in (block_text(c) for c in children(node)) if t)
    return "\n".join(t for t in (block_text(c) for c in children(node)) if t)


def plain_text(doc: Node) -> str:
    return "\n\n".join(t for t in (block_text(b) for b in top_blocks(doc)) if t.strip())


# ------------------------------------------------------------------ markdown


def inline_markdown(node: Node) -> str:
    parts: list[str] = []
    for child in children(node):
        match child.get("type"):
            case "text":
                text = str(child.get("text") or "")
                mark_types = []
                href = None
                marks = child.get("marks")
                for mark in marks if isinstance(marks, list) else []:
                    if isinstance(mark, dict):
                        mark_types.append(mark.get("type"))
                        if mark.get("type") == "link":
                            href = attr(mark, "href")
                if "code" in mark_types:
                    rendered = f"`{text.replace('`', '')}`"
                else:
                    rendered = _escape(text)
                    if "bold" in mark_types:
                        rendered = f"**{rendered}**"
                    if "italic" in mark_types:
                        rendered = f"*{rendered}*"
                    if "strike" in mark_types:
                        rendered = f"~~{rendered}~~"
                if href:
                    rendered = f"[{rendered}]({href})"
                parts.append(rendered)
            case "hardBreak":
                parts.append("  \n")
            case "docMention":
                parts.append(f"[[doc:{attr(child, 'documentId')}|{_label(child)}]]")
    return "".join(parts)


def _indent(text: str, prefix: str, first: str | None = None) -> str:
    lines = text.split("\n")
    head = first if first is not None else prefix
    return "\n".join([head + lines[0], *[(prefix + line) if line else prefix.rstrip() for line in lines[1:]]])


def _list_item(node: Node, marker: str) -> str:
    body = "\n".join(block_markdown(c) for c in children(node)) or ""
    return _indent(body, " " * len(marker), marker)


def block_markdown(node: Node) -> str:
    node_type = node.get("type")
    match node_type:
        case "paragraph" | "detailsSummary":
            return inline_markdown(node)
        case "heading":
            level = attr(node, "level")
            return "#" * (level if isinstance(level, int) else 2) + " " + inline_markdown(node)
        case "bulletList":
            return "\n".join(_list_item(item, "- ") for item in children(node))
        case "orderedList":
            start = attr(node, "start")
            first = start if isinstance(start, int) else 1
            return "\n".join(_list_item(item, f"{first + i}. ") for i, item in enumerate(children(node)))
        case "taskList":
            return "\n".join(
                _list_item(item, "- [x] " if attr(item, "checked") else "- [ ] ") for item in children(node)
            )
        case "blockquote":
            return _indent("\n\n".join(block_markdown(c) for c in children(node)), "> ")
        case "callout":
            body = "\n\n".join(block_markdown(c) for c in children(node))
            return f"> [!{attr(node, 'variant') or 'info'}]\n" + _indent(body, "> ")
        case "details":
            parts = children(node)
            summary = inline_markdown(parts[0]) if parts else ""
            body = "\n\n".join(block_markdown(c) for c in children(parts[1])) if len(parts) > 1 else ""
            return f"> [!toggle] {summary}\n" + _indent(body, "> ")
        case "codeBlock":
            language = attr(node, "language") or ""
            return f"```{language}\n{inline_text(node)}\n```"
        case "horizontalRule":
            return "---"
        case "image":
            alt = str(attr(node, "alt") or "").replace("]", "")
            return f"![{alt}](kbfile:{attr(node, 'fileId')})"
        case "fileAttachment":
            return f"![[file:{attr(node, 'fileId')}|{attr(node, 'name')}]]"
        case "docLink":
            return f"![[doc:{attr(node, 'documentId')}|{_label(node)}]]"
        case "table":
            rows = children(node)
            if not rows:
                return ""
            cells = [
                [
                    " ".join(block_markdown(p) for p in children(cell)).replace("\n", " ").strip() or " "
                    for cell in children(row)
                ]
                for row in rows
            ]
            width = max(len(r) for r in cells)
            cells = [r + [" "] * (width - len(r)) for r in cells]
            lines = ["| " + " | ".join(cells[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
            lines.extend("| " + " | ".join(r) + " |" for r in cells[1:])
            return "\n".join(lines)
    return "\n\n".join(block_markdown(c) for c in children(node))


def markdown(doc: Node) -> str:
    return "\n\n".join(block_markdown(b) for b in top_blocks(doc))


def blocks_with_ids(doc: Node) -> str:
    """Markdown with an id marker before every top-level block — the page as the AI sees it."""
    parts = []
    for block in top_blocks(doc):
        parts.append(f"<!-- block:{block_id(block)} -->\n{block_markdown(block)}")
    return "\n\n".join(parts)
