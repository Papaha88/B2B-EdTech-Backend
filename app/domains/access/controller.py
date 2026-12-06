import uuid

from litestar import Controller, delete, get, patch, post
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.permissions import CurrentUser
from app.core.schemas import NonEmptyStr255, OptText5000, Schema
from app.domains.access import service
from app.domains.access.catalog import Boundary, SubjectType, catalog
from app.domains.access.models import CustomRole, CustomRoleBinding


class RoleInput(Schema, kw_only=True):
    name: NonEmptyStr255
    permissions: list[str]
    description: OptText5000 = None


class RoleResponse(Schema, kw_only=True):
    id: uuid.UUID
    organization_id: uuid.UUID
    name: str
    description: str | None
    permissions: list[str]


class RolesResponse(Schema, kw_only=True):
    items: list[RoleResponse]


class BindingInput(Schema, kw_only=True):
    role_id: uuid.UUID
    subject_type: SubjectType
    subject_id: uuid.UUID
    boundary: Boundary
    boundary_id: uuid.UUID | None = None


class BindingResponse(BindingInput, kw_only=True):
    id: uuid.UUID


class BindingsResponse(Schema, kw_only=True):
    items: list[BindingResponse]


class EffectiveGrantResponse(Schema, kw_only=True):
    role_id: uuid.UUID
    permissions: list[str]
    subject_type: str
    subject_id: uuid.UUID
    boundary: str
    boundary_id: uuid.UUID | None


class EffectiveResponse(Schema, kw_only=True):
    user_id: uuid.UUID
    grants: list[EffectiveGrantResponse]
    mutation_policy: str = "admin_only"


class ScopeResponse(Schema, kw_only=True):
    code: str
    domain: str
    action: str
    boundaries: list[str]
    enforced: bool


class ScopesResponse(Schema, kw_only=True):
    items: list[ScopeResponse]
    mutation_policy: str = "admin_only"


def role_response(row: CustomRole) -> RoleResponse:
    return RoleResponse(
        id=row.id,
        organization_id=row.organization_id,
        name=row.name,
        description=row.description,
        permissions=row.permissions,
    )


def binding_response(row: CustomRoleBinding) -> BindingResponse:
    import msgspec

    return msgspec.convert(
        {
            "id": row.id,
            "role_id": row.role_id,
            "subject_type": row.subject_type,
            "subject_id": row.subject_id,
            "boundary": row.boundary,
            "boundary_id": row.boundary_id,
        },
        BindingResponse,
    )


class AccessController(Controller):
    path = "/access"
    tags = ["Access"]

    @get("/scopes")
    async def scopes(self) -> ScopesResponse:
        import msgspec

        return ScopesResponse(items=msgspec.convert(catalog(), list[ScopeResponse]))

    @get("/roles")
    async def roles(self, db_session: AsyncSession, current_user: CurrentUser) -> RolesResponse:
        rows = await db_session.scalars(
            select(CustomRole)
            .where(CustomRole.organization_id == current_user.organization_id)
            .order_by(CustomRole.name, CustomRole.id)
        )
        return RolesResponse(items=[role_response(row) for row in rows])

    @get("/roles/{role_id:uuid}")
    async def get_role(
        self, db_session: AsyncSession, current_user: CurrentUser, role_id: uuid.UUID
    ) -> RoleResponse:
        return role_response(await service.role(db_session, current_user, role_id))

    @post("/roles")
    async def create_role(
        self, db_session: AsyncSession, current_user: CurrentUser, data: RoleInput
    ) -> RoleResponse:
        service.require_admin(current_user)
        service.validate_role(data.name, data.permissions)
        row = CustomRole(
            organization_id=current_user.organization_id,
            name=data.name.strip(),
            description=data.description,
            permissions=sorted(set(data.permissions)),
        )
        db_session.add(row)
        await db_session.flush()
        db_session.info.pop("kb_principal", None)
        return role_response(row)

    @patch("/roles/{role_id:uuid}")
    async def update_role(
        self, db_session: AsyncSession, current_user: CurrentUser, role_id: uuid.UUID, data: RoleInput
    ) -> RoleResponse:
        service.require_admin(current_user)
        service.validate_role(data.name, data.permissions)
        row = await service.role(db_session, current_user, role_id)
        row.name, row.description, row.permissions = (
            data.name.strip(),
            data.description,
            sorted(set(data.permissions)),
        )
        await db_session.flush()
        db_session.info.pop("kb_principal", None)
        return role_response(row)

    @delete("/roles/{role_id:uuid}")
    async def delete_role(
        self, db_session: AsyncSession, current_user: CurrentUser, role_id: uuid.UUID
    ) -> None:
        service.require_admin(current_user)
        await db_session.delete(await service.role(db_session, current_user, role_id))
        await db_session.flush()
        db_session.info.pop("kb_principal", None)

    @get("/bindings")
    async def bindings(self, db_session: AsyncSession, current_user: CurrentUser) -> BindingsResponse:
        rows = await db_session.scalars(
            select(CustomRoleBinding)
            .where(CustomRoleBinding.organization_id == current_user.organization_id)
            .order_by(CustomRoleBinding.id)
        )
        return BindingsResponse(items=[binding_response(row) for row in rows])

    @post("/bindings")
    async def create_binding(
        self, db_session: AsyncSession, current_user: CurrentUser, data: BindingInput
    ) -> BindingResponse:
        service.require_admin(current_user)
        await service.role(db_session, current_user, data.role_id)
        await service.validate_binding(
            db_session, current_user, data.subject_type, data.subject_id, data.boundary, data.boundary_id
        )
        row = CustomRoleBinding(
            organization_id=current_user.organization_id,
            role_id=data.role_id,
            subject_type=data.subject_type,
            subject_id=data.subject_id,
            boundary=data.boundary,
            boundary_id=data.boundary_id,
        )
        db_session.add(row)
        await db_session.flush()
        db_session.info.pop("kb_principal", None)
        return binding_response(row)

    @delete("/bindings/{binding_id:uuid}")
    async def delete_binding(
        self, db_session: AsyncSession, current_user: CurrentUser, binding_id: uuid.UUID
    ) -> None:
        service.require_admin(current_user)
        row = await db_session.scalar(
            select(CustomRoleBinding).where(
                CustomRoleBinding.id == binding_id,
                CustomRoleBinding.organization_id == current_user.organization_id,
            )
        )
        if row is None:
            raise NotFoundError("Custom role binding not found")
        await db_session.delete(row)
        await db_session.flush()
        db_session.info.pop("kb_principal", None)

    @get("/effective")
    async def effective(self, db_session: AsyncSession, current_user: CurrentUser) -> EffectiveResponse:
        grants = await service.custom_grants(db_session, current_user)
        return EffectiveResponse(
            user_id=current_user.id,
            grants=[
                EffectiveGrantResponse(
                    role_id=g.role_id,
                    permissions=sorted(g.permissions),
                    subject_type=g.subject_type,
                    subject_id=g.subject_id,
                    boundary=g.boundary,
                    boundary_id=g.boundary_id,
                )
                for g in grants
            ],
        )
