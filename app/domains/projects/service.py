import uuid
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
    User,
)
from app.domains.assignments.service import revoke_assignment
from app.domains.departments.memberships import lock_organization
from app.domains.departments.service import default_responsible


def manages(project: Project, user: CurrentUser) -> bool:
    return user.is_admin or project.manager_id == user.id


async def project(session: AsyncSession, user: CurrentUser, project_id: uuid.UUID, *, manage: bool = False) -> Project:
    row = await session.scalar(select(Project).where(
        Project.id == project_id, Project.organization_id == user.organization_id,
        Project.archived_at.is_(None),
    ))
    if row is None:
        raise NotFoundError("Project not found")
    if not manages(row, user):
        membership = await session.scalar(select(ProjectMember.id).where(
            ProjectMember.project_id == row.id, ProjectMember.user_id == user.id,
        ))
        if membership is None:
            raise NotFoundError("Project not found")
        if manage:
            raise ForbiddenError("Only the project manager or organization administrator may manage the project")
    return row


def audit(session: AsyncSession, user: CurrentUser, row: Project, action: str) -> None:
    record_action(session, organization_id=user.organization_id, actor_id=user.id,
                  action=action, target_type="project", target_id=row.id)


async def active_user(session: AsyncSession, user: CurrentUser, user_id: uuid.UUID) -> User:
    member = await session.scalar(select(User).where(
        User.id == user_id, User.organization_id == user.organization_id, User.status == UserStatus.active,
    ))
    if member is None:
        raise ValidationError.single("user_id", "ACTIVE_EMPLOYEE_REQUIRED", "Choose an active employee of this organization")
    return member


async def response(session: AsyncSession, user: CurrentUser, row: Project) -> dict[str, Any]:
    space_id = await session.scalar(select(KBSpace.id).where(KBSpace.project_id == row.id))
    count = await session.scalar(select(func.count()).select_from(ProjectMember).where(ProjectMember.project_id == row.id))
    responsible = row.manager_id
    if responsible is not None:
        responsible = await session.scalar(select(User.id).where(User.id == responsible, User.status == UserStatus.active))
    return {
        "id": row.id, "name": row.name, "description": row.description,
        "manager_id": row.manager_id,
        "responsible_user_id": responsible or await default_responsible(session, user.organization_id),
        "knowledge_space_id": space_id, "can_manage": manages(row, user),
        "can_delete": user.is_admin, "member_count": count or 0,
    }


async def set_member(session: AsyncSession, user: CurrentUser, row: Project, user_id: uuid.UUID, level: str) -> ProjectMember:
    organization = await lock_organization(session, user.organization_id)
    await active_user(session, user, user_id)
    member = await session.scalar(select(ProjectMember).where(ProjectMember.project_id == row.id, ProjectMember.user_id == user_id))
    if member is None:
        used = await session.scalar(select(func.count()).select_from(ProjectMember).join(Project).where(
            ProjectMember.user_id == user_id, Project.organization_id == user.organization_id,
            Project.archived_at.is_(None),
        ))
        cap = organization.max_projects_per_employee
        if cap is not None and (used or 0) >= cap:
            raise ConflictError(f"Employee project membership limit of {cap} is reached", code="MEMBERSHIP_LIMIT_REACHED")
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
    member = await session.scalar(select(ProjectMember).where(ProjectMember.project_id == row.id, ProjectMember.user_id == user_id))
    if member is None:
        raise NotFoundError("Project member not found")
    await session.delete(member)
    await session.execute(delete(ProjectTaskAssignee).where(
        ProjectTaskAssignee.user_id == user_id,
        ProjectTaskAssignee.task_id.in_(select(ProjectTask.id).where(ProjectTask.project_id == row.id)),
    ))
    # Keep work issued through another project or a department assignment intact.
    links = list(await session.scalars(select(ProjectLearning).join(Assignment).where(
        ProjectLearning.project_id == row.id,
        Assignment.employee_id == user_id,
        Assignment.status.in_((AssignmentStatus.assigned, AssignmentStatus.in_progress)),
    )))
    for link in links:
        assignment = await session.get(Assignment, link.assignment_id)
        other_project = await session.scalar(select(ProjectLearning.id).where(
            ProjectLearning.assignment_id == link.assignment_id,
            ProjectLearning.project_id != row.id,
        ))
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


async def assignees(session: AsyncSession, user: CurrentUser, row: Project, employee_ids: list[uuid.UUID], department_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    members = set(await session.scalars(select(ProjectMember.user_id).join(User).where(
        ProjectMember.project_id == row.id, User.status == UserStatus.active,
        User.organization_id == user.organization_id,
    )))
    chosen = set(employee_ids)
    if not chosen <= members:
        raise ValidationError.single("employee_ids", "PROJECT_MEMBER_REQUIRED", "All assignees must be active project participants")
    for department_id in set(department_ids):
        department = await session.scalar(select(Department).where(
            Department.id == department_id, Department.organization_id == user.organization_id,
        ))
        if department is None:
            raise NotFoundError("Department not found")
        subtree = select(Department.id).where(Department.organization_id == user.organization_id, Department.path.startswith(department.path))
        people = set(await session.scalars(select(User.id).where(
            User.id.in_(members),
            or_(User.department_id.in_(subtree), User.id.in_(select(DepartmentMembership.user_id).where(
                DepartmentMembership.organization_id == user.organization_id,
                DepartmentMembership.department_id.in_(subtree),
            ))),
        )))
        chosen |= people
    return chosen


async def task_response(session: AsyncSession, user: CurrentUser, row: Project, task: ProjectTask) -> dict[str, Any]:
    ids = list(await session.scalars(select(ProjectTaskAssignee.user_id).where(ProjectTaskAssignee.task_id == task.id).order_by(ProjectTaskAssignee.user_id)))
    return {
        "id": task.id, "project_id": row.id, "title": task.title, "description": task.description,
        "status": task.status, "due_at": task.due_at, "assignee_ids": ids,
        "can_edit": manages(row, user), "can_change_status": manages(row, user) or user.id in ids,
    }


async def replace_assignees(session: AsyncSession, task: ProjectTask, ids: set[uuid.UUID]) -> None:
    await session.execute(delete(ProjectTaskAssignee).where(ProjectTaskAssignee.task_id == task.id))
    session.add_all([ProjectTaskAssignee(task_id=task.id, user_id=user_id) for user_id in sorted(ids)])
    await session.flush()


async def learning(session: AsyncSession, user: CurrentUser, row: Project) -> list[dict[str, Any]]:
    stmt = select(Assignment, Lesson.title).join(ProjectLearning, ProjectLearning.assignment_id == Assignment.id).join(Lesson, Lesson.id == Assignment.lesson_id).where(ProjectLearning.project_id == row.id)
    if not manages(row, user):
        stmt = stmt.where(Assignment.employee_id == user.id)
    return [{"id": assignment.id, "employee_id": assignment.employee_id, "lesson_id": assignment.lesson_id,
             "lesson_title": title, "status": assignment.status, "due_at": assignment.due_at}
            for assignment, title in await session.execute(stmt.order_by(Assignment.created_at, Assignment.id))]


async def archive(session: AsyncSession, user: CurrentUser, row: Project) -> None:
    await lock_organization(session, user.organization_id)
    row.archived_at = utcnow()
    for space in await session.scalars(select(KBSpace).where(KBSpace.project_id == row.id)):
        space.archived_at = row.archived_at
    audit(session, user, row, "project.deleted")
    session.info.pop("kb_principal", None)
    await session.flush()
