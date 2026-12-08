"""Uploads → documents. DOCX, Markdown and text become editable pages; PDF (and other office formats) stay
files with their text extracted for search and the AI. The original is always kept as the source file."""

import io
import re
import uuid
from dataclasses import dataclass, field
from pathlib import PurePath

import anyio.to_thread
import mammoth
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import KBDocumentKind, KBFileRole, KBVersionReason
from app.db.models import KBDocument, KBSpace
from app.domains.ai import attachments
from app.domains.knowledge_base import contents, documents, files, links, special_spaces
from app.domains.knowledge_base.content import html, markdown
from app.domains.knowledge_base.content.schema import Node, doc_from_blocks
from app.domains.knowledge_base.tracking import track
from app.domains.lessons.service import sniff_image

MARKDOWN_SUFFIXES = {".md", ".markdown"}
_PAGE_MARKER = re.compile(r"^--- page \d+ ---$", re.MULTILINE)
_SENTENCE_END = re.compile(r"[.!?:;»\"]$")


@dataclass(slots=True)
class _Image:
    id: uuid.UUID
    content: bytes
    filename: str


@dataclass(slots=True)
class _Docx:
    images: list[_Image] = field(default_factory=list)


def _docx_html(content: bytes, state: _Docx) -> tuple[str, list[str]]:
    def convert(image: mammoth.documents.Image) -> dict[str, str]:
        with image.open() as stream:
            data = stream.read()
        if sniff_image(data) is None:
            return {"src": ""}
        image_id = uuid.uuid4()
        state.images.append(_Image(image_id, data, f"image-{len(state.images) + 1}"))
        return {"src": f"kbfile:{image_id}"}

    result = mammoth.convert_to_html(
        io.BytesIO(content),
        convert_image=mammoth.images.img_element(convert),
        style_map="u => u\nstrike => s",
    )
    return result.value, [m.message for m in result.messages]


def text_blocks(text: str) -> list[Node]:
    """Plain text → paragraphs split on blank lines (line breaks inside a paragraph are kept)."""
    blocks: list[Node] = []
    for chunk in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = [line.rstrip() for line in chunk.strip("\n").split("\n")]
        if not any(lines):
            continue
        content: list[Node] = []
        for index, line in enumerate(lines):
            if index:
                content.append({"type": "hardBreak"})
            if line:
                content.append({"type": "text", "text": line})
        blocks.append({"type": "paragraph", "content": list(content)})
    return blocks


def pdf_blocks(text: str) -> list[Node]:
    """Best effort: extracted PDF text → paragraphs (line wraps joined, hyphenation removed). Tables and
    columns are not reconstructed."""
    blocks: list[Node] = []
    for page in _PAGE_MARKER.split(text):
        paragraph: list[str] = []
        lines = [line.strip() for line in page.split("\n")]
        for index, line in enumerate(lines):
            if line:
                if paragraph and paragraph[-1].endswith("-") and line[:1].islower():
                    paragraph[-1] = paragraph[-1][:-1] + line
                else:
                    paragraph.append(line)
            following = lines[index + 1] if index + 1 < len(lines) else ""
            ends = not line or not following or (_SENTENCE_END.search(line) and following[:1].isupper())
            if ends and paragraph:
                joined = " ".join(paragraph)
                blocks.append({"type": "paragraph", "content": [{"type": "text", "text": joined}]})
                paragraph = []
    return blocks


def _title(filename: str) -> str:
    stem = PurePath(filename).stem.strip()
    return stem[:255] or "Без названия"


@dataclass(frozen=True, slots=True)
class Imported:
    document: KBDocument
    note: str | None


async def markdown_page(session: AsyncSession, space_id: uuid.UUID, text: str) -> Node:
    """A page from Markdown; [[Title]] links resolve to documents of the same space."""
    resolved = await documents.resolve_titles(session, space_id, markdown.wiki_titles(text))
    return markdown.parse(text, lambda t: resolved.get(t.lower()))


