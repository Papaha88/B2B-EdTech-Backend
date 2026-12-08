import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import AssignmentStatus, UserStatus, utcnow
from app.db.models import (
    Assignment,
    Department,
    DepartmentMembership,
    KBSpace,
    Lesson,
    Project,
    ProjectLearning,
    ProjectMember,
    ProjectTask,
    ProjectTaskAssignee,
    ProjectTaskDependency,
    User,
)
from app.domains.assignments.service import revoke_assignment
from app.domains.departments.memberships import lock_organization
from app.domains.departments.service import default_responsible

TASK_STATUSES = frozenset({"backlog", "ready", "in_progress", "in_review", "done"})


def validate_task_plan_dependencies(count: int, dependencies: list[list[int]]) -> None:
    if len(dependencies) != count:
        raise ValidationError.single(
            "tasks", "INVALID_DEPENDENCIES", "Dependency lists must match the task count"
        )
    graph: list[list[int]] = [[] for _ in range(count)]
    for index, items in enumerate(dependencies):
        for dependency in items:
            if (
                not isinstance(dependency, int)
                or isinstance(dependency, bool)
                or dependency < 0
                or dependency >= count
                or dependency == index
            ):
                raise ValidationError.single(
                    "tasks", "INVALID_DEPENDENCIES", "Dependencies must point to another task in the plan"
                )
            if dependency not in graph[index]:
                graph[index].append(dependency)
    visiting: set[int] = set()
    visited: set[int] = set()

    def visit(node: int) -> None:
        if node in visiting:
            raise ValidationError.single(
                "tasks", "DEPENDENCY_CYCLE", "Task dependencies cannot contain a cycle"
            )
        if node in visited:
            return
        visiting.add(node)
        for dependency in graph[node]:
            visit(dependency)
        visiting.remove(node)
        visited.add(node)

    for node in range(count):
        visit(node)


def manages(project: Project, user: CurrentUser) -> bool:
    return user.is_admin or project.manager_id == user.id


async def project(
    session: AsyncSession, user: CurrentUser, project_id: uuid.UUID, *, manage: bool = False
) -> Project:
    row = await session.scalar(
        select(Project).where(
            Project.id == project_id,
            Project.organization_id == user.organization_id,
            Project.archived_at.is_(None),
        )
    )
    if row is None:
        raise NotFoundError("Project not found")
    if not manages(row, user):
        membership = await session.scalar(
            select(ProjectMember.id).where(
                ProjectMember.project_id == row.id,
                ProjectMember.user_id == user.id,
            )
        )
        if membership is None:
            raise NotFoundError("Project not found")
        if manage:
            raise ForbiddenError(
                "Only the project manager or organization administrator may manage the project"
            )
    return row


def audit(session: AsyncSession, user: CurrentUser, row: Project, action: str) -> None:
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action=action,
        target_type="project",
        target_id=row.id,
    )


async def active_user(session: AsyncSession, user: CurrentUser, user_id: uuid.UUID) -> User:
    member = await session.scalar(
        select(User).where(
            User.id == user_id,
            User.organization_id == user.organization_id,
            User.status == UserStatus.active,
        )
    )
    if member is None:
        raise ValidationError.single(
            "user_id", "ACTIVE_EMPLOYEE_REQUIRED", "Choose an active employee of this organization"
        )
    return member


async def response(session: AsyncSession, user: CurrentUser, row: Project) -> dict[str, Any]:
    space_id = await session.scalar(select(KBSpace.id).where(KBSpace.project_id == row.id))
    count = await session.scalar(
        select(func.count()).select_from(ProjectMember).where(ProjectMember.project_id == row.id)
    )
    responsible = row.manager_id
    if responsible is not None:
        responsible = await session.scalar(
            select(User.id).where(User.id == responsible, User.status == UserStatus.active)
        )
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "manager_id": row.manager_id,
        "responsible_user_id": responsible or await default_responsible(session, user.organization_id),
        "knowledge_space_id": space_id,
        "can_manage": manages(row, user),
        "can_delete": user.is_admin,
        "member_count": count or 0,
    }


async def set_member(
    session: AsyncSession, user: CurrentUser, row: Project, user_id: uuid.UUID, level: str
) -> ProjectMember:
    organization = await lock_organization(session, user.organization_id)
    await active_user(session, user, user_id)
    member = await session.scalar(
        select(ProjectMember).where(ProjectMember.project_id == row.id, ProjectMember.user_id == user_id)
    )
    if member is None:
        used = await session.scalar(
            select(func.count())
            .select_from(ProjectMember)
            .join(Project)
            .where(
                ProjectMember.user_id == user_id,
                Project.organization_id == user.organization_id,
                Project.archived_at.is_(None),
            )
        )
        cap = organization.max_projects_per_employee
        if cap is not None and (used or 0) >= cap:
            raise ConflictError(
                f"Employee project membership limit of {cap} is reached", code="MEMBERSHIP_LIMIT_REACHED"
            )
        member = ProjectMember(project_id=row.id, user_id=user_id, access_level=level)
        session.add(member)
    else:
        member.access_level = level
    await session.flush()
    session.info.pop("kb_principal", None)
    audit(session, user, row, "project.member_updated")
    return member


