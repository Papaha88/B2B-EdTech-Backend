"""Whitelist of the page schema (ProseMirror/Tiptap JSON) and its normaliser.

The editor and the collab service share the same schema (frontend `src/shared/kb-schema`). Everything that
reaches the server is normalised here: unknown nodes, marks and attributes are dropped, unsafe links are
removed, block ids are checked (missing or duplicate ids get a new one), and size/depth limits apply.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

type JSON = str | int | float | bool | None | list[JSON] | dict[str, JSON]
type Node = dict[str, JSON]

MAX_DEPTH = 32
MAX_NODES = 50_000
MAX_TEXT = 200_000
BLOCK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LANGUAGE_RE = re.compile(r"^[a-z0-9+#._-]{1,32}$")
SAFE_HREF_RE = re.compile(r"^(https?://|mailto:)", re.IGNORECASE)
CALLOUT_VARIANTS = ("info", "warning", "success", "danger")

BLOCK_CONTAINERS = frozenset({"doc", "blockquote", "listItem", "taskItem", "callout", "detailsContent"})
INLINE_CONTAINERS = frozenset({"paragraph", "heading", "detailsSummary"})
ID_TYPES = frozenset(
    {
        "paragraph",
        "heading",
        "bulletList",
        "orderedList",
        "listItem",
        "taskList",
        "taskItem",
        "blockquote",
        "codeBlock",
        "horizontalRule",
        "table",
        "image",
        "fileAttachment",
        "callout",
        "details",
        "docLink",
    }
)
BLOCK_TYPES = frozenset(
    {
        "paragraph",
        "heading",
        "bulletList",
        "orderedList",
        "taskList",
        "blockquote",
        "codeBlock",
        "horizontalRule",
        "table",
        "image",
        "fileAttachment",
        "callout",
        "details",
        "docLink",
    }
)
INLINE_TYPES = frozenset({"text", "hardBreak", "docMention"})
MARK_TYPES = frozenset({"bold", "italic", "underline", "strike", "code", "link"})


def new_block_id() -> str:
    return str(uuid.uuid4())


def _uuid(value: JSON) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _text(value: JSON, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned[:limit] if cleaned else None


def _int(value: JSON, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def _block_ref(value: JSON) -> str | None:
    return value if isinstance(value, str) and BLOCK_ID_RE.match(value) else None


def _attrs(node_type: str, raw: dict[str, JSON]) -> dict[str, JSON] | None:
    """Allowed attributes of a node; None means the node is invalid and must be dropped."""
    match node_type:
        case "heading":
            level = _int(raw.get("level"), 1, 3)
            return {"level": level or 2}
        case "orderedList":
            return {"start": _int(raw.get("start"), 1, 100_000) or 1}
        case "taskItem":
            return {"checked": raw.get("checked") is True}
        case "codeBlock":
            language = raw.get("language")
            ok = isinstance(language, str) and LANGUAGE_RE.match(language)
            return {"language": language if ok else None}
        case "tableCell" | "tableHeader":
            colwidth = raw.get("colwidth")
            widths = (
                [w for w in colwidth if isinstance(w, int) and not isinstance(w, bool) and 0 < w < 5000]
                if isinstance(colwidth, list)
                else []
            )
            return {
                "colspan": _int(raw.get("colspan"), 1, 50) or 1,
                "rowspan": _int(raw.get("rowspan"), 1, 500) or 1,
                "colwidth": widths or None,
            }
        case "image":
            file_id = _uuid(raw.get("fileId"))
            if file_id is None:
                return None
            return {"fileId": file_id, "alt": _text(raw.get("alt"), 500)}
        case "fileAttachment":
            file_id = _uuid(raw.get("fileId"))
            if file_id is None:
                return None
            return {
                "fileId": file_id,
                "name": _text(raw.get("name"), 255) or "file",
                "size": _int(raw.get("size"), 0, 2**40),
                "mime": _text(raw.get("mime"), 128),
            }
        case "callout":
            variant = raw.get("variant")
            return {"variant": variant if variant in CALLOUT_VARIANTS else "info"}
        case "details":
            return {"open": raw.get("open") is True}
        case "docLink" | "docMention":
            document_id = _uuid(raw.get("documentId"))
            if document_id is None:
                return None
            return {
                "documentId": document_id,
                "blockId": _block_ref(raw.get("blockId")),
                "label": _text(raw.get("label"), 255),
            }
    return {}


def _marks(raw: JSON) -> list[JSON]:
    if not isinstance(raw, list):
        return []
    marks: list[JSON] = []
    seen: set[str] = set()
    for mark in raw:
        if not isinstance(mark, dict):
            continue
        mark_type = mark.get("type")
        if not isinstance(mark_type, str) or mark_type not in MARK_TYPES or mark_type in seen:
            continue
        if mark_type == "link":
            attrs = mark.get("attrs")
            href = attrs.get("href") if isinstance(attrs, dict) else None
            if not isinstance(href, str) or not SAFE_HREF_RE.match(href.strip()) or len(href) > 2048:
                continue
            marks.append({"type": "link", "attrs": {"href": href.strip()}})
        else:
            marks.append({"type": mark_type})
        seen.add(mark_type)
    return marks


@dataclass(slots=True)
class _State:
    nodes: int = 0
    ids: set[str] = field(default_factory=set)


class Normalizer:
    def __init__(self) -> None:
        self.state = _State()

    def _id(self, raw: JSON) -> str:
        block_id = raw if isinstance(raw, str) and BLOCK_ID_RE.match(raw) else None
        if block_id is None or block_id in self.state.ids:
            block_id = new_block_id()
        self.state.ids.add(block_id)
        return block_id

    def _children(self, raw: JSON, convert: Callable[[JSON, int], list[Node]], depth: int) -> list[Node]:
        if not isinstance(raw, list):
            return []
        result: list[Node] = []
        for child in raw:
            result.extend(convert(child, depth + 1))
        return result

    def _make(self, node_type: str, raw: Node, content: list[Node] | None) -> Node:
        attrs_raw = raw.get("attrs")
        source = attrs_raw if isinstance(attrs_raw, dict) else {}
        attrs = _attrs(node_type, source) or {}
        if node_type in ID_TYPES:
            attrs = {"id": self._id(source.get("id")), **attrs}
        node: Node = {"type": node_type}
        if attrs:
            node["attrs"] = attrs
        if content is not None:
            node["content"] = list(content)
        return node

    def inline(self, raw: JSON, depth: int) -> list[Node]:
        if not isinstance(raw, dict) or depth > MAX_DEPTH:
            return []
        self.state.nodes += 1
        if self.state.nodes > MAX_NODES:
            return []
        node_type = raw.get("type")
        if node_type == "text":
            text = raw.get("text")
            if not isinstance(text, str) or not text:
                return []
            node: Node = {"type": "text", "text": text[:MAX_TEXT]}
            marks = _marks(raw.get("marks"))
            if marks:
                node["marks"] = marks
            return [node]
        if node_type == "hardBreak":
            return [{"type": "hardBreak"}]
        if node_type == "docMention":
            attrs_raw = raw.get("attrs")
            attrs = _attrs("docMention", attrs_raw if isinstance(attrs_raw, dict) else {})
            return [{"type": "docMention", "attrs": attrs}] if attrs else []
        return []

    def _inline_content(self, raw: Node, depth: int) -> list[Node]:
        return self._children(raw.get("content"), self.inline, depth)

    def _summary_content(self, raw: Node, depth: int) -> list[Node]:
        """A toggle summary holds unmarked text only (mentions become their label)."""
        parts: list[str] = []
        for node in self._inline_content(raw, depth):
            if node.get("type") == "text":
                parts.append(str(node.get("text")))
            elif node.get("type") == "docMention":
                label = attr(node, "label")
                parts.append(str(label) if label else "")
        text = "".join(parts)[:MAX_TEXT]
        return [{"type": "text", "text": text}] if text else []

    def _plain_text_content(self, raw: Node) -> list[Node]:
        parts: list[str] = []
        content = raw.get("content")
        for child in content if isinstance(content, list) else []:
            if isinstance(child, dict) and isinstance(child.get("text"), str):
                parts.append(str(child["text"]))
        text = "".join(parts)[:MAX_TEXT]
        return [{"type": "text", "text": text}] if text else []

    def _blocks(self, raw: Node, depth: int, *, ensure: bool) -> list[Node]:
        blocks = self._children(raw.get("content"), self.block, depth)
        if ensure and not blocks:
            blocks = [self._make("paragraph", {}, [])]
        return blocks

    def _typed_children(self, raw: Node, child_type: str, depth: int) -> list[Node]:
        content = raw.get("content")
        result: list[Node] = []
        for child in content if isinstance(content, list) else []:
            if isinstance(child, dict) and child.get("type") == child_type:
                result.extend(self.block(child, depth + 1))
        return result

    def block(self, raw: JSON, depth: int) -> list[Node]:
        if not isinstance(raw, dict) or depth > MAX_DEPTH:
            return []
        self.state.nodes += 1
        if self.state.nodes > MAX_NODES:
            return []
        node_type = raw.get("type")
        if not isinstance(node_type, str):
            return []
        match node_type:
            case "paragraph" | "heading":
                return [self._make(node_type, raw, self._inline_content(raw, depth))]
            case "detailsSummary":
                return [self._make(node_type, raw, self._summary_content(raw, depth))]
            case "blockquote" | "callout" | "detailsContent":
                return [self._make(node_type, raw, self._blocks(raw, depth, ensure=True))]
            case "listItem" | "taskItem":
                blocks = self._blocks(raw, depth, ensure=True)
                if blocks[0].get("type") != "paragraph":
                    blocks.insert(0, self._make("paragraph", {}, []))
                return [self._make(node_type, raw, blocks)]
            case "bulletList" | "orderedList":
                items = self._typed_children(raw, "listItem", depth)
                return [self._make(node_type, raw, items)] if items else []
            case "taskList":
                items = self._typed_children(raw, "taskItem", depth)
                return [self._make(node_type, raw, items)] if items else []
            case "codeBlock":
                return [self._make(node_type, raw, self._plain_text_content(raw))]
            case "horizontalRule":
                return [self._make(node_type, raw, None)]
            case "image" | "fileAttachment" | "docLink":
                attrs_raw = raw.get("attrs")
                if _attrs(node_type, attrs_raw if isinstance(attrs_raw, dict) else {}) is None:
                    return []
                return [self._make(node_type, raw, None)]
            case "table":
                rows = self._typed_children(raw, "tableRow", depth)
                return [self._make(node_type, raw, rows)] if rows else []
            case "tableRow":
                content = raw.get("content")
                cells: list[Node] = []
                for child in content if isinstance(content, list) else []:
                    if isinstance(child, dict) and child.get("type") in ("tableCell", "tableHeader"):
                        cells.extend(self.block(child, depth + 1))
                return [self._make(node_type, raw, cells)] if cells else []
            case "tableCell" | "tableHeader":
                return [self._make(node_type, raw, self._blocks(raw, depth, ensure=True))]
            case "details":
                summary = self._typed_children(raw, "detailsSummary", depth)[:1] or [
                    self._make("detailsSummary", {}, [])
                ]
                body = self._typed_children(raw, "detailsContent", depth)[:1] or [
                    self._make("detailsContent", {}, [self._make("paragraph", {}, [])])
                ]
                return [self._make(node_type, raw, [*summary, *body])]
        return []

    def doc(self, raw: JSON) -> Node:
        source: Node = raw if isinstance(raw, dict) else {}
        blocks = self._blocks(source, 0, ensure=True)
        return {"type": "doc", "content": list(blocks)}


def normalize_doc(raw: JSON) -> Node:
    """A valid page document for any input (an empty page for garbage)."""
    return Normalizer().doc(raw)


def empty_doc() -> Node:
    return normalize_doc(None)


def doc_from_blocks(blocks: list[Node]) -> Node:
    return normalize_doc({"type": "doc", "content": list(blocks)})


def top_blocks(doc: Node) -> list[Node]:
    content = doc.get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def block_id(node: Node) -> str | None:
    attrs = node.get("attrs")
    value = attrs.get("id") if isinstance(attrs, dict) else None
    return value if isinstance(value, str) else None


def children(node: Node) -> list[Node]:
    content = node.get("content")
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def attr(node: Node, name: str) -> JSON:
    attrs = node.get("attrs")
    return attrs.get(name) if isinstance(attrs, dict) else None


def walk(node: Node) -> list[Node]:
    """Every node of a subtree, depth first."""
    result: list[Node] = [node]
    for child in children(node):
        result.extend(walk(child))
    return result


def file_ids(doc: Node) -> set[str]:
    return {
        str(attr(n, "fileId"))
        for n in walk(doc)
        if n.get("type") in ("image", "fileAttachment") and attr(n, "fileId")
    }
