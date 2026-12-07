import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Annotated, Literal

import msgspec
from litestar import Controller, delete, get, patch, post, put
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.core.schemas import NonEmptyStr255, Schema
from app.db.models import (
    KBSpace,
    Project,
    ProjectMember,
    ProjectTask,
    ProjectTaskAssignee,
    ProjectTaskDependency,
    User,
)
from app.domains.assignments import service as assignment_service
from app.domains.projects import service


class ProjectCreate(Schema, kw_only=True):
    name: NonEmptyStr255
    description: str | None = None
    manager_id: uuid.UUID | None = None


class ProjectPatch(Schema, kw_only=True):
    name: NonEmptyStr255 | msgspec.UnsetType = msgspec.UNSET
    description: str | None | msgspec.UnsetType = msgspec.UNSET
    manager_id: uuid.UUID | None | msgspec.UnsetType = msgspec.UNSET


class MemberUpdate(Schema, kw_only=True):
    access_level: Literal["reader", "editor", "responsible"] = "reader"


class TaskCreate(Schema, kw_only=True):
    title: NonEmptyStr255
    description: str | None = None
    acceptance_criteria: list[Annotated[str, msgspec.Meta(min_length=1, max_length=1000)]] = []
    employee_ids: list[uuid.UUID] = []
    department_ids: list[uuid.UUID] = []
    due_at: datetime | None = None
    status: Literal["backlog", "ready", "in_progress", "in_review", "done"] = "backlog"


class TaskPatch(Schema, kw_only=True):
    title: NonEmptyStr255 | msgspec.UnsetType = msgspec.UNSET
    description: str | None | msgspec.UnsetType = msgspec.UNSET
    acceptance_criteria: (
        list[Annotated[str, msgspec.Meta(min_length=1, max_length=1000)]] | msgspec.UnsetType
    ) = msgspec.UNSET
    employee_ids: list[uuid.UUID] | msgspec.UnsetType = msgspec.UNSET
    department_ids: list[uuid.UUID] | msgspec.UnsetType = msgspec.UNSET
    due_at: datetime | None | msgspec.UnsetType = msgspec.UNSET
    status: Literal["backlog", "ready", "in_progress", "in_review", "done"] | msgspec.UnsetType = (
        msgspec.UNSET
    )
    depends_on_task_ids: list[uuid.UUID] | msgspec.UnsetType = msgspec.UNSET


class LearningCreate(Schema, kw_only=True):
    lesson_id: uuid.UUID | None = None
    course_id: uuid.UUID | None = None
    employee_ids: list[uuid.UUID] | None = None
    due_at: datetime | None = None
    is_required: bool = False


def _present(data: Schema) -> dict:
    return {
        name: getattr(data, name)
        for name in data.__struct_fields__
        if getattr(data, name) is not msgspec.UNSET
    }


