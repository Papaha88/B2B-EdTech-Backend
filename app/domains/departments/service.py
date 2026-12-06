"""Department tree: adjacency list (source of truth) + materialized path `/{root}/.../{self}/`."""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import (
    AppError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
    field_error,
)
from app.core.events import emit_event
from app.core.permissions import CurrentUser, get_department
from app.db.base import DepartmentStatus, UserStatus, utcnow
from app.db.models import Department, DepartmentMembership, KBSpace, User


class DepartmentRuleError(ConflictError):
    pass


def _rule(code: str, detail: str, field: str | None = None) -> ConflictError:
    return ConflictError(detail, code=code, errors=[field_error(field, code)] if field else None)


async def lock_tree(session: AsyncSession, organization_id: uuid.UUID) -> None:
    """Serialize structural mutations per tenant."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"departments:{organization_id}"},
    )


def normalize_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not 1 <= len(cleaned) <= 255:
        raise ValidationError.single("name", "INVALID_NAME", "Name must be 1..255 characters")
    return cleaned


@dataclass(slots=True)
class Counters:
    direct: int
    subtree: int
    children: int
    responsible_user_id: uuid.UUID | None = None
    knowledge_space_id: uuid.UUID | None = None


async def default_responsible(session: AsyncSession, organization_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(User.id)
        .where(
            User.organization_id == organization_id,
            User.role_code == "admin",
            User.status == UserStatus.active,
        )
        .order_by(User.created_at, User.id)
        .limit(1)
    )


async def validate_head(
    session: AsyncSession, organization_id: uuid.UUID, head_user_id: uuid.UUID | None
) -> None:
    if head_user_id is not None and not await session.scalar(
        select(User.id).where(
            User.id == head_user_id,
            User.organization_id == organization_id,
            User.status == UserStatus.active,
        )
    ):
        raise ValidationError.single(
            "head_user_id", "INVALID_HEAD", "Head must be an active organization user"
        )


async def compute_counters(session: AsyncSession, organization_id: uuid.UUID) -> dict[uuid.UUID, Counters]:
    rows = (
        await session.execute(
            select(Department.id, Department.path, Department.parent_id, Department.head_user_id).where(
                Department.organization_id == organization_id
            )
        )
    ).all()
    user_departments: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    primary_rows = await session.execute(
        select(User.id, User.department_id)
        .join(Department, Department.id == User.department_id)
        .where(
            User.organization_id == organization_id,
            Department.organization_id == organization_id,
        )
    )
    for user_id, department_id in primary_rows:
        user_departments[user_id].add(department_id)
    extra_rows = await session.execute(
        select(DepartmentMembership.user_id, DepartmentMembership.department_id)
        .join(Department, Department.id == DepartmentMembership.department_id)
        .where(
            DepartmentMembership.organization_id == organization_id,
            Department.organization_id == organization_id,
            Department.status == DepartmentStatus.active,
        )
    )
    for user_id, department_id in extra_rows:
        user_departments[user_id].add(department_id)
    direct: dict[uuid.UUID, int] = defaultdict(int)
    for departments_for_user in user_departments.values():
        for department_id in departments_for_user:
            direct[department_id] += 1
    children: dict[uuid.UUID, int] = defaultdict(int)
    active_users = set(
        await session.scalars(
            select(User.id).where(User.organization_id == organization_id, User.status == UserStatus.active)
        )
    )
    fallback = await default_responsible(session, organization_id)
    spaces = dict(
        (
            await session.execute(
                select(KBSpace.department_id, KBSpace.id).where(
                    KBSpace.organization_id == organization_id, KBSpace.department_id.is_not(None)
                )
            )
        ).all()
    )
    for _, _, parent_id, _ in rows:
        if parent_id:
            children[parent_id] += 1
    result: dict[uuid.UUID, Counters] = {}
    for dept_id, path, _, head_id in rows:
        descendants = {other_id for other_id, other_path, _, _ in rows if other_path.startswith(path)}
        subtree_users = sum(1 for memberships in user_departments.values() if memberships & descendants)
        result[dept_id] = Counters(
            direct.get(dept_id, 0),
            subtree_users,
            children.get(dept_id, 0),
            head_id if head_id in active_users else fallback,
            spaces.get(dept_id),
        )
    return result


def to_response(dept: Department, counters: dict[uuid.UUID, Counters]) -> dict[str, Any]:
    c = counters.get(dept.id) or Counters(0, 0, 0)
    return {
        "id": dept.id,
        "organization_id": dept.organization_id,
        "parent_id": dept.parent_id,
        "name": dept.name,
        "description": dept.description,
        "head_user_id": dept.head_user_id,
        "responsible_user_id": c.responsible_user_id,
        "knowledge_space_id": c.knowledge_space_id,
        "path": dept.path,
        "depth": dept.depth,
        "status": dept.status,
        "direct_employees": c.direct,
        "subtree_employees": c.subtree,
        "children_count": c.children,
        "created_at": dept.created_at,
        "updated_at": dept.updated_at,
    }


async def name_paths(session: AsyncSession, department_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Human-readable `HQ/Engineering` paths for the given department ids."""
    department_ids = {d for d in department_ids if d}
    if not department_ids:
        return {}
    paths = dict(
        (
            await session.execute(
                select(Department.id, Department.path).where(Department.id.in_(department_ids))
            )
        ).all()
    )
    ancestor_ids = {uuid.UUID(p) for path in paths.values() for p in path.strip("/").split("/") if p}
    names = dict(
        (
            await session.execute(
                select(Department.id, Department.name).where(Department.id.in_(ancestor_ids))
            )
        ).all()
    )
    return {
        dept_id: "/".join(names.get(uuid.UUID(p), "?") for p in path.strip("/").split("/") if p)
        for dept_id, path in paths.items()
    }


