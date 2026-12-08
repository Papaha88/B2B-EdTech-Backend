"""Documents: read, rename, move, archive, convert, links, versions, files, access, collab access."""

import uuid
from typing import Annotated

from litestar import Controller, Request, Response, delete, get, patch, post, put
from litestar.datastructures import State, UploadFile
from litestar.params import Parameter
from litestar.security.jwt import Token
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.core.permissions import CurrentUser
from app.db.base import EDITABLE_DOCUMENT_KINDS, KBDocumentKind, KBFileRole
from app.domains.ai.tools import AGENT_HEADER
from app.domains.kb import search as kb_search
from app.domains.knowledge_base import (
    access,
    contents,
    documents,
    files,
    importer,
    links,
    proposals,
    spaces,
    transfer,
    versions,
    views,
)
from app.domains.knowledge_base import graph as kb_graph
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.content import render
from app.domains.knowledge_base.proposals import Draft
from app.domains.knowledge_base.schemas import (
    CollabAccess,
    CollabUser,
    ConvertResponse,
    DocumentMove,
    DocumentResponse,
    DocumentTransfer,
    DocumentUpdate,
    FileResponse,
    FoundDocument,
    GraphEdgeResponse,
    GraphNodeResponse,
    GraphResponse,
    LinkResponse,
    LookupItem,
    PageMarkdownResponse,
    ProposalCreate,
    ProposalResponse,
    RelationCreate,
    ResponsiblesReplace,
    RuleResponse,
    RulesReplace,
    SearchHitResponse,
    UserBrief,
    VersionDetail,
    VersionResponse,
)


