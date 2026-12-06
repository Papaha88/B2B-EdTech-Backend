import uuid
from datetime import datetime
from typing import Annotated, Any

import msgspec
from litestar import Controller, get, post
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import admin_guard
from app.core.errors import ForbiddenError, NotFoundError
from app.core.permissions import CurrentUser, get_department, require_permission
from app.core.schemas import Limit, Offset, Page, Schema
from app.db.base import AssignmentStatus, AttemptStatus
from app.db.models import Assignment, Attempt, Department, DepartmentMembership, Lesson, ProjectLearning, User
from app.domains.assignments import service


class AssignmentResponse(Schema, kw_only=True):
    id: uuid.UUID
    employee_id: uuid.UUID
    lesson_id: uuid.UUID
    lesson_version_id: uuid.UUID
    due_at: datetime | None
    is_required: bool
    status: AssignmentStatus


class AssignmentCreate(Schema, kw_only=True):
    lesson_id: uuid.UUID | None = None
    course_id: uuid.UUID | None = None
    employee_ids: Annotated[list[uuid.UUID], msgspec.Meta(min_length=1, max_length=500)] | None = None
    department_ids: Annotated[list[uuid.UUID], msgspec.Meta(min_length=1, max_length=100)] | None = None
    due_at: Annotated[datetime, msgspec.Meta(tz=True)] | None = None
    is_required: bool = False


class AttemptResponse(Schema, kw_only=True):
    id: uuid.UUID
    assignment_id: uuid.UUID
    status: AttemptStatus
    progress_percent: int
    score_percent: int | None


class AnswerCreate(Schema, kw_only=True):
    block_id: uuid.UUID
    answer_payload: dict[str, Any] = {}
    idempotency_key: Annotated[str, msgspec.Meta(min_length=1, max_length=128)]


class AnswerResponse(Schema, kw_only=True):
    answer_id: uuid.UUID
    is_correct: bool | None
    duplicate: bool
    retried: bool


class NextBlock(Schema, omit_defaults=True, kw_only=True):
    ready_to_complete: bool = False
    block_id: uuid.UUID | None = None
    type: str | None = None
    position: int | None = None
    payload: dict[str, Any] | None = None
    total_blocks: int | None = None


class ReviewAnswer(Schema, kw_only=True):
    answer_payload: dict[str, Any]
    is_correct: bool | None
    answered_at: datetime


class ReviewBlock(Schema, kw_only=True):
    block_id: uuid.UUID
    type: str
    position: int
    payload: dict[str, Any]
    answer: ReviewAnswer | None


class AttemptReview(Schema, kw_only=True):
    attempt_id: uuid.UUID
    assignment_id: uuid.UUID
    status: AttemptStatus
    score_percent: int | None
    progress_percent: int
    started_at: datetime
    completed_at: datetime | None
    lesson_version_id: uuid.UUID
    blocks: list[ReviewBlock]


def to_assignment(a: Assignment) -> AssignmentResponse:
    return AssignmentResponse(
        id=a.id,
        employee_id=a.employee_id,
        lesson_id=a.lesson_id,
        lesson_version_id=a.lesson_version_id,
        due_at=a.due_at,
        is_required=a.is_required,
        status=a.status,
    )


def to_attempt(a: Attempt) -> AttemptResponse:
    return AttemptResponse(
        id=a.id,
        assignment_id=a.assignment_id,
        status=a.status,
        progress_percent=a.progress_percent,
        score_percent=a.score_percent,
    )