async def _assert_unique_name(
    session: AsyncSession,
    organization_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> None:
    stmt = select(Department.id).where(
        Department.organization_id == organization_id,
        Department.parent_id.is_(None) if parent_id is None else Department.parent_id == parent_id,
        func.lower(Department.name) == name.lower(),
    )
    if exclude_id:
        stmt = stmt.where(Department.id != exclude_id)
    if await session.scalar(stmt.limit(1)):
        raise _rule(
            "DEPARTMENT_NAME_EXISTS", "Department with this name already exists at this level", "name"
        )


async def _create_node(
    session: AsyncSession,
    organization_id: uuid.UUID,
    name: str,
    parent: Department | None,
) -> Department:
    settings = get_settings()
    total = await session.scalar(
        select(func.count()).select_from(Department).where(Department.organization_id == organization_id)
    )
    if (total or 0) >= settings.departments_max_per_org:
        raise _rule("DEPARTMENT_LIMIT_REACHED", "Department limit for the organization is reached")
    if parent is not None and parent.status != DepartmentStatus.active:
        raise _rule("PARENT_ARCHIVED", "Parent department is archived", "parent_id")
    depth = (parent.depth + 1) if parent else 1
    if depth > settings.departments_max_depth:
        raise ValidationError(
            "Department tree is too deep",
            code="DEPARTMENT_DEPTH_EXCEEDED",
            errors=[field_error("parent_id", "DEPARTMENT_DEPTH_EXCEEDED")],
        )
    await _assert_unique_name(session, organization_id, parent.id if parent else None, name)
    dept_id = uuid.uuid4()
    dept = Department(
        id=dept_id,
        organization_id=organization_id,
        parent_id=parent.id if parent else None,
        name=name,
        path=f"{parent.path if parent else '/'}{dept_id}/",
        depth=depth,
        status=DepartmentStatus.active,
    )
    session.add(dept)
    await session.flush()
    # No ACL rules or KBResponsible rows: department metadata must not grant content rights.
    session.add(
        KBSpace(
            id=uuid.uuid4(),
            organization_id=organization_id,
            department_id=dept.id,
            name=name,
            description=None,
            created_by=None,
        )
    )
    await session.flush()
    return dept


def _created_side_effects(
    session: AsyncSession, dept: Department, actor_id: uuid.UUID | None, actor_type: str = "user"
) -> None:
    record_action(
        session,
        organization_id=dept.organization_id,
        actor_id=actor_id,
        action="department.created",
        target_type="department",
        target_id=dept.id,
        changes={"name": dept.name, "parent_id": dept.parent_id},
        department_id=dept.id,
        actor_type=actor_type,  # type: ignore[arg-type]
    )
    emit_event(
        session,
        "department.created",
        aggregate_type="department",
        aggregate_id=dept.id,
        actor_id=actor_id,
        organization_id=dept.organization_id,
        department_id=dept.id,
        payload={"department_id": dept.id, "parent_id": dept.parent_id, "depth": dept.depth},
    )


async def create_department(
    session: AsyncSession,
    user: CurrentUser,
    name: str,
    parent_id: uuid.UUID | None,
    *,
    description: str | None = None,
    head_user_id: uuid.UUID | None = None,
) -> Department:
    name = normalize_name(name)
    await validate_head(session, user.organization_id, head_user_id)
    await lock_tree(session, user.organization_id)
    parent = await get_department(session, user.organization_id, parent_id) if parent_id else None
    dept = await _create_node(session, user.organization_id, name, parent)
    dept.description = description
    dept.head_user_id = head_user_id
    _created_side_effects(session, dept, user.id)
    return dept


async def update_metadata(
    session: AsyncSession, user: CurrentUser, dept_id: uuid.UUID, changes: dict[str, Any]
) -> Department:
    await lock_tree(session, user.organization_id)
    dept = await get_department(session, user.organization_id, dept_id)
    if "head_user_id" in changes:
        await validate_head(session, user.organization_id, changes["head_user_id"])
    if "name" in changes:
        changes["name"] = normalize_name(changes["name"])
        await _assert_unique_name(session, user.organization_id, dept.parent_id, changes["name"], dept.id)
    before = {
        key: {"before": getattr(dept, key), "after": value}
        for key, value in changes.items()
        if getattr(dept, key) != value
    }
    for key in before:
        setattr(dept, key, changes[key])
    if before:
        await session.flush()
        record_action(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            action="department.updated",
            target_type="department",
            target_id=dept.id,
            changes=before,
            department_id=dept.id,
        )
        emit_event(
            session,
            "department.updated",
            aggregate_type="department",
            aggregate_id=dept.id,
            actor_id=user.id,
            organization_id=user.organization_id,
            department_id=dept.id,
            payload={"department_id": dept.id, "fields": sorted(before)},
        )
    return dept


async def rename_department(
    session: AsyncSession, user: CurrentUser, dept_id: uuid.UUID, name: str
) -> Department:
    name = normalize_name(name)
    dept = await get_department(session, user.organization_id, dept_id)
    if dept.name == name:
        return dept
    await _assert_unique_name(session, user.organization_id, dept.parent_id, name, exclude_id=dept.id)
    old = dept.name
    dept.name = name
    await session.flush()
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="department.updated",
        target_type="department",
        target_id=dept.id,
        changes={"name": {"before": old, "after": name}},
        department_id=dept.id,
    )
    emit_event(
        session,
        "department.updated",
        aggregate_type="department",
        aggregate_id=dept.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        department_id=dept.id,
        payload={"department_id": dept.id, "fields": ["name"]},
    )
    return dept


