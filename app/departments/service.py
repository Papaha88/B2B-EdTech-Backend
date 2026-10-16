"""Department tree operations: CRUD, move, archive, subtree queries, CSV paths.

Structure: adjacency list (``parent_id``) is the source of truth; ``path`` is a
derived cache of node IDs ('/{root_id}/.../{self_id}/') for O(index) subtree
lookups. Structural mutations serialize per-tenant with a transaction-scoped
PostgreSQL advisory lock (spec §10).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Iterable

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import (
    DepartmentCycleError,
    DepartmentDepthExceededError,
    DepartmentLimitReachedError,
    DepartmentNameExistsError,
    DepartmentNotFoundError,
    DepartmentNotEmptyError,
    NotFoundError,
    ParentArchivedError,
    TreeTooLargeError,
    ValidationError,
)
from app.departments.models import Department
from app.events.outbox import emit_event
from app.infrastructure.config import get_settings
from app.users.models import User


# --- Path helpers (pure, unit-testable) ---


def parse_department_path(path: str, *, max_depth: int | None = None) -> list[str]:
    """Validate and split a department path like 'HQ/Engineering/Backend'.

    Segments must be 1-255 chars without leading/trailing whitespace; empty
    segments ('A//B') are invalid. Raises ValidationError with
    DEPARTMENT_PATH_INVALID / DEPARTMENT_DEPTH_EXCEEDED codes.
    """
    if max_depth is None:
        max_depth = get_settings().departments_max_depth
    if not path:
        raise ValidationError(
            "Department path is empty",
            errors=[{"field": "department", "code": "DEPARTMENT_PATH_INVALID"}],
        )
    segments = path.split("/")
    for segment in segments:
        if not segment or segment != segment.strip() or len(segment) > 255:
            raise ValidationError(
                "Invalid department path segment",
                errors=[{"field": "department", "code": "DEPARTMENT_PATH_INVALID"}],
            )
    if len(segments) > max_depth:
        raise ValidationError(
            "Department path exceeds the maximum depth",
            errors=[{"field": "department", "code": "DEPARTMENT_DEPTH_EXCEEDED"}],
        )
    return segments


def build_path(parent_path: str | None, department_id: uuid.UUID) -> str:
    """Materialized path of a node: parent path (or '/') + id + '/'."""
    return (parent_path or "/") + f"{department_id}/"


# --- Tenant-scoped access ---


async def get_department_scoped(
    session: AsyncSession, *, organization_id: uuid.UUID, department_id: uuid.UUID
) -> Department:
    """Tenant-scoped department fetch; uniform 404 for other tenants."""
    department = await session.get(Department, department_id)
    if department is None or department.organization_id != organization_id:
        raise NotFoundError("Department not found")
    return department


async def _acquire_tree_lock(session: AsyncSession, organization_id: uuid.UUID) -> None:
    """Serialize structural tree mutations per tenant (transaction-scoped)."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:org_id, 0))"),
        {"org_id": str(organization_id)},
    )


async def _sibling_exists(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    query = select(func.count()).select_from(Department).where(
        Department.organization_id == organization_id,
        Department.name == name,
    )
    if parent_id is None:
        query = query.where(Department.parent_id.is_(None))
    else:
        query = query.where(Department.parent_id == parent_id)
    if exclude_id is not None:
        query = query.where(Department.id != exclude_id)
    return (await session.execute(query)).scalar_one() > 0


# --- Mutations ---


async def _create_node(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    name: str,
    parent: Department | None,
) -> Department:
    """Insert one node with path/depth derived from an active parent."""
    settings = get_settings()
    await _acquire_tree_lock(session, organization_id)
    count = (
        await session.execute(
            select(func.count())
            .select_from(Department)
            .where(Department.organization_id == organization_id)
        )
    ).scalar_one()
    if count >= settings.departments_max_per_org:
        raise DepartmentLimitReachedError(
            "Department limit reached for this organization"
        )
    depth = 1 if parent is None else parent.depth + 1
    if depth > settings.departments_max_depth:
        raise DepartmentDepthExceededError("Department depth limit exceeded")
    if await _sibling_exists(
        session,
        organization_id=organization_id,
        parent_id=parent.id if parent else None,
        name=name,
    ):
        raise DepartmentNameExistsError(
            "A department with this name already exists among siblings"
        )
    new_id = uuid.uuid4()
    department = Department(
        id=new_id,
        organization_id=organization_id,
        parent_id=parent.id if parent else None,
        name=name,
        path=build_path(parent.path if parent else None, new_id),
        depth=depth,
        status="active",
    )
    session.add(department)
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="department.created", target_type="department", target_id=department.id, department_id=department.id, changes={"name": name, "parent_id": str(department.parent_id) if department.parent_id else None})
    await emit_event(
        session,
        event_type="department.created",
        aggregate_type="department",
        aggregate_id=department.id,
        actor_id=actor_id,
        organization_id=organization_id,
        department_id=department.id,
        payload={
            "parent_id": str(department.parent_id) if department.parent_id else None,
            "name": name,
            "path": department.path,
            "depth": depth,
        },
    )
    return department