class AssignmentController(Controller):
    path = "/assignments"
    tags = ["Assignments"]

    @get("/")
    async def list_assignments(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        employee_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None,
        workspace_id: uuid.UUID | None = None,
        project_id: uuid.UUID | None = None,
        limit: Limit = 20,
        offset: Offset = 0,
    ) -> Page[AssignmentResponse]:
        stmt = select(Assignment).where(Assignment.organization_id == current_user.organization_id)
        roles = current_user.effective_roles
        if project_id is not None:
            from app.domains.projects import service as project_service

            project_row = await project_service.project(db_session, current_user, project_id)
            stmt = stmt.join(Lesson, Lesson.id == Assignment.lesson_id).where(
                Assignment.id.in_(
                    select(ProjectLearning.assignment_id).where(ProjectLearning.project_id == project_row.id)
                ),
                Lesson.organization_id == current_user.organization_id,
            )
            if not current_user.is_admin and not project_service.manages(project_row, current_user):
                stmt = stmt.where(Assignment.employee_id == current_user.id)
            elif employee_id is not None:
                stmt = stmt.where(Assignment.employee_id == employee_id)
        elif current_user.is_admin:
            if employee_id:
                stmt = stmt.where(Assignment.employee_id == employee_id)
            if department_id:
                dept = await get_department(db_session, current_user.organization_id, department_id)
                stmt = (
                    stmt.join(User, User.id == Assignment.employee_id)
                    .where(
                        User.organization_id == current_user.organization_id,
                        User.id.in_(
                            select(DepartmentMembership.user_id)
                            .join(Department, Department.id == DepartmentMembership.department_id)
                            .where(
                                DepartmentMembership.organization_id == current_user.organization_id,
                                Department.path.startswith(dept.path),
                            )
                        ),
                    )
                )
            if workspace_id:
                stmt = stmt.join(Lesson, Lesson.id == Assignment.lesson_id).where(
                    Lesson.workspace_id == workspace_id
                )
            if project_id is not None:
                from app.domains.projects import service as project_service

                project_row = await project_service.project(db_session, current_user, project_id)
                stmt = stmt.where(
                    Assignment.id.in_(
                        select(ProjectLearning.assignment_id).where(ProjectLearning.project_id == project_row.id)
                    )
                )
        elif department_id is not None:
            await require_permission(
                db_session, current_user, "assignments:read:department", department_id=department_id
            )
            dept = await get_department(db_session, current_user.organization_id, department_id)
            stmt = (
                stmt.join(User, User.id == Assignment.employee_id)
                .where(
                    User.organization_id == current_user.organization_id,
                    User.id.in_(
                        select(DepartmentMembership.user_id)
                        .join(Department, Department.id == DepartmentMembership.department_id)
                        .where(
                            DepartmentMembership.organization_id == current_user.organization_id,
                            Department.path.startswith(dept.path),
                        )
                    ),
                )
            )
        elif workspace_id is not None:
            await require_permission(db_session, current_user, "assignments:read", workspace_id=workspace_id)
            stmt = stmt.join(Lesson, Lesson.id == Assignment.lesson_id).where(
                Lesson.workspace_id == workspace_id
            )
        elif {"department_manager", "observer"} & roles:
            raise ForbiddenError("A department_id or workspace_id scope is required")
        else:
            stmt = stmt.where(Assignment.employee_id == current_user.id)
        total = await db_session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await db_session.scalars(
            stmt.order_by(Assignment.created_at, Assignment.id).limit(limit).offset(offset)
        )
        return Page(items=[to_assignment(a) for a in rows], total=total or 0, limit=limit, offset=offset)

    @post("/")
    async def create(
        self, db_session: AsyncSession, current_user: CurrentUser, data: AssignmentCreate
    ) -> list[AssignmentResponse]:
        created = await service.create_assignments(db_session, current_user, data)
        return [to_assignment(a) for a in created]

    @get("/{assignment_id:uuid}")
    async def get_one(
        self, db_session: AsyncSession, current_user: CurrentUser, assignment_id: uuid.UUID
    ) -> AssignmentResponse:
        assignment = await service.get_assignment(db_session, current_user, assignment_id)
        if not current_user.is_admin and assignment.employee_id != current_user.id:
            if current_user.role_code == "employee" and not current_user.grants:
                raise NotFoundError("Assignment not found")
            raise ForbiddenError("Use the scoped assignments list")
        return to_assignment(assignment)

    @post("/{assignment_id:uuid}/revoke", guards=[admin_guard], status_code=200)
    async def revoke(
        self, db_session: AsyncSession, current_user: CurrentUser, assignment_id: uuid.UUID
    ) -> AssignmentResponse:
        return to_assignment(await service.revoke_assignment(db_session, current_user, assignment_id))

    @post("/{assignment_id:uuid}/attempts", status_code=200)
    async def start_attempt(
        self, db_session: AsyncSession, current_user: CurrentUser, assignment_id: uuid.UUID
    ) -> AttemptResponse:
        return to_attempt(await service.start_attempt(db_session, current_user, assignment_id))


class AttemptController(Controller):
    path = "/attempts"
    tags = ["Player"]

    @get("/{attempt_id:uuid}/next-block")
    async def next_block(
        self, db_session: AsyncSession, current_user: CurrentUser, attempt_id: uuid.UUID
    ) -> NextBlock:
        return NextBlock(**await service.next_block(db_session, current_user, attempt_id))

    @post("/{attempt_id:uuid}/answers", status_code=200)
    async def answer(
        self, db_session: AsyncSession, current_user: CurrentUser, attempt_id: uuid.UUID, data: AnswerCreate
    ) -> AnswerResponse:
        result = await service.submit_answer(
            db_session, current_user, attempt_id, data.block_id, data.answer_payload, data.idempotency_key
        )
        return AnswerResponse(**result)

    @post("/{attempt_id:uuid}/complete", status_code=200)
    async def complete(
        self, db_session: AsyncSession, current_user: CurrentUser, attempt_id: uuid.UUID
    ) -> AttemptResponse:
        return to_attempt(await service.complete_attempt(db_session, current_user, attempt_id))

    @get("/{attempt_id:uuid}/review")
    async def review(
        self, db_session: AsyncSession, current_user: CurrentUser, attempt_id: uuid.UUID
    ) -> AttemptReview:
        return msgspec.convert(
            await service.attempt_review(db_session, current_user, attempt_id),
            AttemptReview,
            from_attributes=True,
        )