class ProjectController(Controller):
    path = "/projects"
    tags = ["Projects"]

    @get("/")
    async def list_projects(self, db_session: AsyncSession, current_user: CurrentUser) -> list[dict]:
        stmt = select(Project).where(
            Project.organization_id == current_user.organization_id, Project.archived_at.is_(None)
        )
        if not current_user.is_admin:
            stmt = stmt.where(
                (Project.manager_id == current_user.id)
                | Project.id.in_(
                    select(ProjectMember.project_id).where(ProjectMember.user_id == current_user.id)
                )
            )
        rows = await db_session.scalars(stmt.order_by(Project.name, Project.id))
        return [await service.response(db_session, current_user, row) for row in rows]

    @post("/", status_code=201)
    async def create(self, db_session: AsyncSession, current_user: CurrentUser, data: ProjectCreate) -> dict:
        if not current_user.is_admin:
            raise ForbiddenError("Only an organization administrator may create projects")
        manager_id = data.manager_id
        if manager_id is not None:
            await service.active_user(db_session, current_user, manager_id)
        row = Project(
            organization_id=current_user.organization_id,
            name=data.name.strip(),
            description=data.description,
            manager_id=manager_id,
        )
        db_session.add(row)
        await db_session.flush()
        space = KBSpace(
            organization_id=current_user.organization_id,
            project_id=row.id,
            name=row.name,
            description=row.description,
            created_by=current_user.id,
        )
        db_session.add(space)
        await db_session.flush()
        service.audit(db_session, current_user, row, "project.created")
        db_session.info.pop("kb_principal", None)
        return await service.response(db_session, current_user, row)

    @get("/{project_id:uuid}")
    async def get_one(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID
    ) -> dict:
        return await service.response(
            db_session, current_user, await service.project(db_session, current_user, project_id)
        )

    @patch("/{project_id:uuid}")
    async def update(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID, data: ProjectPatch
    ) -> dict:
        row = await service.project(db_session, current_user, project_id, manage=True)
        fields = _present(data)
        if "manager_id" in fields and not current_user.is_admin:
            raise ForbiddenError("Only the organization administrator may change the project manager")
        if fields.get("manager_id") is not None:
            await service.active_user(db_session, current_user, fields["manager_id"])
        for name, value in fields.items():
            setattr(row, name, value.strip() if name == "name" else value)
        space = await db_session.scalar(select(KBSpace).where(KBSpace.project_id == row.id))
        if space is not None:
            space.name, space.description = row.name, row.description
        service.audit(db_session, current_user, row, "project.updated")
        await db_session.flush()
        return await service.response(db_session, current_user, row)

    @delete("/{project_id:uuid}", status_code=204)
    async def remove(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID
    ) -> None:
        if not current_user.is_admin:
            raise ForbiddenError("Only an organization administrator may delete projects")
        await service.archive(
            db_session, current_user, await service.project(db_session, current_user, project_id)
        )

    @get("/{project_id:uuid}/members")
    async def members(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID
    ) -> list[dict]:
        row = await service.project(db_session, current_user, project_id)
        results = await db_session.execute(
            select(ProjectMember, User)
            .join(
                User,
                User.id == ProjectMember.user_id,
            )
            .where(ProjectMember.project_id == row.id)
            .order_by(ProjectMember.created_at, ProjectMember.user_id)
        )
        return [
            {
                "user_id": member.user_id,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "email": user.email,
                "access_level": member.access_level,
            }
            for member, user in results
        ]

    @put("/{project_id:uuid}/members/{user_id:uuid}")
    async def put_member(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        project_id: uuid.UUID,
        user_id: uuid.UUID,
        data: MemberUpdate,
    ) -> dict:
        row = await service.project(db_session, current_user, project_id, manage=True)
        member = await service.set_member(db_session, current_user, row, user_id, data.access_level)
        return {"user_id": member.user_id, "access_level": member.access_level}

    @delete("/{project_id:uuid}/members/{user_id:uuid}", status_code=204)
    async def delete_member(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID, user_id: uuid.UUID
    ) -> None:
        row = await service.project(db_session, current_user, project_id, manage=True)
        await service.remove_member(db_session, current_user, row, user_id)

    @get("/{project_id:uuid}/tasks")
    async def tasks(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID
    ) -> list[dict]:
        row = await service.project(db_session, current_user, project_id)
        tasks = await db_session.scalars(
            select(ProjectTask)
            .where(ProjectTask.project_id == row.id)
            .order_by(ProjectTask.created_at, ProjectTask.id)
        )
        return [await service.task_response(db_session, current_user, row, task) for task in tasks]

    @post("/{project_id:uuid}/tasks", status_code=201)
    async def create_task(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID, data: TaskCreate
    ) -> dict:
        row = await service.project(db_session, current_user, project_id, manage=True)
        ids = await service.assignees(db_session, current_user, row, data.employee_ids, data.department_ids)
        task = ProjectTask(
            project_id=row.id,
            title=data.title.strip(),
            description=data.description,
            acceptance_criteria=data.acceptance_criteria,
            status=data.status,
            due_at=data.due_at,
        )
        db_session.add(task)
        await db_session.flush()
        await service.replace_assignees(db_session, task, ids)
        dependencies = _present(data).get("depends_on_task_ids")
        if dependencies:
            await service.replace_dependencies(db_session, row, task, dependencies)
        service.audit(db_session, current_user, row, "project.task_created")
        return await service.task_response(db_session, current_user, row, task)

    @patch("/{project_id:uuid}/tasks/{task_id:uuid}")
    async def update_task(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        project_id: uuid.UUID,
        task_id: uuid.UUID,
        data: TaskPatch,
    ) -> dict:
        row = await service.project(db_session, current_user, project_id)
        task = await db_session.scalar(
            select(ProjectTask).where(ProjectTask.id == task_id, ProjectTask.project_id == row.id)
        )
        if task is None:
            raise NotFoundError("Task not found")
        changes = _present(data)
        if service.manages(row, current_user):
            dependencies = changes.pop("depends_on_task_ids", msgspec.UNSET)
            if "acceptance_criteria" in changes:
                task.acceptance_criteria = changes.pop("acceptance_criteria")
            if "employee_ids" in changes or "department_ids" in changes:
                ids = await service.assignees(
                    db_session,
                    current_user,
                    row,
                    changes.pop("employee_ids", []),
                    changes.pop("department_ids", []),
                )
                await service.replace_assignees(db_session, task, ids)
            if dependencies is not msgspec.UNSET:
                await service.replace_dependencies(db_session, row, task, dependencies)
        else:
            if set(changes) != {"status"}:
                raise ForbiddenError("Project members may only change task status")
            allowed = await db_session.scalar(
                select(ProjectTaskAssignee.id).where(
                    ProjectTaskAssignee.task_id == task.id, ProjectTaskAssignee.user_id == current_user.id
                )
            )
            if allowed is None:
                raise ForbiddenError("Only assignees may change task status")
        for name, value in changes.items():
            if name == "title":
                value = value.strip()
            setattr(task, name, value)
        await db_session.flush()
        service.audit(db_session, current_user, row, "project.task_updated")
        return await service.task_response(db_session, current_user, row, task)

    @delete("/{project_id:uuid}/tasks/{task_id:uuid}", status_code=204)
    async def delete_task(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID, task_id: uuid.UUID
    ) -> None:
        row = await service.project(db_session, current_user, project_id, manage=True)
        task = await db_session.scalar(
            select(ProjectTask).where(ProjectTask.id == task_id, ProjectTask.project_id == row.id)
        )
        if task is None:
            raise NotFoundError("Task not found")
        dependents = await db_session.scalar(
            select(ProjectTaskDependency.id)
            .where(ProjectTaskDependency.depends_on_task_id == task.id)
            .limit(1)
        )
        if dependents is not None:
            raise ValidationError.single(
                "task_id", "TASK_HAS_DEPENDENTS", "Remove or update tasks that depend on this task first"
            )
        await db_session.delete(task)

    @get("/{project_id:uuid}/learning")
    async def project_learning(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID
    ) -> list[dict]:
        return await service.learning(
            db_session, current_user, await service.project(db_session, current_user, project_id)
        )

    @post("/{project_id:uuid}/learning", status_code=201)
    async def assign_learning(
        self, db_session: AsyncSession, current_user: CurrentUser, project_id: uuid.UUID, data: LearningCreate
    ) -> list[dict]:
        row = await service.project(db_session, current_user, project_id, manage=True)
        if (data.lesson_id is None) == (data.course_id is None):
            raise ValidationError.single(
                "lesson_id", "EXACTLY_ONE_REQUIRED", "Choose exactly one lesson or course"
            )
        employee_ids = list(data.employee_ids) if data.employee_ids is not None else None
        department_ids = None
        if employee_ids is None:
            employee_ids = list(
                await db_session.scalars(
                    select(ProjectMember.user_id).where(ProjectMember.project_id == row.id)
                )
            )
        request = SimpleNamespace(
            lesson_id=data.lesson_id,
            course_id=data.course_id,
            employee_ids=employee_ids,
            department_ids=department_ids,
            due_at=data.due_at,
            is_required=data.is_required,
        )
        await assignment_service.create_assignments(db_session, current_user, request, project_id=row.id)
        return await service.learning(db_session, current_user, row)