async def import_file(
    session: AsyncSession,
    user: CurrentUser,
    space: KBSpace,
    *,
    filename: str,
    content: bytes,
    parent_id: uuid.UUID | None,
    related_ids: list[uuid.UUID],
    title: str | None = None,
) -> Imported:
    files.check_size(content)
    if sniff_image(content) is not None:
        raise ValidationError.single(
            "file", "UNSUPPORTED_FILE_FORMAT", "Images are inserted into a page, not imported as documents"
        )
    detected = attachments.detect(filename, content)
    suffix = PurePath(filename).suffix.lower()
    name = (title or "").strip() or _title(filename)
    note: str | None = None
    doc: Node | None = None
    images: list[_Image] = []
    if detected.file_format == "docx":
        state = _Docx()
        try:
            converted, messages = await anyio.to_thread.run_sync(_docx_html, content, state)
        except Exception as exc:
            raise ValidationError.single(
                "file", "CONVERSION_FAILED", f"The DOCX file could not be read: {type(exc).__name__}"
            ) from exc
        doc = html.parse(converted)
        images = state.images
        note = "; ".join(dict.fromkeys(messages))[:500] or None
    elif detected.file_format == "txt":
        text = content.decode("utf-8-sig", "replace")
        if suffix in MARKDOWN_SUFFIXES:
            doc = await markdown_page(session, space.id, text)
        else:
            doc = doc_from_blocks(text_blocks(text))
    kind = KBDocumentKind.page if doc is not None else KBDocumentKind.file
    extracted, extraction_note = (None, None)
    if kind == KBDocumentKind.file:
        extracted, extraction_note = await attachments.extract_text(detected.file_format, content)
        note = extraction_note
    document = await documents.create(
        session,
        user,
        space,
        parent_id=parent_id,
        title=name,
        kind=kind,
        doc=doc,
        reason=KBVersionReason.import_ if doc is not None else None,
        event_payload={"source_format": detected.file_format},
    )
    await files.save(
        session,
        document=document,
        filename=filename,
        content=content,
        role=KBFileRole.source,
        uploaded_by=user.id,
        detected=detected,
        extracted_text=extracted,
        extraction_note=note,
    )
    for image in images:
        await files.save(
            session,
            document=document,
            filename=image.filename,
            content=image.content,
            role=KBFileRole.inline,
            uploaded_by=user.id,
            file_id=image.id,
        )
    for related_id in dict.fromkeys(related_ids):
        await links.add_relation(session, user, document, related_id)
    return Imported(document=document, note=note)


async def convert_to_page(session: AsyncSession, user: CurrentUser, document: KBDocument) -> str | None:
    """Turn a PDF file document into an editable page in place: id, links and rights stay; the PDF stays
    the source file."""
    if document.kind != KBDocumentKind.file:
        raise ConflictError("The document is already a page", code="ALREADY_PAGE")
    source = await files.source_file(session, document.id)
    if source is None or source.file_format != "pdf":
        raise ConflictError("Only PDF documents can be converted", code="NOT_CONVERTIBLE")
    text = await files.extracted_text(session, source.id)
    blocks = pdf_blocks(text)
    if not blocks:
        raise ConflictError("The PDF has no text layer (scanned document)", code="NO_TEXT_LAYER")
    document.kind = KBDocumentKind.page
    await contents.set_content(
        session, document, doc_from_blocks(blocks), actor_id=user.id, reason=KBVersionReason.convert
    )
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.document.converted",
        target_type="kb_document",
        target_id=document.id,
        payload={"document_id": document.id, "space_id": document.space_id, "source_file_id": source.id},
        changes={"title": document.title},
        private=await special_spaces.is_personal(session, document.space_id),
    )
    return "Конвертация PDF приблизительная: таблицы и колонки могут потребовать правки"
