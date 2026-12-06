"""Knowledge bases: list, create, settings, access, responsible people, tree, new pages and imports."""

import uuid

from litestar import Controller, Request, delete, get, patch, post, put
from litestar.datastructures import State, UploadFile
from litestar.security.jwt import Token
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.core.permissions import CurrentUser
from app.db.base import KBVersionReason
from app.domains.knowledge_base import access, documents, importer, links, spaces, views
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.schemas import (
    DocumentCreate,
    DocumentResponse,
    ImportResponse,
    ResponsiblesReplace,
    RuleResponse,
    RulesReplace,
    SpaceCreate,
    SpaceResponse,
    SpaceUpdate,
    TreeItemResponse,
    UserBrief,
)


def _ids(raw: list[str]) -> list[uuid.UUID]:
    try:
        return [uuid.UUID(v) for v in raw if v]
    except ValueError:
        raise ValidationError.single("related_ids", "INVALID_ID", "related_ids must be UUIDs") from None


class KBSpaceController(Controller):
    path = "/kb/spaces"
    tags = ["Knowledge base"]

    @get("/", summary="List knowledge bases the user can see")
    async def list_spaces(self, db_session: AsyncSession, current_user: CurrentUser) -> list[SpaceResponse]:
        return [views.space(item) for item in await spaces.list_visible(db_session, current_user)]

    @post("/", summary="Create a knowledge base (kb:spaces:create)")
    async def create_space(
        self, db_session: AsyncSession, current_user: CurrentUser, data: SpaceCreate
    ) -> SpaceResponse:
        space = await spaces.create(
            db_session, current_user, name=data.name, description=data.description, visibility=data.visibility
        )
        return views.space(
            spaces.SpaceItem(
                space=space,
                level=Level.manage,
                capabilities=["read", "write", "approve", "manage"],
                documents=0,
            )
        )

    @get("/{space_id:uuid}", summary="Get a knowledge base")
    async def get_space(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
    ) -> SpaceResponse:
        space, level = await access.get_space(db_session, current_user, space_id)
        items = {i.space.id: i for i in await spaces.list_visible(db_session, current_user)}
        return views.space(
            items.get(space_id)
            or spaces.SpaceItem(
                space=space,
                level=level,
                capabilities=(await access.principal(db_session, current_user)).capabilities(space.id),
                documents=0,
            )
        )

    @patch("/{space_id:uuid}", summary="Rename or describe a knowledge base (manage)")
    async def update_space(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID, data: SpaceUpdate
    ) -> SpaceResponse:
        space, level = await access.get_space(db_session, current_user, space_id, Level.manage)
        await spaces.update(db_session, current_user, space, name=data.name, description=data.description)
        items = {i.space.id: i for i in await spaces.list_visible(db_session, current_user)}
        return views.space(
            items.get(space.id)
            or spaces.SpaceItem(
                space=space,
                level=level,
                capabilities=(await access.principal(db_session, current_user)).capabilities(space.id),
                documents=0,
            )
        )

    @delete("/{space_id:uuid}", summary="Archive a knowledge base (manage)")
    async def archive_space(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
    ) -> None:
        space, _ = await access.get_space(db_session, current_user, space_id, Level.manage)
        await spaces.archive(db_session, current_user, space)

    @get("/{space_id:uuid}/tree", summary="Documents of a knowledge base as a flat tree")
    async def tree(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
    ) -> list[TreeItemResponse]:
        space, _ = await access.get_space(db_session, current_user, space_id)
        return [
            TreeItemResponse(
                id=i.id,
                parent_id=i.parent_id,
                title=i.title,
                kind=i.kind,
                position=i.position,
                level=i.level,
                capabilities=i.capabilities,
            )
            for i in await documents.tree(db_session, current_user, space)
        ]

    @get("/{space_id:uuid}/access", summary="Access rules of a knowledge base (manage)")
    async def get_rules(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
    ) -> list[RuleResponse]:
        space, _ = await access.get_space(db_session, current_user, space_id, Level.manage)
        return await views.rules(db_session, await spaces.list_rules(db_session, space))

    @put("/{space_id:uuid}/access", summary="Replace the access rules of a knowledge base (manage)")
    async def put_rules(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID, data: RulesReplace
    ) -> list[RuleResponse]:
        space, _ = await access.get_space(db_session, current_user, space_id, Level.manage)
        rows = await spaces.replace_rules(
            db_session,
            current_user,
            space,
            [spaces.Rule(r.subject_type, r.subject_id, r.subject_role, r.level) for r in data.rules],
        )
        return await views.rules(db_session, rows)

    @get("/{space_id:uuid}/responsibles", summary="Responsible people of a knowledge base")
    async def get_responsibles(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
    ) -> list[UserBrief]:
        space, _ = await access.get_space(db_session, current_user, space_id)
        return [views.user(u) for u in await spaces.list_responsibles(db_session, space)]

    @put(
        "/{space_id:uuid}/responsibles", summary="Replace the responsible people of a knowledge base (manage)"
    )
    async def put_responsibles(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        space_id: uuid.UUID,
        data: ResponsiblesReplace,
    ) -> list[UserBrief]:
        space, _ = await access.get_space(db_session, current_user, space_id, Level.manage)
        rows = await spaces.replace_responsibles(db_session, current_user, space, data.user_ids)
        return [views.user(u) for u in rows]

    @post("/{space_id:uuid}/documents", summary="Create a page (edit rights on the parent or the space)")
    async def create_document(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID, data: DocumentCreate
    ) -> DocumentResponse:
        space, _ = await access.get_space(db_session, current_user, space_id)
        content = await importer.markdown_page(db_session, space.id, data.markdown) if data.markdown else None
        document = await documents.create(
            db_session,
            current_user,
            space,
            parent_id=data.parent_id,
            title=data.title,
            doc=content,
            reason=KBVersionReason.import_ if content is not None else None,
        )
        for related_id in dict.fromkeys(data.related_ids):
            await links.add_relation(db_session, current_user, document, related_id)
        _, level = await access.get_document(db_session, current_user, document.id)
        return await views.document(db_session, current_user, document, level)

    @post(
        "/{space_id:uuid}/import", summary="Import a file (multipart: file, parent_id?, related_ids?, title?)"
    )
    async def import_file(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        space_id: uuid.UUID,
        request: Request[CurrentUser, Token, State],
    ) -> ImportResponse:
        """DOCX, Markdown and TXT become editable pages; PDF and other office formats are kept as file documents
        with their text extracted for search and the AI. The original file is always stored."""
        space, _ = await access.get_space(db_session, current_user, space_id)
        form = await request.form()
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise ValidationError.single("file", "FILE_REQUIRED", "A file is required")
        parent_raw = form.get("parent_id")
        parent_id = _ids([parent_raw])[0] if isinstance(parent_raw, str) and parent_raw else None
        related = (
            _ids([v for v in form.getall("related_ids") if isinstance(v, str)])
            if "related_ids" in form
            else []
        )
        title = form.get("title")
        imported = await importer.import_file(
            db_session,
            current_user,
            space,
            filename=upload.filename or "document",
            content=await upload.read(),
            parent_id=parent_id,
            related_ids=related,
            title=title if isinstance(title, str) else None,
        )
        _, level = await access.get_document(db_session, current_user, imported.document.id)
        return ImportResponse(
            document=await views.document(db_session, current_user, imported.document, level),
            note=imported.note,
        )
