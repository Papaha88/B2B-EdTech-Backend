"""Agent attachments: format detection by content, text extraction (PDF, OOXML, ODF, RTF, text), storage."""

import base64
import hashlib
import io
import re
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.etree.ElementTree import Element

import anyio
import anyio.to_thread
from defusedxml import ElementTree

from app.config import get_settings
from app.core.errors import ValidationError, field_error
from app.domains.lessons.service import IMAGE_SIGNATURES, sniff_image

MAX_UNZIPPED_BYTES = 80 * 1024 * 1024
MAX_PDF_PAGES = 500
TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".yaml",
    ".yml",
}

MIME_BY_FORMAT = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "odt": "application/vnd.oasis.opendocument.text",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "rtf": "application/rtf",
    "txt": "text/plain",
    "csv": "text/csv",
}

IMAGE_EXTENSIONS = sorted({ext for _, _, ext in IMAGE_SIGNATURES} | {".jpeg", ".webp"})
DOCUMENT_EXTENSIONS = sorted(TEXT_EXTENSIONS | {f".{fmt}" for fmt in MIME_BY_FORMAT})


@dataclass(frozen=True, slots=True)
class Detected:
    kind: Literal["image", "document"]
    file_format: str
    mime_type: str


def _unsupported(filename: str, detail: str) -> ValidationError:
    return ValidationError(
        detail, errors=[field_error("files", "UNSUPPORTED_FILE_FORMAT", f"{filename}: {detail}")]
    )


def detect(filename: str, content: bytes) -> Detected:
    image = sniff_image(content)
    if image is not None:
        mime, ext = image
        return Detected("image", ext.lstrip("."), mime)
    if content.startswith(b"%PDF-"):
        return Detected("document", "pdf", MIME_BY_FORMAT["pdf"])
    if content.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                names = set(zf.namelist())
                if "word/document.xml" in names:
                    return Detected("document", "docx", MIME_BY_FORMAT["docx"])
                if "xl/workbook.xml" in names:
                    return Detected("document", "xlsx", MIME_BY_FORMAT["xlsx"])
                if "ppt/presentation.xml" in names:
                    return Detected("document", "pptx", MIME_BY_FORMAT["pptx"])
                if "mimetype" in names:
                    mimetype = zf.read("mimetype")[:100].decode("ascii", "ignore").strip()
                    for fmt in ("odt", "ods", "odp"):
                        if mimetype == MIME_BY_FORMAT[fmt]:
                            return Detected("document", fmt, mimetype)
        except zipfile.BadZipFile:
            pass
        raise _unsupported(filename, "Unsupported archive; use PDF, DOCX, XLSX, PPTX, ODT, ODS or ODP")
    if content.startswith(b"\xd0\xcf\x11\xe0"):
        raise _unsupported(
            filename, "Legacy .doc/.xls/.ppt files are not supported; save as DOCX/XLSX/PPTX or PDF"
        )
    if content.startswith(b"{\\rtf"):
        return Detected("document", "rtf", MIME_BY_FORMAT["rtf"])
    suffix = Path(filename).suffix.lower()
    if suffix in TEXT_EXTENSIONS:
        try:
            content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise _unsupported(filename, "Text files must be UTF-8 encoded") from None
        fmt = "csv" if suffix in {".csv", ".tsv"} else "txt"
        return Detected("document", fmt, MIME_BY_FORMAT[fmt])
    raise _unsupported(
        filename, "Supported: PNG, JPEG, GIF, WEBP, PDF, DOCX, XLSX, PPTX, ODT, ODS, ODP, RTF, TXT, MD, CSV"
    )


# ------------------------------------------------------------------ extraction


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _zip_read(zf: zipfile.ZipFile, name: str, budget: list[int]) -> bytes:
    info = zf.getinfo(name)
    budget[0] -= info.file_size
    if budget[0] < 0:
        raise ValueError("Document is too large after decompression")
    return zf.read(name)


def _texts(element: Element, tag: str) -> str:
    return "".join(node.text or "" for node in element.iter() if _local(node.tag) == tag)


def _docx(zf: zipfile.ZipFile, budget: list[int]) -> str:
    root = ElementTree.fromstring(_zip_read(zf, "word/document.xml", budget))
    body = next((n for n in root if _local(n.tag) == "body"), root)
    lines: list[str] = []
    for node in body:
        name = _local(node.tag)
        if name == "p":
            lines.append(_texts(node, "t"))
        elif name == "tbl":
            for row in (r for r in node.iter() if _local(r.tag) == "tr"):
                cells = [_texts(c, "t").strip() for c in row if _local(c.tag) == "tc"]
                lines.append(" | ".join(cells))
    return "\n".join(lines)


def _natural(name: str) -> tuple[int, str]:
    match = re.search(r"(\d+)\.xml$", name)
    return (int(match.group(1)) if match else 0, name)