async def remove_member(session: AsyncSession, user: CurrentUser, row: Project, user_id: uuid.UUID) -> None:
    await lock_organization(session, user.organization_id)
    member = await session.scalar(
        select(ProjectMember).where(ProjectMember.project_id == row.id, ProjectMember.user_id == user_id)
    )
    if member is None:
        raise NotFoundError("Project member not found")
    await session.delete(member)
    await session.execute(
        delete(ProjectTaskAssignee).where(
            ProjectTaskAssignee.user_id == user_id,
            ProjectTaskAssignee.task_id.in_(select(ProjectTask.id).where(ProjectTask.project_id == row.id)),
        )
    )
    # Keep work issued through another project or a department assignment intact.
    links = list(
        await session.scalars(
            select(ProjectLearning)
            .join(Assignment)
            .where(
                ProjectLearning.project_id == row.id,
                Assignment.employee_id == user_id,
                Assignment.status.in_((AssignmentStatus.assigned, AssignmentStatus.in_progress)),
            )
        )
    )
    for link in links:
        assignment = await session.get(Assignment, link.assignment_id)
        other_project = await session.scalar(
            select(ProjectLearning.id).where(
                ProjectLearning.assignment_id == link.assignment_id,
                ProjectLearning.project_id != row.id,
            )
        )
        if assignment is not None and assignment.source_department_id is None and other_project is None:
            current_user = CurrentUser(
                id=user.id,
                organization_id=user.organization_id,
                email=user.email,
                first_name=user.first_name,
                last_name=user.last_name,
                role_code=user.role_code,
                department_id=user.department_id,
            )
            await revoke_assignment(session, current_user, assignment.id)
        await session.delete(link)
    await session.flush()
    session.info.pop("kb_principal", None)
    audit(session, user, row, "project.member_removed")


async def assignees(
    session: AsyncSession,
    user: CurrentUser,
    row: Project,
    employee_ids: list[uuid.UUID],
    department_ids: list[uuid.UUID],
) -> set[uuid.UUID]:
    members = set(
        await session.scalars(
            select(ProjectMember.user_id)
            .join(User)
            .where(
                ProjectMember.project_id == row.id,
                User.status == UserStatus.active,
                User.organization_id == user.organization_id,
            )
        )
    )
    chosen = set(employee_ids)
    if not chosen <= members:
        raise ValidationError.single(
            "employee_ids", "PROJECT_MEMBER_REQUIRED", "All assignees must be active project participants"
        )
    for department_id in set(department_ids):
        department = await session.scalar(
            select(Department).where(
                Department.id == department_id,
                Department.organization_id == user.organization_id,
            )
        )
        if department is None:
            raise NotFoundError("Department not found")
        subtree = select(Department.id).where(
            Department.organization_id == user.organization_id, Department.path.startswith(department.path)
        )
        people = set(
            await session.scalars(
                select(User.id).where(
                    User.id.in_(members),
                    or_(
                        User.department_id.in_(subtree),
                        User.id.in_(
                            select(DepartmentMembership.user_id).where(
                                DepartmentMembership.organization_id == user.organization_id,
                                DepartmentMembership.department_id.in_(subtree),
                            )
                        ),
                    ),
                )
            )
        )
        chosen |= people
    return chosen


async def replace_dependencies(
    session: AsyncSession, project_row: Project, task: ProjectTask, depends_on_ids: list[uuid.UUID]
) -> None:
    unique_ids = list(dict.fromkeys(depends_on_ids))
    if task.id in unique_ids:
        raise ValidationError.single(
            "depends_on_task_ids", "DEPENDENCY_CYCLE", "A task cannot depend on itself"
        )
    existing = list(
        await session.scalars(
            select(ProjectTask).where(
                ProjectTask.project_id == project_row.id,
                ProjectTask.id.in_(unique_ids) if unique_ids else False,
            )
        )
    )
    if {item.id for item in existing} != set(unique_ids):
        raise ValidationError.single(
            "depends_on_task_ids",
            "PROJECT_TASK_REQUIRED",
            "Dependencies must reference tasks in this project",
        )
    current_graph: dict[uuid.UUID, set[uuid.UUID]] = {}
    edges = await session.execute(
        select(ProjectTaskDependency.task_id, ProjectTaskDependency.depends_on_task_id)
        .join(ProjectTask, ProjectTask.id == ProjectTaskDependency.task_id)
        .where(ProjectTask.project_id == project_row.id, ProjectTaskDependency.task_id != task.id)
    )
    for task_id, depends_id in edges:
        current_graph.setdefault(task_id, set()).add(depends_id)
    current_graph[task.id] = set(unique_ids)

    def reaches(start: uuid.UUID, target: uuid.UUID, seen: set[uuid.UUID]) -> bool:
        if start == target:
            return True
        if start in seen:
            return False
        seen.add(start)
        return any(reaches(next_id, target, seen) for next_id in current_graph.get(start, set()))

    if any(reaches(depends_id, task.id, set()) for depends_id in unique_ids):
        raise ValidationError.single(
            "depends_on_task_ids", "DEPENDENCY_CYCLE", "Task dependencies cannot contain a cycle"
        )
    await session.execute(delete(ProjectTaskDependency).where(ProjectTaskDependency.task_id == task.id))
    session.add_all(
        [ProjectTaskDependency(task_id=task.id, depends_on_task_id=depends_id) for depends_id in unique_ids]
    )
    await session.flush()


