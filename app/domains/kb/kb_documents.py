"""Indexing of knowledge-base documents: pages by top-level blocks (chunks remember their block ids, so
search results and assistant sources lead to the exact place), file documents by their extracted text."""

import hashlib
import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.base import AGENT_DOCUMENT_KINDS, KBDocumentKind
from app.db.models import KBChunk, KBDocument, KBDocumentContent, KBSpace
from app.domains.assistant.providers import uses_custom_provider
from app.domains.kb import embeddings
from app.domains.kb.chunking import build_chunks, estimate_tokens
from app.domains.knowledge_base import files
from app.domains.knowledge_base.content import render
from app.domains.knowledge_base.content.schema import block_id, normalize_doc, top_blocks

INDEX_VERSION = "kb-v1"

type Group = tuple[list[str], list[str]]


def _hash(*parts: str) -> str:
    digest = hashlib.sha256(INDEX_VERSION.encode())
    for part in parts:
        digest.update(b"\x00")
        digest.update(part.encode())
    return digest.hexdigest()


def page_groups(content: dict[str, object], target_tokens: int) -> list[Group]:
    """Consecutive top-level blocks grouped to about `target_tokens`; each group starts with the nearest
    heading so that a chunk keeps its context."""
    groups: list[Group] = []
    texts: list[str] = []
    ids: list[str] = []
    size = 0
    heading = ""
    for block in top_blocks(normalize_doc(content)):
        text = render.block_text(block).strip()
        if block.get("type") == "heading":
            heading = text
        if not text:
            continue
        tokens = estimate_tokens(text)
        if texts and size + tokens > target_tokens:
            groups.append((texts, ids))
            texts, ids, size = ([heading] if heading and heading != text else []), [], 0
        texts.append(text)
        identifier = block_id(block)
        if identifier:
            ids.append(identifier)
        size += tokens
    if texts:
        groups.append((texts, ids))
    return groups


async def _source_text(session: AsyncSession, document: KBDocument) -> list[Group]:
    source = await files.source_file(session, document.id)
    if source is None:
        return []
    text = await files.extracted_text(session, source.id)
    units = [p for p in text.split("\n\n") if p.strip() and not p.startswith("--- page ")]
    return [(units, [])] if units else []


async def reindex_document(session: AsyncSession, document_id: uuid.UUID) -> int:
    """Bring the chunks of one knowledge-base document in line with its content. Returns chunks written."""
    settings = get_settings()
    document = await session.scalar(
        select(KBDocument)
        .join(KBSpace, KBSpace.id == KBDocument.space_id)
        .where(KBDocument.id == document_id, KBDocument.archived_at.is_(None), KBSpace.archived_at.is_(None))
    )
    scope = KBChunk.kb_document_id == document_id
    if document is None or document.kind in AGENT_DOCUMENT_KINDS:
        await session.execute(delete(KBChunk).where(scope))
        return 0
    if document.kind == KBDocumentKind.page:
        content = await session.scalar(
            select(KBDocumentContent.content_json).where(KBDocumentContent.document_id == document.id)
        )
        groups = page_groups(content or {}, settings.kb_chunk_target_tokens)
    else:
        groups = await _source_text(session, document)

    pieces: list[tuple[str, list[str]]] = []
    for texts, ids in groups:
        for chunk in build_chunks(
            texts,
            target_tokens=settings.kb_chunk_target_tokens,
            max_tokens=settings.kb_chunk_max_tokens,
            overlap_tokens=settings.kb_chunk_overlap_tokens,
        ):
            pieces.append((chunk, ids))
    source_hash = _hash(document.title, *(c for c, _ in pieces), *(",".join(i) for _, i in pieces))

    byok = await uses_custom_provider(session, document.organization_id)
    wanted_model = None if byok else embeddings.active_model()
    current = (
        await session.execute(select(KBChunk.source_hash, KBChunk.embedding_model).where(scope).limit(1))
    ).first()
    if (
        current is not None
        and current[0] == source_hash
        and (wanted_model is None or current[1] == wanted_model)
    ):
        return 0
    embedded = (
        await embeddings.embed_texts([f"{document.title}\n{c}" for c, _ in pieces])
        if pieces and not byok
        else None
    )
    vectors, model = embedded if embedded else ([None] * len(pieces), None)
    await session.execute(delete(KBChunk).where(scope))
    for index, ((content_text, ids), vector) in enumerate(zip(pieces, vectors, strict=True)):
        session.add(
            KBChunk(
                id=uuid.uuid4(),
                organization_id=document.organization_id,
                lesson_id=None,
                kb_document_id=document.id,
                kb_space_id=document.space_id,
                block_ids=list(ids),
                lesson_title=document.title[:255],
                tags=[],
                chunk_index=index,
                content=content_text,
                token_count=estimate_tokens(content_text),
                source_hash=source_hash,
                embedding=vector,
                embedding_model=model,
            )
        )
    await session.flush()
    return len(pieces)