async def move_department(
    session: AsyncSession, user: CurrentUser, dept_id: uuid.UUID, new_parent_id: uuid.UUID | None
) -> Department:
    settings = get_settings()
    await lock_tree(session, user.organization_id)
    dept = await get_department(session, user.organization_id, dept_id)
    if dept.parent_id == new_parent_id:
        return dept
    new_parent = await get_department(session, user.organization_id, new_parent_id) if new_parent_id else None
    if new_parent is not None:
        if new_parent.id == dept.id or new_parent.path.startswith(dept.path):
            raise _rule("DEPARTMENT_CYCLE", "Cannot move a department into its own subtree", "new_parent_id")
        if new_parent.status != DepartmentStatus.active:
            raise _rule("PARENT_ARCHIVED", "Parent department is archived", "new_parent_id")
    max_depth = await session.scalar(
        select(func.max(Department.depth)).where(
            Department.organization_id == user.organization_id, Department.path.startswith(dept.path)
        )
    )
    new_depth = (new_parent.depth + 1) if new_parent else 1
    delta = new_depth - dept.depth
    if (max_depth or dept.depth) + delta > settings.departments_max_depth:
        raise ValidationError(
            "Department tree is too deep",
            code="DEPARTMENT_DEPTH_EXCEEDED",
            errors=[field_error("new_parent_id", "DEPARTMENT_DEPTH_EXCEEDED")],
        )
    await _assert_unique_name(session, user.organization_id, new_parent_id, dept.name, exclude_id=dept.id)
    old_path = dept.path
    old_parent_id = dept.parent_id
    new_path = f"{new_parent.path if new_parent else '/'}{dept.id}/"
    await session.execute(
        update(Department)
        .where(Department.organization_id == user.organization_id, Department.path.startswith(old_path))
        .values(
            path=func.concat(new_path, func.substr(Department.path, len(old_path) + 1)),
            depth=Department.depth + delta,
            updated_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    await session.execute(update(Department).where(Department.id == dept.id).values(parent_id=new_parent_id))
    await session.refresh(dept)
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="department.moved",
        target_type="department",
        target_id=dept.id,
        changes={"parent_id": {"before": old_parent_id, "after": new_parent_id}},
        department_id=dept.id,
    )
    emit_event(
        session,
        "department.moved",
        aggregate_type="department",
        aggregate_id=dept.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        department_id=dept.id,
        payload={"department_id": dept.id, "old_parent_id": old_parent_id, "new_parent_id": new_parent_id},
    )
    return dept


async def set_status(
    session: AsyncSession, user: CurrentUser, dept_id: uuid.UUID, status: DepartmentStatus
) -> Department:
    if status == DepartmentStatus.active:
        await lock_tree(session, user.organization_id)
    dept = await get_department(session, user.organization_id, dept_id)
    if dept.status == status:
        return dept
    if status == DepartmentStatus.active and dept.parent_id:
        parent = await get_department(session, user.organization_id, dept.parent_id)
        if parent.status != DepartmentStatus.active:
            raise _rule("PARENT_ARCHIVED", "Parent department is archived")
    old = dept.status
    dept.status = status
    await session.flush()
    action = "department.archived" if status == DepartmentStatus.archived else "department.restored"
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action=action,
        target_type="department",
        target_id=dept.id,
        changes={"status": {"before": old, "after": status}},
        department_id=dept.id,
    )
    if status == DepartmentStatus.archived:
        emit_event(
            session,
            "department.archived",
            aggregate_type="department",
            aggregate_id=dept.id,
            actor_id=user.id,
            organization_id=user.organization_id,
            department_id=dept.id,
            payload={"department_id": dept.id},
        )
    else:
        emit_event(
            session,
            "department.updated",
            aggregate_type="department",
            aggregate_id=dept.id,
            actor_id=user.id,
            organization_id=user.organization_id,
            department_id=dept.id,
            payload={"department_id": dept.id, "fields": ["status"]},
        )
    return dept