def _xlsx(zf: zipfile.ZipFile, budget: list[int]) -> str:
    names = zf.namelist()
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        root = ElementTree.fromstring(_zip_read(zf, "xl/sharedStrings.xml", budget))
        shared = [_texts(si, "t") for si in root if _local(si.tag) == "si"]
    titles: dict[str, str] = {}
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        rels = ElementTree.fromstring(_zip_read(zf, "xl/_rels/workbook.xml.rels", budget))
        targets = {r.get("Id"): r.get("Target", "") for r in rels}
        wb = ElementTree.fromstring(_zip_read(zf, "xl/workbook.xml", budget))
        for sheet in (n for n in wb.iter() if _local(n.tag) == "sheet"):
            rid = next((v for k, v in sheet.attrib.items() if _local(k) == "id"), None)
            target = targets.get(rid, "").lstrip("/")
            target = target if target.startswith("xl/") else f"xl/{target}"
            titles[target] = sheet.get("name", "")
    out: list[str] = []
    sheets = sorted(
        (n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")), key=_natural
    )
    for index, sheet_name in enumerate(sheets, start=1):
        out.append(f"## Sheet: {titles.get(sheet_name) or index}")
        root = ElementTree.fromstring(_zip_read(zf, sheet_name, budget))
        for row in (r for r in root.iter() if _local(r.tag) == "row"):
            values: list[str] = []
            for cell in (c for c in row if _local(c.tag) == "c"):
                kind = cell.get("t")
                if kind == "inlineStr":
                    values.append(_texts(cell, "t"))
                    continue
                raw = next((v.text or "" for v in cell if _local(v.tag) == "v"), "")
                if kind == "s" and raw.isdigit() and int(raw) < len(shared):
                    values.append(shared[int(raw)])
                else:
                    values.append(raw)
            if any(v.strip() for v in values):
                out.append("\t".join(values))
    return "\n".join(out)


def _pptx(zf: zipfile.ZipFile, budget: list[int]) -> str:
    slides = sorted((n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=_natural)
    out: list[str] = []
    for index, name in enumerate(slides, start=1):
        root = ElementTree.fromstring(_zip_read(zf, name, budget))
        paragraphs = [_texts(p, "t") for p in root.iter() if _local(p.tag) == "p"]
        out.append(f"## Slide {index}")
        out.extend(p for p in paragraphs if p.strip())
    return "\n".join(out)


def _odf(zf: zipfile.ZipFile, budget: list[int]) -> str:
    root = ElementTree.fromstring(_zip_read(zf, "content.xml", budget))
    out: list[str] = []

    def text_of(node: Element) -> str:
        parts = [node.text or ""]
        for child in node:
            name = _local(child.tag)
            if name == "s":
                parts.append(" ")
            elif name == "tab":
                parts.append("\t")
            elif name == "line-break":
                parts.append("\n")
            else:
                parts.append(text_of(child))
            parts.append(child.tail or "")
        return "".join(parts)

    def walk(node: Element) -> None:
        for child in node:
            name = _local(child.tag)
            if name == "table-row":
                cells = [text_of(c).strip() for c in child if _local(c.tag) == "table-cell"]
                if any(cells):
                    out.append("\t".join(cells))
            elif name in {"p", "h"}:
                out.append(text_of(child))
            else:
                walk(child)

    walk(root)
    return "\n".join(out)


def _rtf(content: bytes) -> str:
    text = content.decode("latin-1", "ignore")
    text = re.sub(
        r"\\'([0-9a-fA-F]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1251", "ignore"), text
    )
    text = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), text)
    text = re.sub(r"\\par[d]?\b ?", "\n", text)
    text = re.sub(r"\{\\\*[^{}]*\}", "", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", text)
    return re.sub(r"[{}]", "", text)


def _pdf(content: bytes) -> tuple[str, str | None]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    if reader.is_encrypted and not reader.decrypt(""):
        return "", "PDF is password-protected"
    pages: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        if index > MAX_PDF_PAGES:
            return "\n\n".join(pages), f"Only the first {MAX_PDF_PAGES} pages were read"
        pages.append(f"--- page {index} ---\n{page.extract_text() or ''}")
    return "\n\n".join(pages), None


def extract_text_sync(file_format: str, content: bytes) -> tuple[str, str | None]:
    """Return (text, note). Never raises for malformed documents: the note explains the problem."""
    try:
        if file_format == "pdf":
            text, note = _pdf(content)
        elif file_format in {"txt", "csv"}:
            text, note = content.decode("utf-8-sig", "replace"), None
        elif file_format == "rtf":
            text, note = _rtf(content), None
        else:
            budget = [MAX_UNZIPPED_BYTES]
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                handler = {"docx": _docx, "xlsx": _xlsx, "pptx": _pptx}.get(file_format, _odf)
                text, note = handler(zf, budget), None
    except Exception as exc:  # malformed file: keep the upload, tell the model why there is no text
        return "", f"Text extraction failed: {type(exc).__name__}: {str(exc)[:200]}"
    text = re.sub(r"[ \t]+\n", "\n", text).strip()
    if not text and note is None:
        note = "No extractable text (scanned document or images only)"
    return text, note


async def extract_text(file_format: str, content: bytes) -> tuple[str, str | None]:
    return await anyio.to_thread.run_sync(extract_text_sync, file_format, content)


# ------------------------------------------------------------------ storage


def storage_root() -> Path:
    return Path(get_settings().ai_attachment_storage_path)


async def store(
    organization_id: uuid.UUID, content: bytes, file_format: str, root: Path | None = None
) -> tuple[str, str]:
    """Save a file under `root` (default: agent attachments). Returns (storage key, sha256)."""
    key = f"{organization_id}/{uuid.uuid4().hex}.{file_format}"
    target = anyio.Path((root or storage_root()) / key)
    await target.parent.mkdir(parents=True, exist_ok=True)
    await target.write_bytes(content)
    return key, hashlib.sha256(content).hexdigest()


async def load(storage_key: str, root: Path | None = None) -> bytes:
    return await anyio.Path((root or storage_root()) / storage_key).read_bytes()


async def remove(storage_key: str, root: Path | None = None) -> None:
    await anyio.Path((root or storage_root()) / storage_key).unlink(missing_ok=True)


def data_url(mime_type: str, content: bytes) -> str:
    return f"data:{mime_type};base64,{base64.b64encode(content).decode()}"
