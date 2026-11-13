"""User attachments for the AI agent: images and documents.

Images are forwarded to the model as OpenAI ``image_url`` parts (base64 data
URLs). Documents are converted to plain text locally (PDF, Word, Excel,
PowerPoint, CSV and text-like files) and inlined into the user message, so
they work with any model that accepts the ``documents`` capability.

Which kinds a model accepts is configured per model in
``Settings.ai_model_capabilities``.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import logging
from dataclasses import dataclass, field
from typing import Any

from app.api.errors import ValidationError
from app.infrastructure.config import Settings

logger = logging.getLogger(__name__)

IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")

TEXT_EXTENSIONS = frozenset({
    "txt", "md", "markdown", "csv", "tsv", "json", "xml", "html", "htm",
    "yaml", "yml", "log", "ini", "sql",
})
OFFICE_EXTENSIONS = frozenset({"pdf", "docx", "xlsx", "xlsm", "pptx"})
DOCUMENT_EXTENSIONS = TEXT_EXTENSIONS | OFFICE_EXTENSIONS
IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "webp", "gif"})

_LEGACY_HINTS = {
    "doc": "docx", "xls": "xlsx", "ppt": "pptx", "rtf": "docx",
    "odt": "docx", "ods": "xlsx",
}


@dataclass
class Attachment:
    filename: str
    data: bytes


@dataclass
class ProcessedAttachments:
    """Attachments ready to be put into the first user message."""

    names: list[str] = field(default_factory=list)
    # Audit/event metadata only — never file content: {name, kind, size_bytes}.
    items: list[dict[str, Any]] = field(default_factory=list)
    documents: list[tuple[str, str]] = field(default_factory=list)  # (name, text)
    image_parts: list[dict[str, Any]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.names)


def _ext(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def classify(filename: str, data: bytes) -> str:
    """Return ``"images"`` or ``"documents"``; raise for unsupported files."""
    ext = _ext(filename)
    if ext in IMAGE_EXTENSIONS:
        if _sniff_image_mime(data) is None:
            raise ValidationError(
                f"'{filename}' is not a valid image (png, jpeg, webp or gif)",
                errors=[{"field": "files", "code": "INVALID_IMAGE"}],
            )
        return "images"
    if ext in DOCUMENT_EXTENSIONS:
        return "documents"
    hint = _LEGACY_HINTS.get(ext)
    suffix = f"; save it as .{hint} and upload again" if hint else ""
    raise ValidationError(
        f"File type of '{filename}' is not supported{suffix}",
        errors=[{"field": "files", "code": "UNSUPPORTED_FILE_TYPE"}],
    )


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("the PDF is password-protected")
    pages = []
    for number, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"[page {number}]\n{text}")
    return "\n\n".join(pages)


def _extract_docx(data: bytes) -> str:
    from docx import Document
    from docx.table import Table

    doc = Document(io.BytesIO(data))
    lines: list[str] = []
    for item in doc.iter_inner_content():
        if isinstance(item, Table):
            for row in item.rows:
                lines.append(" | ".join(cell.text.strip() for cell in row.cells))
        elif item.text.strip():
            lines.append(item.text)
    return "\n".join(lines)


def _extract_xlsx(data: bytes, limit: int) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out: list[str] = []
    size = 0
    try:
        for sheet in workbook.worksheets:
            out.append(f"[sheet {sheet.title}]")
            for row in sheet.iter_rows(values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                if not any(cells):
                    continue
                line = ",".join(_csv_cell(c) for c in cells).rstrip(",")
                out.append(line)
                size += len(line) + 1
                if size > limit:
                    return "\n".join(out)
    finally:
        workbook.close()
    return "\n".join(out)


def _csv_cell(value: str) -> str:
    buf = io.StringIO()
    csv.writer(buf).writerow([value])
    return buf.getvalue().rstrip("\r\n")


def _extract_pptx(data: bytes) -> str:
    from pptx import Presentation

    presentation = Presentation(io.BytesIO(data))
    slides = []
    for number, slide in enumerate(presentation.slides, start=1):
        parts = []
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                parts.append(shape.text_frame.text)
            elif getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    parts.append(" | ".join(cell.text.strip() for cell in row.cells))
        if parts:
            slides.append(f"[slide {number}]\n" + "\n".join(parts))
    return "\n\n".join(slides)


def extract_text(filename: str, data: bytes, *, max_chars: int) -> str:
    """Convert a document to plain text (blocking; run in a thread)."""
    ext = _ext(filename)
    try:
        if ext == "pdf":
            text = _extract_pdf(data)
        elif ext == "docx":
            text = _extract_docx(data)
        elif ext in ("xlsx", "xlsm"):
            text = _extract_xlsx(data, max_chars)
        elif ext == "pptx":
            text = _extract_pptx(data)
        else:
            text = _decode_text(data)
    except Exception as exc:
        logger.info("Could not read attachment %s: %s", filename, exc)
        raise ValidationError(
            f"Could not read '{filename}': {exc}",
            errors=[{"field": "files", "code": "UNREADABLE_FILE"}],
        ) from exc

    text = text.strip()
    if not text:
        return "(no extractable text — the document may be empty or scanned)"
    if len(text) > max_chars:
        return text[:max_chars] + f"\n…[truncated, {len(text) - max_chars} more characters]"
    return text


async def process_attachments(
    files: list[Attachment],
    *,
    capabilities: list[str],
    model: str,
    settings: Settings,
) -> ProcessedAttachments:
    """Validate ``files`` against the model's capabilities and prepare them.

    Raises ``ValidationError`` (422) for too many/large/empty files,
    unsupported or unreadable files, and kinds the model does not accept.
    """
    result = ProcessedAttachments()
    if not files:
        return result

    if len(files) > settings.ai_attachments_max_files:
        raise ValidationError(
            f"At most {settings.ai_attachments_max_files} files can be attached",
            errors=[{"field": "files", "code": "TOO_MANY_FILES"}],
        )

    for file in files:
        if not file.data:
            raise ValidationError(
                f"File '{file.filename}' is empty",
                errors=[{"field": "files", "code": "EMPTY_FILE"}],
            )
        if len(file.data) > settings.ai_attachment_max_file_size_bytes:
            raise ValidationError(
                f"File '{file.filename}' is too large "
                f"(max {settings.ai_attachment_max_file_size_bytes} bytes)",
                errors=[{"field": "files", "code": "FILE_TOO_LARGE"}],
            )

        kind = classify(file.filename, file.data)
        if kind not in capabilities:
            raise ValidationError(
                f"Model '{model}' does not accept {kind} ('{file.filename}'). "
                f"It accepts: {', '.join(capabilities)}",
                errors=[{"field": "files", "code": "UNSUPPORTED_BY_MODEL"}],
            )

        if kind == "images":
            mime = _sniff_image_mime(file.data)
            encoded = base64.b64encode(file.data).decode("ascii")
            result.image_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{encoded}"},
            })
        else:
            text = await asyncio.to_thread(
                extract_text,
                file.filename,
                file.data,
                max_chars=settings.ai_attachment_max_text_chars,
            )
            result.documents.append((file.filename, text))
        result.names.append(file.filename)
        result.items.append(
            {"name": file.filename, "kind": kind, "size_bytes": len(file.data)}
        )

    return result


def build_user_content(
    prompt: str, attachments: ProcessedAttachments | None
) -> str | list[dict[str, Any]]:
    """Build the first user message content: plain text, or parts with images."""
    if not attachments:
        return prompt

    text = prompt
    for name, doc_text in attachments.documents:
        safe_name = name.replace('"', "'")
        text += f'\n\n<attachment name="{safe_name}">\n{doc_text}\n</attachment>'

    if not attachments.image_parts:
        return text
    return [{"type": "text", "text": text}, *attachments.image_parts]