async def delete_department(session: AsyncSession, user: CurrentUser, dept_id: uuid.UUID) -> None:
    await lock_tree(session, user.organization_id)
    dept = await get_department(session, user.organization_id, dept_id)
    has_children = await session.scalar(select(Department.id).where(Department.parent_id == dept.id).limit(1))
    has_users = await session.scalar(
        select(User.id).where(User.department_id == dept.id).limit(1)
    )
    has_memberships = await session.scalar(
        select(DepartmentMembership.user_id)
        .where(DepartmentMembership.department_id == dept.id)
        .limit(1)
    )
    if has_children or has_users or has_memberships:
        raise _rule("DEPARTMENT_NOT_EMPTY", "Department has children or employees")
    parent_id = dept.parent_id
    await session.delete(dept)
    await session.flush()
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="department.deleted",
        target_type="department",
        target_id=dept_id,
        changes={"name": dept.name, "parent_id": parent_id},
        department_id=dept_id,
    )
    emit_event(
        session,
        "department.deleted",
        aggregate_type="department",
        aggregate_id=dept_id,
        actor_id=user.id,
        organization_id=user.organization_id,
        department_id=dept_id,
        payload={"department_id": dept_id, "parent_id": parent_id},
    )


async def build_tree(session: AsyncSession, organization_id: uuid.UUID) -> list[dict[str, Any]]:
    settings = get_settings()
    active = list(
        await session.scalars(
            select(Department)
            .where(
                Department.organization_id == organization_id, Department.status == DepartmentStatus.active
            )
            .order_by(Department.depth, Department.name, Department.id)
        )
    )
    if len(active) > settings.departments_max_per_org:
        raise PayloadTooLargeError("Department tree is too large", code="TREE_TOO_LARGE")
    counters = await compute_counters(session, organization_id)
    nodes = {d.id: {"department": to_response(d, counters), "children": []} for d in active}
    roots: list[dict[str, Any]] = []
    for dept in active:
        node = nodes[dept.id]
        if dept.parent_id and dept.parent_id in nodes:
            nodes[dept.parent_id]["children"].append(node)
        else:
            roots.append(node)  # roots and active children of archived nodes
    return roots