class EmployeeProjectsController(Controller):
    path = "/employees/{employee_id:uuid}/projects"
    tags = ["Projects"]

    @get("/")
    async def employee_projects(
        self, db_session: AsyncSession, current_user: CurrentUser, employee_id: uuid.UUID
    ) -> list[dict]:
        target = await db_session.scalar(
            select(User).where(User.id == employee_id, User.organization_id == current_user.organization_id)
        )
        if target is None:
            raise NotFoundError("Employee not found")
        rows = await db_session.scalars(
            select(Project)
            .join(ProjectMember)
            .where(
                ProjectMember.user_id == employee_id,
                Project.organization_id == current_user.organization_id,
                Project.archived_at.is_(None),
            )
        )
        rows = list(rows)
        if employee_id != current_user.id and not current_user.is_admin:
            visible = set()
            for row in rows:
                if service.manages(row, current_user):
                    visible.add(row.id)
                    continue
                same_project = await db_session.scalar(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == row.id,
                        ProjectMember.user_id == current_user.id,
                    )
                )
                if same_project is None:
                    continue
                memberships = await db_session.scalars(
                    select(ProjectMember.user_id).where(ProjectMember.project_id == row.id)
                )
                if employee_id in set(memberships):
                    visible.add(row.id)
            if not visible:
                raise NotFoundError("Employee not found")
            rows = [row for row in rows if row.id in visible]
        return [await service.response(db_session, current_user, row) for row in rows]