async def create_department(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    parent_id: uuid.UUID | None = None,
) -> Department:
    name = name.strip()
    if not name:
        raise ValidationError(
            "Department name is required",
            errors=[{"field": "name", "code": "REQUIRED_FIELD_MISSING"}],
        )
    # Acquire the tree lock BEFORE reading the parent: without it, a
    # concurrent move/archive could change the parent's path or status
    # between the read here and the insert in _create_node.
    await _acquire_tree_lock(session, organization_id)
    parent: Department | None = None
    if parent_id is not None:
        parent = await get_department_scoped(
            session, organization_id=organization_id, department_id=parent_id
        )
        if parent.status != "active":
            raise ParentArchivedError("Parent department is archived")
    return await _create_node(
        session, organization_id=organization_id, actor_id=actor_id, name=name, parent=parent
    )


async def rename_department(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    department_id: uuid.UUID,
    name: str,
) -> Department:
    department = await get_department_scoped(
        session, organization_id=organization_id, department_id=department_id
    )
    name = name.strip()
    if not name:
        raise ValidationError(
            "Department name is required",
            errors=[{"field": "name", "code": "REQUIRED_FIELD_MISSING"}],
        )
    if name != department.name and await _sibling_exists(
        session,
        organization_id=organization_id,
        parent_id=department.parent_id,
        name=name,
        exclude_id=department.id,
    ):
        raise DepartmentNameExistsError(
            "A department with this name already exists among siblings"
        )
    old_name = department.name
    department.name = name
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="department.updated", target_type="department", target_id=department.id, changes={"name": {"before": old_name, "after": name}})
    await emit_event(
        session,
        event_type="department.updated",
        aggregate_type="department",
        aggregate_id=department.id,
        actor_id=actor_id,
        organization_id=organization_id,
        department_id=department.id,
        payload={"fields": ["name"]},
    )
    return department