# ------------------------------------------------------------------ string path resolution


class DepartmentPathError(AppError):
    status_code = 422
    code = "DEPARTMENT_PATH_INVALID"
    title = "Validation error"


def parse_department_path(raw: str) -> list[str]:
    settings = get_settings()
    if len(raw) > 2559:
        raise DepartmentPathError("Department path is too long", code="DEPARTMENT_PATH_INVALID")
    segments = raw.split("/")
    if not raw or any(not s or s != s.strip() or len(s) > 255 for s in segments):
        raise DepartmentPathError("Department path is invalid", code="DEPARTMENT_PATH_INVALID")
    if len(segments) > settings.departments_max_depth:
        raise DepartmentPathError("Department path is too deep", code="DEPARTMENT_DEPTH_EXCEEDED")
    return segments


async def resolve_department_path(
    session: AsyncSession,
    organization_id: uuid.UUID,
    raw: str,
    *,
    actor_id: uuid.UUID | None,
    auto_create: bool | None = None,
    actor_type: str = "user",
) -> Department:
    """Resolve `HQ/Engineering/Backend`, creating missing nodes when allowed."""
    segments = parse_department_path(raw)
    if auto_create is None:
        auto_create = get_settings().csv_auto_create_departments
    if auto_create:
        await lock_tree(session, organization_id)
    parent: Department | None = None
    for segment in segments:
        node = await session.scalar(
            select(Department).where(
                Department.organization_id == organization_id,
                Department.parent_id.is_(None) if parent is None else Department.parent_id == parent.id,
                func.lower(Department.name) == segment.lower(),
            )
        )
        if node is not None:
            if node.status != DepartmentStatus.active:
                raise NotFoundError("Department not found", code="DEPARTMENT_NOT_FOUND")
            parent = node
            continue
        if not auto_create:
            raise NotFoundError("Department not found", code="DEPARTMENT_NOT_FOUND")
        node = await _create_node(session, organization_id, segment, parent)
        _created_side_effects(session, node, actor_id, actor_type)
        parent = node
    assert parent is not None
    return parent