async def create_tasks_batch(
    session: AsyncSession, user: CurrentUser, project_row: Project, items: Sequence[Any]
) -> list[ProjectTask]:
    if not items:
        raise ValidationError.single("tasks", "TASKS_REQUIRED", "Provide at least one task")
    if len(items) > 50:
        raise ValidationError.single("tasks", "TOO_MANY_TASKS", "A plan may contain at most 50 tasks")
    validate_task_plan_dependencies(len(items), [task.depends_on for task in items])
    for task in items:
        if task.status not in TASK_STATUSES:
            raise ValidationError.single("tasks", "INVALID_STATUS", "Unknown task status")
        if task.assignee_ids:
            await assignees(session, user, project_row, task.assignee_ids, [])
        if not task.title.strip() or len(task.title.strip()) > 255:
            raise ValidationError.single(
                "tasks", "INVALID_TITLE", "Each task needs a title of at most 255 characters"
            )
        if len(task.acceptance_criteria) > 20 or any(
            not item.strip() or len(item) > 1000 for item in task.acceptance_criteria
        ):
            raise ValidationError.single(
                "tasks",
                "INVALID_ACCEPTANCE_CRITERIA",
                "Acceptance criteria must be concise, non-empty and limited to 20 items",
            )
    created: list[ProjectTask] = []
    for item in items:
        task = ProjectTask(
            project_id=project_row.id,
            title=item.title.strip(),
            description=item.description.strip() if item.description else None,
            acceptance_criteria=list(item.acceptance_criteria),
            status=item.status,
            due_at=item.due_at,
        )
        session.add(task)
        await session.flush()
        await replace_assignees(session, task, set(item.assignee_ids))
        created.append(task)
    for index, item in enumerate(items):
        await replace_dependencies(
            session, project_row, created[index], [created[j].id for j in item.depends_on]
        )
    audit(session, user, project_row, "project.tasks_batch_created")
    return created


async def task_response(
    session: AsyncSession, user: CurrentUser, row: Project, task: ProjectTask
) -> dict[str, Any]:
    ids = list(
        await session.scalars(
            select(ProjectTaskAssignee.user_id)
            .where(ProjectTaskAssignee.task_id == task.id)
            .order_by(ProjectTaskAssignee.user_id)
        )
    )
    dependencies = list(
        await session.scalars(
            select(ProjectTaskDependency.depends_on_task_id)
            .where(ProjectTaskDependency.task_id == task.id)
            .order_by(ProjectTaskDependency.depends_on_task_id)
        )
    )
    return {
        "id": task.id,
        "project_id": row.id,
        "title": task.title,
        "description": task.description,
        "acceptance_criteria": task.acceptance_criteria or [],
        "status": task.status,
        "due_at": task.due_at,
        "assignee_ids": ids,
        "depends_on_task_ids": dependencies,
        "can_edit": manages(row, user),
        "can_change_status": manages(row, user) or user.id in ids,
    }


async def replace_assignees(session: AsyncSession, task: ProjectTask, ids: set[uuid.UUID]) -> None:
    await session.execute(delete(ProjectTaskAssignee).where(ProjectTaskAssignee.task_id == task.id))
    session.add_all([ProjectTaskAssignee(task_id=task.id, user_id=user_id) for user_id in sorted(ids)])
    await session.flush()


async def learning(session: AsyncSession, user: CurrentUser, row: Project) -> list[dict[str, Any]]:
    stmt = (
        select(Assignment, Lesson.title)
        .join(ProjectLearning, ProjectLearning.assignment_id == Assignment.id)
        .join(Lesson, Lesson.id == Assignment.lesson_id)
        .where(ProjectLearning.project_id == row.id)
    )
    if not manages(row, user):
        stmt = stmt.where(Assignment.employee_id == user.id)
    return [
        {
            "id": assignment.id,
            "employee_id": assignment.employee_id,
            "lesson_id": assignment.lesson_id,
            "lesson_title": title,
            "status": assignment.status,
            "due_at": assignment.due_at,
        }
        for assignment, title in await session.execute(stmt.order_by(Assignment.created_at, Assignment.id))
    ]


async def archive(session: AsyncSession, user: CurrentUser, row: Project) -> None:
    await lock_organization(session, user.organization_id)
    row.archived_at = utcnow()
    for space in await session.scalars(select(KBSpace).where(KBSpace.project_id == row.id)):
        space.archived_at = row.archived_at
    audit(session, user, row, "project.deleted")
    session.info.pop("kb_principal", None)
    await session.flush()