class KBDocumentController(Controller):
    path = "/kb/documents"
    tags = ["Knowledge base"]

    @get("/{document_id:uuid}", summary="Get a document with its content, breadcrumbs and responsible people")
    async def get_document(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> DocumentResponse:
        document, level = await access.get_document(db_session, current_user, document_id)
        return await views.document(db_session, current_user, document, level)

    @patch("/{document_id:uuid}", summary="Rename a document (edit)")
    async def update_document(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        data: DocumentUpdate,
    ) -> DocumentResponse:
        document, level = await access.get_document(db_session, current_user, document_id, Level.edit)
        await documents.rename(db_session, current_user, document, data.title, data.summary)
        return await views.document(db_session, current_user, document, level)

    @post(
        "/{document_id:uuid}/transfer",
        status_code=200,
        summary="Transfer a page with its subpages from the personal space into a shared knowledge base",
    )
    async def transfer_document(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        data: DocumentTransfer,
    ) -> DocumentResponse:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.edit, lock=True)
        await transfer.to_shared(
            db_session, current_user, document, space_id=data.space_id, parent_id=data.parent_id
        )
        document, level = await access.get_document(db_session, current_user, document_id)
        return await views.document(db_session, current_user, document, level)

    @post("/{document_id:uuid}/move", status_code=200, summary="Move a document in the tree (edit)")
    async def move_document(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID, data: DocumentMove
    ) -> DocumentResponse:
        document, level = await access.get_document(
            db_session, current_user, document_id, Level.edit, lock=True
        )
        await documents.move(
            db_session, current_user, document, parent_id=data.parent_id, position=data.position
        )
        return await views.document(db_session, current_user, document, level)

    @delete("/{document_id:uuid}", summary="Archive a document with its subpages (edit)")
    async def archive_document(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> None:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.edit, lock=True)
        await documents.archive(db_session, current_user, document)

    @post(
        "/{document_id:uuid}/convert", status_code=200, summary="Convert a PDF document into an editable page"
    )
    async def convert(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> ConvertResponse:
        document, level = await access.get_document(
            db_session, current_user, document_id, Level.edit, lock=True
        )
        note = await importer.convert_to_page(db_session, current_user, document)
        return ConvertResponse(
            document=await views.document(db_session, current_user, document, level), note=note
        )

    # ------------------------------------------------------------- links

    @get("/{document_id:uuid}/links", summary="Related, mentioned and mentioning documents")
    async def get_links(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> list[LinkResponse]:
        document, _ = await access.get_document(db_session, current_user, document_id)
        return [views.link(item) for item in await links.linked(db_session, current_user, document)]

    @post("/{document_id:uuid}/relations", summary="Relate a document to another one (edit)")
    async def add_relation(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        data: RelationCreate,
    ) -> list[LinkResponse]:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.edit)
        await links.add_relation(db_session, current_user, document, data.document_id)
        return [views.link(item) for item in await links.linked(db_session, current_user, document)]

    @delete("/{document_id:uuid}/relations/{target_id:uuid}", summary="Remove a relation (edit)")
    async def remove_relation(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        target_id: uuid.UUID,
    ) -> None:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.edit)
        await links.remove_relation(db_session, current_user, document, target_id)

    # ------------------------------------------------------------- versions

    @get("/{document_id:uuid}/versions", summary="Version history of a page")
    async def list_versions(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> list[VersionResponse]:
        document, _ = await access.get_document(db_session, current_user, document_id)
        return [views.version(v) for v in await versions.list_versions(db_session, document)]

    @get("/{document_id:uuid}/versions/{number:int}", summary="One version of a page with its content")
    async def get_version(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID, number: int
    ) -> VersionDetail:
        document, _ = await access.get_document(db_session, current_user, document_id)
        return views.version_detail(await versions.get_version(db_session, document, number))

    @post(
        "/{document_id:uuid}/versions/{number:int}/restore",
        status_code=200,
        summary="Restore a version (edit)",
    )
    async def restore_version(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID, number: int
    ) -> VersionResponse:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.edit)
        return views.version(await versions.restore(db_session, current_user, document, number))

    # ------------------------------------------------------------- files

    @post("/{document_id:uuid}/files", summary="Upload an image or attachment for a page (edit)")
    async def upload_file(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        request: Request[CurrentUser, Token, State],
    ) -> FileResponse:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.edit)
        upload = (await request.form()).get("file")
        if not isinstance(upload, UploadFile):
            raise ValidationError.single("file", "FILE_REQUIRED", "A file is required")
        content = await upload.read()
        files.check_size(content)
        row = await files.save(
            db_session,
            document=document,
            filename=upload.filename or "file",
            content=content,
            role=KBFileRole.inline,
            uploaded_by=current_user.id,
        )
        return views.file(row)

    @put(
        "/{document_id:uuid}/cover", summary="Set an uploaded image as the cover (multipart field file; edit)"
    )
    async def set_cover(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        request: Request[CurrentUser, Token, State],
    ) -> DocumentResponse:
        document, level = await access.get_document(
            db_session, current_user, document_id, Level.edit, lock=True
        )
        upload = (await request.form()).get("file")
        if not isinstance(upload, UploadFile):
            raise ValidationError.single("file", "FILE_REQUIRED", "A file is required")
        await documents.set_cover(
            db_session,
            current_user,
            document,
            filename=upload.filename or "cover",
            content=await upload.read(),
        )
        return await views.document(db_session, current_user, document, level)

    @delete(
        "/{document_id:uuid}/cover",
        status_code=200,
        summary="Remove the custom cover (back to generated; edit)",
    )
    async def remove_cover(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> DocumentResponse:
        document, level = await access.get_document(
            db_session, current_user, document_id, Level.edit, lock=True
        )
        await documents.remove_cover(db_session, current_user, document)
        return await views.document(db_session, current_user, document, level)

    # ------------------------------------------------------------- responsible people and access

    @get("/{document_id:uuid}/responsibles", summary="Responsible people set on the document itself")
    async def get_responsibles(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> list[UserBrief]:
        document, _ = await access.get_document(db_session, current_user, document_id)
        space, _ = await access.get_space(db_session, current_user, document.space_id)
        return [views.user(u) for u in await spaces.list_responsibles(db_session, space, document)]

    @put("/{document_id:uuid}/responsibles", summary="Replace the responsible people of a document (manage)")
    async def put_responsibles(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        data: ResponsiblesReplace,
    ) -> list[UserBrief]:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.manage)
        space, _ = await access.get_space(db_session, current_user, document.space_id)
        rows = await spaces.replace_responsibles(db_session, current_user, space, data.user_ids, document)
        return [views.user(u) for u in rows]

    @get("/{document_id:uuid}/access", summary="Access rules set on the document subtree (manage)")
    async def get_rules(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> list[RuleResponse]:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.manage)
        space, _ = await access.get_space(db_session, current_user, document.space_id)
        return await views.rules(db_session, await spaces.list_rules(db_session, space, document))

    @put("/{document_id:uuid}/access", summary="Replace the access rules of the document subtree (manage)")
    async def put_rules(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID, data: RulesReplace
    ) -> list[RuleResponse]:
        document, _ = await access.get_document(db_session, current_user, document_id, Level.manage)
        space, _ = await access.get_space(db_session, current_user, document.space_id)
        rows = await spaces.replace_rules(
            db_session,
            current_user,
            space,
            [spaces.Rule(r.subject_type, r.subject_id, r.subject_role, r.level) for r in data.rules],
            document,
        )
        return await views.rules(db_session, rows)

    # ------------------------------------------------------------- proposals and collaboration

    @get("/{document_id:uuid}/proposals", summary="Proposed changes of a page")
    async def list_proposals(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        pending: Annotated[bool, Parameter(description="Only pending proposals")] = True,
    ) -> list[ProposalResponse]:
        document, level = await access.get_document(db_session, current_user, document_id)
        can_approve = (await access.principal(db_session, current_user)).permits(
            document.space_id, Level.approve, document.path
        )
        rows = await proposals.list_for_document(db_session, document, pending_only=pending)
        return [views.proposal(p, level, can_approve=can_approve) for p in rows]

    @post(
        "/{document_id:uuid}/proposals",
        status_code=201,
        summary="Propose block-level changes of a page (readers propose, approvers apply)",
    )
    async def create_proposal(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        data: ProposalCreate,
        request: Request[CurrentUser, Token, State],
    ) -> ProposalResponse:
        """Operations target top-level blocks by the ids from GET .../markdown; new content is Markdown.
        With `apply: true` a caller with the approve level gets the proposal applied in the same request;
        otherwise nothing changes until someone with the approve level applies it."""
        document, level = await access.get_document(db_session, current_user, document_id)
        can_approve = (await access.principal(db_session, current_user)).permits(
            document.space_id, Level.approve, document.path
        )
        by_agent = request.headers.get(AGENT_HEADER) is not None
        proposal = await proposals.create(
            db_session,
            current_user,
            document,
            summary=data.summary,
            drafts=[Draft(op=o.op, block_id=o.block_id, markdown=o.markdown) for o in data.operations],
            author_type="ai" if by_agent else "user",
            source="ai_agent" if by_agent else "user",
        )
        if data.apply and can_approve:
            proposal = await proposals.apply(db_session, current_user, proposal.id, None)
        return views.proposal(proposal, level, can_approve=can_approve)

    @get(
        "/{document_id:uuid}/markdown", summary="A page as Markdown with a block-id marker before every block"
    )
    async def page_markdown(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> PageMarkdownResponse:
        """Every top-level block starts with `<!-- block:ID -->`; the ids are what proposals refer to."""
        document, _ = await access.get_document(db_session, current_user, document_id)
        if document.kind not in EDITABLE_DOCUMENT_KINDS:
            raise ValidationError.single("document_id", "NOT_A_PAGE", "The document is a file, not a page")
        stored = await contents.get_content(db_session, document.id)
        return PageMarkdownResponse(
            id=document.id,
            title=document.title,
            revision=stored.revision,
            markdown=render.blocks_with_ids(stored.content_json),
        )

    @get("/{document_id:uuid}/collab-access", summary="Rights of the caller for the collab connection")
    async def collab_access(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> CollabAccess:
        """Called by the collab service with the user's token: view-only users get a read-only connection."""
        document, level = await access.get_document(db_session, current_user, document_id)
        code = level.code or "view"
        return CollabAccess(
            document_id=document.id,
            level=code,
            read_only=not (await access.principal(db_session, current_user)).permits(
                document.space_id, Level.edit, document.path
            )
            or document.kind == KBDocumentKind.file,
            user=CollabUser(
                id=current_user.id, name=f"{current_user.first_name} {current_user.last_name}".strip()
            ),
        )


class KBLookupController(Controller):
    path = "/kb"
    tags = ["Knowledge base"]

    @get("/lookup", summary="Live titles of documents by id (mentions); inaccessible ones carry no details")
    async def lookup(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        ids: Annotated[list[uuid.UUID], Parameter(query="ids", max_items=200)],
    ) -> list[LookupItem]:
        found = await documents.lookup(db_session, current_user, list(dict.fromkeys(ids)))
        return [
            LookupItem(
                id=f.id,
                title=f.title,
                kind=f.kind,
                space_id=f.space_id,
                accessible=f.accessible,
                archived=f.archived,
            )
            for f in found
        ]

    @get("/find", summary="Documents whose title contains the query (mention picker)")
    async def find(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        q: Annotated[str, Parameter(max_length=200)] = "",
        space_id: uuid.UUID | None = None,
        limit: Annotated[int, Parameter(ge=1, le=50)] = 10,
    ) -> list[FoundDocument]:
        rows = await documents.find_by_title(db_session, current_user, q, space_id=space_id, limit=limit)
        return [
            FoundDocument(
                id=d.id, title=d.title, kind=str(d.kind.value), space_id=d.space_id, space_name=name
            )
            for d, name in rows
        ]

    @get("/graph", summary="Link graph of a space or of a document's neighbourhood (visible documents only)")
    async def graph(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        space_id: uuid.UUID | None = None,
        document_id: uuid.UUID | None = None,
        depth: Annotated[int, Parameter(ge=1, le=3)] = 1,
    ) -> GraphResponse:
        """Pass space_id for the whole knowledge base or document_id (with depth) for one document."""
        if document_id is not None and space_id is None:
            document, _ = await access.get_document(db_session, current_user, document_id)
            result = await kb_graph.document_graph(db_session, current_user, document.id, depth)
        elif space_id is not None and document_id is None:
            space, _ = await access.get_space(db_session, current_user, space_id)
            result = await kb_graph.space_graph(db_session, current_user, space.id)
        else:
            raise ValidationError.single("space_id", "SCOPE_REQUIRED", "Pass either space_id or document_id")
        return GraphResponse(
            nodes=[
                GraphNodeResponse(
                    id=n.id,
                    title=n.title,
                    kind=n.kind,
                    space_id=n.space_id,
                    space_name=n.space_name,
                    degree=n.degree,
                )
                for n in result.nodes
            ],
            edges=[
                GraphEdgeResponse(source=e.source, target=e.target, origin=e.origin, count=e.count)
                for e in result.edges
            ],
            truncated=result.truncated,
        )

    @get("/search", summary="Full-text and semantic search over documents the user may read")
    async def search(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        q: Annotated[str, Parameter(max_length=200)] = "",
        space_id: uuid.UUID | None = None,
    ) -> list[SearchHitResponse]:
        hits = await kb_search.search_documents(db_session, current_user, q, limit=30, space_id=space_id)
        best: dict[uuid.UUID, kb_search.DocumentHit] = {}
        for hit in hits:
            best.setdefault(hit.document_id, hit)
        names = await documents.space_names(db_session, {h.space_id for h in best.values()})
        return [
            SearchHitResponse(
                document_id=h.document_id,
                title=h.title,
                space_id=h.space_id,
                space_name=names.get(h.space_id, ""),
                snippet=documents.snippet(h.content, q),
                block_id=h.block_ids[0] if h.block_ids else None,
                score=round(h.score, 6),
            )
            for h in best.values()
        ]

    @get("/files/{file_id:uuid}", media_type="application/octet-stream", summary="Download a document file")
    async def download(
        self, db_session: AsyncSession, current_user: CurrentUser, file_id: uuid.UUID
    ) -> Response[bytes]:
        row, content = await files.get_readable(db_session, current_user, file_id)
        inline = row.mime_type.startswith("image/") or row.mime_type == "application/pdf"
        disposition = "inline" if inline else "attachment"
        return Response(
            content=content,
            media_type=row.mime_type,
            headers={
                "Content-Disposition": f'{disposition}; filename="{row.id}.{row.file_format}"',
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )
