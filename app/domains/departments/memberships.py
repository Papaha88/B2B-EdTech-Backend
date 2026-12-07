"""Direct department membership helpers and shared membership limit enforcement."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, field_error
from app.db.base import DepartmentStatus, UserStatus
from app.db.models import Department, DepartmentMembership, Organization, User


async def lock_organization(session: AsyncSession, organization_id: uuid.UUID) -> Organization:
    organization = await session.scalar(
        select(Organization).where(Organization.id == organization_id).with_for_update()
    )
    if organization is None:
        raise ConflictError("Organization is unavailable")
    return organization


async def department_ids(session: AsyncSession, user: User) -> set[uuid.UUID]:
    """Return active direct memberships, including the legacy primary department."""
    return set(
        await session.scalars(
            select(Department.id)
            .outerjoin(
                DepartmentMembership,
                (DepartmentMembership.department_id == Department.id)
                & (DepartmentMembership.user_id == user.id)
                & (DepartmentMembership.organization_id == user.organization_id),
            )
            .where(
                Department.organization_id == user.organization_id,
                Department.status == DepartmentStatus.active,
                (DepartmentMembership.id.is_not(None)) | (Department.id == user.department_id),
            )
            .distinct()
        )
    )


async def ensure_membership_capacity(
    session: AsyncSession,
    user: User,
    *,
    new_ids: set[uuid.UUID],
    organization: Organization | None = None,
) -> None:
    if organization is None:
        organization = await session.scalar(
            select(Organization).where(Organization.id == user.organization_id)
        )
    if organization is None:
        raise ConflictError("Organization is unavailable")
    maximum = organization.max_departments_per_employee
    if maximum is None:
        return
    current = await department_ids(session, user)
    if len(current | new_ids) > maximum:
        raise ConflictError(
            f"Employee department membership limit of {maximum} is reached",
            code="MEMBERSHIP_LIMIT_REACHED",
            errors=[field_error("department_ids", "MEMBERSHIP_LIMIT_REACHED")],
        )


async def add_membership(
    session: AsyncSession,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[User, set[uuid.UUID]]:
    await lock_organization(session, organization_id)
    user = await session.scalar(
        select(User).where(User.id == user_id, User.organization_id == organization_id)
    )
    if user is None:
        raise NotFoundError("Employee not found", code="EMPLOYEE_NOT_FOUND")
    department = await session.scalar(
        select(Department).where(
            Department.id == department_id, Department.organization_id == organization_id
        )
    )
    if department is None:
        raise NotFoundError("Department not found", code="DEPARTMENT_NOT_FOUND")
    if department.status != DepartmentStatus.active:
        raise ConflictError(
            "Department is archived",
            code="DEPARTMENT_ARCHIVED",
            errors=[field_error("department_id", "DEPARTMENT_ARCHIVED")],
        )
    if user.status != UserStatus.active:
        raise ConflictError(
            "Employee is not active",
            code="EMPLOYEE_NOT_ACTIVE",
            errors=[field_error("user_id", "EMPLOYEE_NOT_ACTIVE")],
        )
    existing = await session.scalar(
        select(DepartmentMembership.id).where(
            DepartmentMembership.user_id == user_id,
            DepartmentMembership.department_id == department_id,
            DepartmentMembership.organization_id == organization_id,
        )
    )
    current = await department_ids(session, user)
    if department_id not in current:
        await ensure_membership_capacity(session, user, new_ids={department_id})
        if existing is None:
            session.add(
                DepartmentMembership(
                    organization_id=organization_id, user_id=user_id, department_id=department_id
                )
            )
    await session.flush()
    return user, await department_ids(session, user)


async def remove_membership(
    session: AsyncSession,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[User, set[uuid.UUID]]:
    await lock_organization(session, organization_id)
    user = await session.scalar(
        select(User).where(User.id == user_id, User.organization_id == organization_id)
    )
    if user is None:
        raise NotFoundError("Employee not found", code="EMPLOYEE_NOT_FOUND")
    department = await session.scalar(
        select(Department).where(
            Department.id == department_id, Department.organization_id == organization_id
        )
    )
    if department is None:
        raise NotFoundError("Department not found", code="DEPARTMENT_NOT_FOUND")
    membership = await session.scalar(
        select(DepartmentMembership).where(
            DepartmentMembership.user_id == user_id,
            DepartmentMembership.department_id == department_id,
            DepartmentMembership.organization_id == organization_id,
        )
    )
    is_primary = user.department_id == department_id
    if membership is None and not is_primary:
        raise NotFoundError("Department membership not found", code="MEMBERSHIP_NOT_FOUND")
    from app.domains.assignments.service import revoke_department_membership_assignments

    await revoke_department_membership_assignments(session, user_id, department_id)
    if membership is not None:
        await session.delete(membership)
    if is_primary:
        user.department_id = None
    await session.flush()
    return user, await department_ids(session, user)


async def replace_primary_department(
    session: AsyncSession, user: User, department_id: uuid.UUID | None
) -> None:
    """Keep the compatibility primary column and membership relation synchronized."""
    old_department_id = user.department_id
    await lock_organization(session, user.organization_id)
    current_ids = await department_ids(session, user)
    if department_id is not None:
        department = await session.scalar(
            select(Department).where(
                Department.id == department_id,
                Department.organization_id == user.organization_id,
            )
        )
        if department is None:
            raise NotFoundError("Department not found", code="DEPARTMENT_NOT_FOUND")
        if department.status != DepartmentStatus.active:
            raise ConflictError(
                "Department is archived",
                code="DEPARTMENT_ARCHIVED",
                errors=[field_error("department_id", "DEPARTMENT_ARCHIVED")],
            )
    organization = await session.scalar(select(Organization).where(Organization.id == user.organization_id))
    if organization is None:
        raise ConflictError("Organization is unavailable")
    resulting_ids = current_ids - ({old_department_id} if old_department_id is not None else set())
    if department_id is not None:
        resulting_ids.add(department_id)
    maximum = organization.max_departments_per_employee
    if maximum is not None and len(resulting_ids) > maximum:
        raise ConflictError(
            f"Employee department membership limit of {maximum} is reached",
            code="MEMBERSHIP_LIMIT_REACHED",
            errors=[field_error("department_id", "MEMBERSHIP_LIMIT_REACHED")],
        )
    if old_department_id is not None and old_department_id != department_id:
        from app.domains.assignments.service import revoke_department_membership_assignments

        await revoke_department_membership_assignments(session, user.id, old_department_id)
        old_membership = await session.scalar(
            select(DepartmentMembership).where(
                DepartmentMembership.user_id == user.id,
                DepartmentMembership.department_id == old_department_id,
                DepartmentMembership.organization_id == user.organization_id,
            )
        )
        if old_membership is not None:
            await session.delete(old_membership)
    if department_id is not None:
        existing = await session.scalar(
            select(DepartmentMembership.id).where(
                DepartmentMembership.organization_id == user.organization_id,
                DepartmentMembership.user_id == user.id,
                DepartmentMembership.department_id == department_id,
            )
        )
        if existing is None:
            session.add(
                DepartmentMembership(
                    organization_id=user.organization_id,
                    user_id=user.id,
                    department_id=department_id,
                )
            )
    user.department_id = department_id
