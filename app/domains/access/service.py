import uuid
from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.models import Department, KBDocument, KBSpace, User
from app.domains.access.catalog import KB_PERMISSIONS
from app.domains.access.models import CustomRole, CustomRoleBinding
from app.domains.departments.memberships import department_ids


def require_admin(user: CurrentUser) -> None:
    if not user.is_admin:
        raise ForbiddenError("Custom role mutations require a primary organization administrator")


def validate_role(name: str, permissions: list[str]) -> None:
    if not name.strip():
        raise ValidationError.single("name", "EMPTY_NAME", "Role name cannot be blank")
    if not set(permissions) <= KB_PERMISSIONS:
        raise ValidationError.single(
            "permissions",
            "UNSUPPORTED_PERMISSION",
            "Only enforced KB permissions can be granted; role management and delegation remain admin-only",
        )


async def role(session: AsyncSession, user: CurrentUser, role_id: uuid.UUID) -> CustomRole:
    row = await session.scalar(
        select(CustomRole).where(CustomRole.id == role_id, CustomRole.organization_id == user.organization_id)
    )
    if row is None:
        raise NotFoundError("Custom role not found")
    return row


async def validate_binding(
    session: AsyncSession,
    user: CurrentUser,
    subject_type: str,
    subject_id: uuid.UUID,
    boundary: str,
    boundary_id: uuid.UUID | None,
) -> None:
    subject_model = User if subject_type == "user" else Department
    found = await session.scalar(
        select(subject_model.id).where(
            subject_model.id == subject_id, subject_model.organization_id == user.organization_id
        )
    )
    if found is None:
        raise NotFoundError("Binding subject not found")
    if boundary == "organization":
        if boundary_id is not None:
            raise ValidationError.single(
                "boundary_id", "INVALID_BOUNDARY", "Organization boundary requires null boundary_id"
            )
        return
    if boundary_id is None:
        raise ValidationError.single(
            "boundary_id", "INVALID_BOUNDARY", "Scoped boundary requires boundary_id"
        )
    model = {"department": Department, "kb_space": KBSpace, "kb_document": KBDocument}[boundary]
    found = await session.scalar(
        select(model.id).where(model.id == boundary_id, model.organization_id == user.organization_id)
    )
    if found is None:
        raise NotFoundError("Binding boundary not found")


@dataclass(frozen=True, slots=True)
class EffectiveGrant:
    role_id: uuid.UUID
    permissions: frozenset[str]
    subject_type: str
    subject_id: uuid.UUID
    boundary: str
    boundary_id: uuid.UUID | None


async def custom_grants(session: AsyncSession, user: CurrentUser) -> list[EffectiveGrant]:
    member = await session.scalar(
        select(User).where(User.id == user.id, User.organization_id == user.organization_id)
    )
    ids = await department_ids(session, member) if member is not None else set()
    paths = await session.scalars(
        select(Department.path).where(
            Department.id.in_(ids), Department.organization_id == user.organization_id
        )
    )
    ancestors = {uuid.UUID(p) for path in paths for p in path.strip("/").split("/") if p}
    rows = await session.execute(
        select(CustomRoleBinding, CustomRole.permissions)
        .join(CustomRole, CustomRole.id == CustomRoleBinding.role_id)
        .where(
            CustomRole.organization_id == user.organization_id,
            CustomRoleBinding.organization_id == user.organization_id,
            or_(
                and_(CustomRoleBinding.subject_type == "user", CustomRoleBinding.subject_id == user.id),
                and_(
                    CustomRoleBinding.subject_type == "department",
                    CustomRoleBinding.subject_id.in_(ancestors),
                ),
            ),
        )
    )
    return [
        EffectiveGrant(
            binding.role_id,
            frozenset(permissions) & KB_PERMISSIONS,
            binding.subject_type,
            binding.subject_id,
            binding.boundary,
            binding.boundary_id,
        )
        for binding, permissions in rows
    ]
