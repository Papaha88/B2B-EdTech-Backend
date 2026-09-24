"""Assignment and player (attempt) endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, get, post
from litestar.di import Provide
from litestar.params import Body, Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    AnswerRequest,
    AnswerResponse,
    AssignmentResponse,
    AttemptResponse,
    CreateAssignmentRequest,
    NextBlockResponse,
    PaginatedAssignments,
)
from app.assignments.service import (
    create_assignments,
    get_assignment,
    list_assignments,
)
from app.attempts.service import (
    complete_attempt,
    get_next_block,
    start_or_continue_attempt,
    submit_answer,
)
from app.auth.guards import load_user, require_admin
from app.infrastructure.db.engine import get_db_session
from app.users.models import User


class AssignmentsController(Controller):
    path = "/assignments"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
    }
    tags = ["assignments"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        employee_id: Annotated[uuid.UUID | None, Parameter()] = None,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> PaginatedAssignments:
        # Employees always see only their own assignments
        target_employee = employee_id if user.role_code == "admin" else user.id
        assignments, total = await list_assignments(
            session,
            organization_id=user.organization_id,
            employee_id=target_employee,
            limit=limit,
            offset=offset,
        )
        return PaginatedAssignments(
            items=[AssignmentResponse.model_validate(a, from_attributes=True) for a in assignments],
            total=total,
            limit=limit,
            offset=offset,
        )

    @post()
    async def create(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[CreateAssignmentRequest, Body()],
        _admin: None = None,
    ) -> list[AssignmentResponse]:
        created = await create_assignments(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=data.lesson_id,
            course_id=data.course_id,
            employee_ids=data.employee_ids,
            department_ids=data.department_ids,
            due_at=data.due_at,
            is_required=data.is_required,
        )
        return [AssignmentResponse.model_validate(a, from_attributes=True) for a in created]

    @get("/{assignment_id:uuid}")
    async def get_one(
        self,
        session: AsyncSession,
        assignment_id: uuid.UUID,
        user: User,
    ) -> AssignmentResponse:
        assignment = await get_assignment(
            session,
            organization_id=user.organization_id,
            assignment_id=assignment_id,
            employee_id=None if user.role_code == "admin" else user.id,
        )
        return AssignmentResponse.model_validate(assignment, from_attributes=True)

    @post("/{assignment_id:uuid}/attempts")
    async def start_attempt(
        self,
        session: AsyncSession,
        assignment_id: uuid.UUID,
        user: User,
    ) -> AttemptResponse:
        attempt = await start_or_continue_attempt(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            assignment_id=assignment_id,
            actor_is_admin=user.role_code == "admin",
        )
        return AttemptResponse.model_validate(attempt, from_attributes=True)


class AttemptsController(Controller):
    path = "/attempts"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["attempts"]

    @get("/{attempt_id:uuid}/next-block")
    async def next_block(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        user: User,
    ) -> NextBlockResponse | dict:
        block = await get_next_block(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            attempt_id=attempt_id,
            actor_is_admin=user.role_code == "admin",
        )
        if block is None:
            return {"ready_to_complete": True}
        return NextBlockResponse(**block)

    @post("/{attempt_id:uuid}/answers")
    async def answer(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        user: User,
        data: Annotated[AnswerRequest, Body()],
    ) -> AnswerResponse:
        result = await submit_answer(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            attempt_id=attempt_id,
            block_id=data.block_id,
            answer_payload=data.answer_payload,
            idempotency_key=data.idempotency_key,
            actor_is_admin=user.role_code == "admin",
        )
        return AnswerResponse(**result)

    @post("/{attempt_id:uuid}/complete")
    async def complete(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        user: User,
    ) -> AttemptResponse:
        attempt = await complete_attempt(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            attempt_id=attempt_id,
            actor_is_admin=user.role_code == "admin",
        )
        return AttemptResponse.model_validate(attempt, from_attributes=True)
