"""Colleagues to invite: search inside the company, departments, and the final attendee list.

Only active users of the caller's own company are ever returned or accepted. A department is turned
into the people who are in it (sub-departments included) at that moment; later moves between
departments do not change a meeting that already exists.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import AppError, ValidationError, field_error
from app.core.permissions import CurrentUser, get_active_department
from app.db.base import DepartmentStatus, UserStatus
from app.db.models import Department, DepartmentMembership, User
from app.domains.departments.service import name_paths


@dataclass(frozen=True, slots=True)
class Colleague:
    user: User
    department_name: str | None


@dataclass(frozen=True, slots=True)
class DepartmentChoice:
    department: Department
    path: str  # human-readable: "HQ/Sales"
    members: int  # active people who would be invited, sub-departments included


def _active(org_id: uuid.UUID) -> list[object]:
    return [User.organization_id == org_id, User.status == UserStatus.active]


async def search(
    session: AsyncSession,
    user: CurrentUser,
    *,
    query: str | None,
    department_id: uuid.UUID | None,
    limit: int,
) -> list[Colleague]:
    """Active colleagues by name, surname or email; every word of the query must match something."""
    primary_department = Department.__table__.alias("primary_department")
    primary_name = (
        select(primary_department.c.name)
        .where(primary_department.c.id == User.department_id)
        .scalar_subquery()
    )
    stmt = select(User, primary_name.label("department_name"))
    stmt = stmt.where(*_active(user.organization_id), User.id != user.id)
    if department_id is not None:
        dept = await get_active_department(session, user.organization_id, department_id)
        subtree_ids = select(Department.id).where(
            Department.organization_id == user.organization_id,
            Department.path.startswith(dept.path, autoescape=True),
        )
        stmt = stmt.where(
            (User.department_id.in_(subtree_ids))
            | User.id.in_(
                select(DepartmentMembership.user_id).where(
                    DepartmentMembership.organization_id == user.organization_id,
                    DepartmentMembership.department_id.in_(subtree_ids),
                )
            )
        )
    for word in (query or "").split()[:5]:
        stmt = stmt.where(
            or_(
                User.first_name.icontains(word, autoescape=True),
                User.last_name.icontains(word, autoescape=True),
                User.email.icontains(word, autoescape=True),
            )
        )
    rows = await session.execute(stmt.order_by(User.last_name, User.first_name, User.id).limit(limit))
    return [Colleague(user=person, department_name=name) for person, name in rows]


async def departments(
    session: AsyncSession, user: CurrentUser, *, query: str | None, limit: int
) -> list[DepartmentChoice]:
    """Active departments of the company with the number of people an invitation would reach."""
    org_id = user.organization_id
    stmt = select(Department).where(
        Department.organization_id == org_id, Department.status == DepartmentStatus.active
    )
    if query and query.strip():
        stmt = stmt.where(Department.name.icontains(query.strip(), autoescape=True))
    found = list(await session.scalars(stmt.order_by(Department.name, Department.id).limit(limit)))
    if not found:
        return []
    member = Department.__table__.alias("member_department")
    counts = dict(
        (
            await session.execute(
                select(Department.id, func.count(func.distinct(User.id)))
                .select_from(Department)
                .join(member, member.c.path.startswith(Department.path))
                .join(
                    DepartmentMembership,
                    (DepartmentMembership.department_id == member.c.id)
                    & (DepartmentMembership.organization_id == org_id),
                    isouter=True,
                )
                .join(
                    User,
                    (User.id == DepartmentMembership.user_id)
                    | (User.department_id == member.c.id),
                )
                .where(Department.id.in_([d.id for d in found]), *_active(org_id))
                .group_by(Department.id)
            )
        ).all()
    )
    paths = await name_paths(session, {d.id for d in found})
    return [
        DepartmentChoice(department=d, path=paths.get(d.id, d.name), members=counts.get(d.id, 0))
        for d in found
    ]


async def department_members(
    session: AsyncSession, user: CurrentUser, department_id: uuid.UUID
) -> set[uuid.UUID]:
    """Active people of the department and its sub-departments, as of now."""
    try:
        dept = await get_active_department(session, user.organization_id, department_id)
    except AppError as exc:  # unknown, another company's or archived: the same answer
        raise ValidationError.single(
            "department_id", "DEPARTMENT_NOT_FOUND", "Department not found or archived"
        ) from exc
    rows = await session.scalars(
        select(User.id)
        .outerjoin(DepartmentMembership, DepartmentMembership.user_id == User.id)
        .where(
            *_active(user.organization_id),
            (
                User.department_id.in_(
                    select(Department.id).where(
                        Department.organization_id == user.organization_id,
                        Department.path.startswith(dept.path, autoescape=True),
                    )
                )
            )
            | (
                (DepartmentMembership.organization_id == user.organization_id)
                & DepartmentMembership.department_id.in_(
                    select(Department.id).where(
                        Department.organization_id == user.organization_id,
                        Department.path.startswith(dept.path, autoescape=True),
                    )
                )
            ),
        )
        .distinct()
    )
    return set(rows)


async def resolve_attendees(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    *,
    attendee_ids: list[uuid.UUID],
    department_id: uuid.UUID | None,
    organizer_id: uuid.UUID,
) -> set[uuid.UUID]:
    """People to invite: the chosen colleagues plus the department, each once, without the organizer.
    An id that is not an active user of this company rejects the whole request."""
    chosen = set(attendee_ids)
    if chosen:
        known = set(
            await session.scalars(select(User.id).where(User.id.in_(chosen), *_active(user.organization_id)))
        )
        unknown = sorted(str(i) for i in chosen - known)
        if unknown:
            raise ValidationError(
                "Some attendees are not active users of your company",
                errors=[field_error("attendee_ids", "ATTENDEE_NOT_FOUND", user_id) for user_id in unknown],
            )
    if department_id is not None:
        chosen |= await department_members(session, user, department_id)
    chosen.discard(organizer_id)
    if len(chosen) > settings.calendar_max_attendees:
        raise ValidationError.single(
            "attendee_ids",
            "TOO_MANY_ATTENDEES",
            f"A meeting may have at most {settings.calendar_max_attendees} attendees",
        )
    return chosen