async def move_department(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    department_id: uuid.UUID,
    new_parent_id: uuid.UUID | None,
) -> Department:
    """Move a subtree atomically: lock, validate, bulk-rewrite paths, emit."""
    await _acquire_tree_lock(session, organization_id)
    moved = (
        await session.execute(
            select(Department)
            .where(
                Department.id == department_id,
                Department.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if moved is None:
        raise NotFoundError("Department not found")
    if new_parent_id == moved.id:
        raise DepartmentCycleError("Cannot move a department into itself")

    new_parent: Department | None = None
    if new_parent_id is not None:
        new_parent = (
            await session.execute(
                select(Department)
                .where(
                    Department.id == new_parent_id,
                    Department.organization_id == organization_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if new_parent is None:
            raise NotFoundError("Department not found")
        if new_parent.path.startswith(moved.path):
            raise DepartmentCycleError(
                "Cannot move a department into its own subtree"
            )
        if new_parent.status != "active":
            raise ParentArchivedError("New parent department is archived")

    old_parent_id = moved.parent_id
    if new_parent_id == old_parent_id:
        return moved  # idempotent: already in the requested position

    settings = get_settings()
    max_depth_in_subtree = (
        await session.execute(
            select(func.max(Department.depth)).where(
                Department.organization_id == organization_id,
                Department.path.like(moved.path + "%"),
            )
        )
    ).scalar_one()
    subtree_height = (max_depth_in_subtree or moved.depth) - moved.depth
    new_depth = 1 if new_parent is None else new_parent.depth + 1
    if new_depth + subtree_height > settings.departments_max_depth:
        raise DepartmentDepthExceededError("Department depth limit exceeded")
    if await _sibling_exists(
        session,
        organization_id=organization_id,
        parent_id=new_parent_id,
        name=moved.name,
        exclude_id=moved.id,
    ):
        raise DepartmentNameExistsError(
            "A department with this name already exists among siblings"
        )

    old_prefix = moved.path
    new_prefix = build_path(new_parent.path if new_parent else None, moved.id)
    delta = new_depth - moved.depth
    bulk = await session.execute(
        text(
            "UPDATE departments SET path = :new_prefix || substring(path from length(:old_prefix) + 1), "
            "depth = depth + :delta, updated_at = now() "
            "WHERE organization_id = :org_id AND path LIKE :pattern"
        ),
        {
            "new_prefix": new_prefix,
            "old_prefix": old_prefix,
            "delta": delta,
            "org_id": str(organization_id),
            "pattern": old_prefix + "%",
        },
    )
    affected_nodes = bulk.rowcount or 0
    # parent_id is set on the ORM object (a Core UPDATE would not sync it)
    moved.parent_id = new_parent_id
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="department.moved", target_type="department", target_id=moved.id, changes={"parent_id": {"before": str(old_parent_id) if old_parent_id else None, "after": str(new_parent_id) if new_parent_id else None}})
    # The raw bulk UPDATE bypasses the ORM identity map: sync every other
    # in-session department of the moved subtree so subsequent reads in the
    # same transaction see the rewritten paths/depths instead of stale ones.
    # (session.expire would also expire primary keys, breaking sync access
    # to .id outside a greenlet context.)
    for obj in session.identity_map.values():
        if (
            obj is not moved
            and isinstance(obj, Department)
            and obj.organization_id == organization_id
            and obj.path.startswith(old_prefix)
        ):
            obj.path = new_prefix + obj.path[len(old_prefix):]
            obj.depth += delta
    await session.flush()
    await session.refresh(moved)
    await emit_event(
        session,
        event_type="department.moved",
        aggregate_type="department",
        aggregate_id=moved.id,
        actor_id=actor_id,
        organization_id=organization_id,
        department_id=moved.id,
        payload={
            "old_parent_id": str(old_parent_id) if old_parent_id else None,
            "new_parent_id": str(new_parent_id) if new_parent_id else None,
            "affected_nodes": affected_nodes,
        },
    )
    return moved


async def archive_department(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    department_id: uuid.UUID,
) -> Department:
    """Soft-deactivate a node; the subtree is not archived cascade-style."""
    department = await get_department_scoped(
        session, organization_id=organization_id, department_id=department_id
    )
    if department.status == "archived":
        return department  # idempotent
    department.status = "archived"
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="department.archived", target_type="department", target_id=department.id, changes={"status": "archived"})
    await emit_event(
        session,
        event_type="department.archived",
        aggregate_type="department",
        aggregate_id=department.id,
        actor_id=actor_id,
        organization_id=organization_id,
        department_id=department.id,
        payload={},
    )
    return department


async def restore_department(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    department_id: uuid.UUID,
) -> Department:
    await _acquire_tree_lock(session, organization_id)
    department = await get_department_scoped(
        session, organization_id=organization_id, department_id=department_id
    )
    if department.status == "active":
        return department  # idempotent
    if department.parent_id is not None:
        parent = await session.get(Department, department.parent_id)
        # Defense in depth: parent must exist, be active and belong to the
        # same tenant (spec §5.3 invariant 1)
        if (
            parent is None
            or parent.status != "active"
            or parent.organization_id != organization_id
        ):
            raise ParentArchivedError("Parent department is archived")
    department.status = "active"
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="department.restored", target_type="department", target_id=department.id, changes={"status": "active"})
    await emit_event(
        session,
        event_type="department.updated",
        aggregate_type="department",
        aggregate_id=department.id,
        actor_id=actor_id,
        organization_id=organization_id,
        department_id=department.id,
        payload={"fields": ["status"]},
    )
    return department


async def delete_department(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Hard-delete an empty leaf only; otherwise 409 DEPARTMENT_NOT_EMPTY."""
    await _acquire_tree_lock(session, organization_id)
    department = await get_department_scoped(
        session, organization_id=organization_id, department_id=department_id
    )
    children = (
        await session.execute(
            select(func.count())
            .select_from(Department)
            .where(
                Department.organization_id == organization_id,
                Department.parent_id == department_id,
            )
        )
    ).scalar_one()
    if children > 0:
        raise DepartmentNotEmptyError("Department has child departments")
    employees = (
        await session.execute(
            select(func.count()).select_from(User).where(User.department_id == department_id)
        )
    ).scalar_one()
    if employees > 0:
        raise DepartmentNotEmptyError("Department has assigned employees")
    name = department.name
    await session.delete(department)
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="department.deleted", target_type="department", target_id=department_id, changes={"name": name})
    await emit_event(
        session,
        event_type="department.deleted",
        aggregate_type="department",
        aggregate_id=department_id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"name": name},
    )


# --- Reads ---


@dataclass
class DepartmentCounters:
    direct_employees: int = 0
    subtree_employees: int = 0
    children_count: int = 0


async def _counters_by_id(
    session: AsyncSession, organization_id: uuid.UUID
) -> dict[uuid.UUID, DepartmentCounters]:
    """Counters for every node of the org tree (bounded by max_per_org)."""
    departments = list(
        (
            await session.execute(
                select(Department).where(Department.organization_id == organization_id)
            )
        ).scalars()
    )
    direct_result = await session.execute(
        select(User.department_id, func.count())
        .where(
            User.organization_id == organization_id,
            User.department_id.isnot(None),
        )
        .group_by(User.department_id)
    )
    direct = {dept_id: count for dept_id, count in direct_result}
    counters: dict[uuid.UUID, DepartmentCounters] = {}
    for department in departments:
        subtree_employees = sum(
            direct.get(other.id, 0)
            for other in departments
            if other.path.startswith(department.path)
        )
        children_count = sum(1 for other in departments if other.parent_id == department.id)
        counters[department.id] = DepartmentCounters(
            direct_employees=direct.get(department.id, 0),
            subtree_employees=subtree_employees,
            children_count=children_count,
        )
    return counters


async def get_department(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
) -> tuple[Department, DepartmentCounters]:
    department = await get_department_scoped(
        session, organization_id=organization_id, department_id=department_id
    )
    direct_employees = (
        await session.execute(
            select(func.count()).select_from(User).where(User.department_id == department_id)
        )
    ).scalar_one()
    subtree_employees = (
        await session.execute(
            select(func.count())
            .select_from(User)
            .join(Department, User.department_id == Department.id)
            .where(
                User.organization_id == organization_id,
                Department.path.like(department.path + "%"),
            )
        )
    ).scalar_one()
    children_count = (
        await session.execute(
            select(func.count())
            .select_from(Department)
            .where(
                Department.organization_id == organization_id,
                Department.parent_id == department_id,
            )
        )
    ).scalar_one()
    return department, DepartmentCounters(
        direct_employees=direct_employees,
        subtree_employees=subtree_employees,
        children_count=children_count,
    )


async def list_departments(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    limit: int,
    offset: int,
    parent_id: uuid.UUID | None = None,
    include_archived: bool = False,
    search: str | None = None,
) -> tuple[list[tuple[Department, DepartmentCounters]], int]:
    """Flat paginated list; stable order by name, then id."""
    filters = [Department.organization_id == organization_id]
    if not include_archived:
        filters.append(Department.status == "active")
    if parent_id is not None:
        filters.append(Department.parent_id == parent_id)
    if search:
        filters.append(Department.name.ilike(f"%{search}%"))
    total = (
        await session.execute(
            select(func.count()).select_from(Department).where(*filters)
        )
    ).scalar_one()
    result = await session.execute(
        select(Department)
        .where(*filters)
        .order_by(Department.name, Department.id)
        .limit(limit)
        .offset(offset)
    )
    departments = list(result.scalars())
    counters = await _counters_by_id(session, organization_id)
    return (
        [(d, counters.get(d.id, DepartmentCounters())) for d in departments],
        total,
    )


async def get_tree(
    session: AsyncSession, *, organization_id: uuid.UUID
) -> list[dict[str, Any]]:
    """Whole active tree in one response; 413 TREE_TOO_LARGE above the limit.

    Active children of archived parents surface as tree roots: the archived
    node itself is hidden (spec §7.5) but its active subtree stays visible.
    """
    settings = get_settings()
    departments = list(
        (
            await session.execute(
                select(Department)
                .where(
                    Department.organization_id == organization_id,
                    Department.status == "active",
                )
                .order_by(Department.name, Department.id)
            )
        ).scalars()
    )
    if len(departments) > settings.departments_max_per_org:
        raise TreeTooLargeError(
            "Department tree exceeds the organization limit; "
            "use /departments/{department_id}/subtree instead"
        )
    counters = await _counters_by_id(session, organization_id)
    nodes: dict[uuid.UUID, dict[str, Any]] = {}
    for department in departments:
        nodes[department.id] = {
            "department": (department, counters.get(department.id, DepartmentCounters())),
            "children": [],
        }
    roots: list[dict[str, Any]] = []
    for department in departments:
        node = nodes[department.id]
        parent_node = nodes.get(department.parent_id) if department.parent_id else None
        if parent_node is not None:
            parent_node["children"].append(node)
        else:
            roots.append(node)
    return roots


async def get_subtree(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
    limit: int,
    offset: int,
    include_archived: bool = False,
) -> tuple[list[tuple[Department, DepartmentCounters]], int]:
    """Flat subtree of a node (path prefix match), ordered by path."""
    node = await get_department_scoped(
        session, organization_id=organization_id, department_id=department_id
    )
    filters = [
        Department.organization_id == organization_id,
        Department.path.like(node.path + "%"),
    ]
    if not include_archived:
        filters.append(Department.status == "active")
    total = (
        await session.execute(
            select(func.count()).select_from(Department).where(*filters)
        )
    ).scalar_one()
    result = await session.execute(
        select(Department)
        .where(*filters)
        .order_by(Department.path)
        .limit(limit)
        .offset(offset)
    )
    departments = list(result.scalars())
    counters = await _counters_by_id(session, organization_id)
    return (
        [(d, counters.get(d.id, DepartmentCounters())) for d in departments],
        total,
    )


async def list_subtree_employees(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[User], int]:
    """Employees bound to any node of the subtree (path prefix match)."""
    node = await get_department_scoped(
        session, organization_id=organization_id, department_id=department_id
    )
    filters = [
        User.organization_id == organization_id,
        Department.path.like(node.path + "%"),
    ]
    total = (
        await session.execute(
            select(func.count())
            .select_from(User)
            .join(Department, User.department_id == Department.id)
            .where(*filters)
        )
    ).scalar_one()
    result = await session.execute(
        select(User)
        .join(Department, User.department_id == Department.id)
        .where(*filters)
        .order_by(User.created_at, User.id)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars()), total


# --- Human-readable paths ---


async def department_paths_map(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    department_ids: Iterable[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """Human-readable path names ('HQ/Engineering') for the given nodes.

    Computed on the fly from the materialized ID path; never stored, so
    renames are reflected immediately.
    """
    ids = {d for d in department_ids if d is not None}
    if not ids:
        return {}
    departments = list(
        (
            await session.execute(
                select(Department).where(
                    Department.organization_id == organization_id,
                    Department.id.in_(ids),
                )
            )
        ).scalars()
    )
    if not departments:
        return {}
    ancestor_ids: set[uuid.UUID] = set()
    for department in departments:
        for part in department.path.strip("/").split("/"):
            if part:
                ancestor_ids.add(uuid.UUID(part))
    names_result = await session.execute(
        select(Department.id, Department.name).where(
            Department.organization_id == organization_id,
            Department.id.in_(ancestor_ids),
        )
    )
    names = {row[0]: row[1] for row in names_result}
    result: dict[uuid.UUID, str] = {}
    for department in departments:
        segments = [
            names[uuid.UUID(part)]
            for part in department.path.strip("/").split("/")
            if part and uuid.UUID(part) in names
        ]
        result[department.id] = "/".join(segments)
    return result


# --- CSV / invite path resolution ---


async def resolve_department_path(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    path: str,
    actor_id: uuid.UUID | None = None,
    auto_create: bool | None = None,
) -> Department | None:
    """Resolve 'HQ/Engineering/Backend' to the leaf department node.

    Missing segments are created cascade-style when auto_create is enabled
    (config ``csv_auto_create_departments`` by default), respecting org
    limits. Idempotent: resolving an existing path never duplicates nodes.
    """
    value = path.strip()
    if not value:
        return None
    segments = parse_department_path(value)
    if auto_create is None:
        auto_create = get_settings().csv_auto_create_departments
    current: Department | None = None
    for segment in segments:
        query = select(Department).where(
            Department.organization_id == organization_id,
            Department.name == segment,
        )
        if current is None:
            query = query.where(Department.parent_id.is_(None))
        else:
            query = query.where(Department.parent_id == current.id)
        found = (await session.execute(query)).scalar_one_or_none()
        if found is not None:
            if found.status != "active":
                # Archived nodes are not valid assignment targets; creating a
                # same-named sibling would violate sibling uniqueness.
                raise DepartmentNotFoundError("Department not found")
            current = found
            continue
        if not auto_create:
            raise DepartmentNotFoundError("Department not found")
        current = await _create_node(
            session,
            organization_id=organization_id,
            actor_id=actor_id,
            name=segment,
            parent=current,
        )
    return current
