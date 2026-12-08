"""Conversations, messages with attachments and run lifecycle (API side)."""

import json
import uuid
from dataclasses import dataclass

import msgspec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import AppError, ConflictError, NotFoundError, ValidationError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import (
    AI_ACTIVE_RUN_STATUSES,
    AIAttachmentKind,
    AIMessageRole,
    AIPermissionMode,
    AIPiiScopeType,
    AIRunStatus,
    utcnow,
)
from app.db.models import AIAction, AIAttachment, AIConversation, AIMessage, AIRun, ProjectMember
from app.db.session import get_sessionmaker
from app.domains.ai import attachments as files
from app.domains.ai import memory
from app.domains.ai.catalog import ModelSpec
from app.domains.ai.modes import EXECUTION_MODES, EXIT_PLAN_TOOL_NAME
from app.domains.ai.pii import store as pii_store
from app.domains.ai.runtime import add_message, close_dangling_tool_calls
from app.domains.ai.schemas import PageContext, ProjectTaskProposal
from app.domains.assistant import quota
from app.domains.assistant.providers import agent_provider
from app.domains.projects import service as project_service

DEFAULT_TITLE = "Новый диалог"


class AINotConfiguredError(AppError):
    status_code = 503
    code = "AI_NOT_CONFIGURED"
    title = "AI agent is not configured"


@dataclass(slots=True)
class Upload:
    filename: str
    content: bytes


async def get_conversation(
    session: AsyncSession, user: CurrentUser, conversation_id: uuid.UUID
) -> AIConversation:
    conversation = await session.scalar(
        select(AIConversation).where(
            AIConversation.id == conversation_id,
            AIConversation.organization_id == user.organization_id,
            AIConversation.user_id == user.id,
        )
    )
    if conversation is None:
        raise NotFoundError("Conversation not found")
    return conversation


async def get_run(
    session: AsyncSession, user: CurrentUser, run_id: uuid.UUID, *, lock: bool = False
) -> AIRun:
    stmt = select(AIRun).where(
        AIRun.id == run_id, AIRun.organization_id == user.organization_id, AIRun.user_id == user.id
    )
    if lock:
        stmt = stmt.with_for_update()
    run = await session.scalar(stmt)
    if run is None:
        raise NotFoundError("Run not found")
    return run


async def active_run(session: AsyncSession, conversation_id: uuid.UUID) -> AIRun | None:
    return await session.scalar(
        select(AIRun).where(
            AIRun.conversation_id == conversation_id, AIRun.status.in_(AI_ACTIVE_RUN_STATUSES)
        )
    )


async def last_permission_mode(session: AsyncSession, user: CurrentUser) -> AIPermissionMode:
    """The mode of the user's most recently updated conversation: new chats start in the last chosen mode."""
    mode = await session.scalar(
        select(AIConversation.permission_mode)
        .where(AIConversation.organization_id == user.organization_id, AIConversation.user_id == user.id)
        .order_by(AIConversation.updated_at.desc(), AIConversation.id)
        .limit(1)
    )
    return mode or AIPermissionMode.default


def set_permission_mode(
    session: AsyncSession, user: CurrentUser, conversation: AIConversation, mode: AIPermissionMode
) -> None:
    if conversation.permission_mode == mode:
        return
    previous = conversation.permission_mode
    conversation.permission_mode = mode
    conversation.updated_at = utcnow()
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="ai.permission_mode_changed",
        target_type="ai_conversation",
        target_id=conversation.id,
        changes={"permission_mode": {"old": previous.value, "new": mode.value}},
    )


async def create_conversation(
    session: AsyncSession,
    user: CurrentUser,
    title: str | None,
    model: str | None,
    permission_mode: AIPermissionMode | None = None,
) -> AIConversation:
    provider = await agent_provider(session, user.organization_id)
    spec = provider.catalog.get(model)
    conversation = AIConversation(
        id=uuid.uuid4(),
        organization_id=user.organization_id,
        user_id=user.id,
        title=(title or "").strip()[:255] or DEFAULT_TITLE,
        model=spec.id,
        permission_mode=permission_mode or await last_permission_mode(session, user),
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def _prepare_uploads(
    session: AsyncSession,
    user: CurrentUser,
    conversation: AIConversation,
    uploads: list[Upload],
    model: ModelSpec,
) -> list[AIAttachment]:
    settings = get_settings()
    if len(uploads) > settings.ai_max_files_per_message:
        raise ValidationError(
            "Too many files",
            errors=[
                field_error("files", "TOO_MANY_FILES", f"At most {settings.ai_max_files_per_message} files")
            ],
        )
    if sum(len(u.content) for u in uploads) > settings.ai_message_max_bytes:
        raise ValidationError.single("files", "FILE_TOO_LARGE", "Attachments are too large in total")
    detected = []
    for upload in uploads:
        if not upload.content:
            raise ValidationError.single("files", "EMPTY_FILE", f"{upload.filename}: file is empty")
        if len(upload.content) > settings.ai_attachment_max_bytes:
            raise ValidationError.single("files", "FILE_TOO_LARGE", f"{upload.filename}: file is too large")
        kind = files.detect(upload.filename, upload.content)
        if kind.kind == "image" and not model.supports_images:
            raise ValidationError.single(
                "files", "MODEL_DOES_NOT_SUPPORT_IMAGES", f"Model {model.display_name} does not accept images"
            )
        if kind.kind == "document" and not model.supports_documents:
            raise ValidationError.single(
                "files",
                "MODEL_DOES_NOT_SUPPORT_DOCUMENTS",
                f"Model {model.display_name} does not accept documents",
            )
        detected.append((upload, kind))

    created: list[AIAttachment] = []
    for upload, kind in detected:
        text, note = (None, None)
        if kind.kind == "document":
            text, note = await files.extract_text(kind.file_format, upload.content)
        key, checksum = await files.store(user.organization_id, upload.content, kind.file_format)
        attachment = AIAttachment(
            id=uuid.uuid4(),
            organization_id=user.organization_id,
            conversation_id=conversation.id,
            uploaded_by=user.id,
            filename=(upload.filename or f"file.{kind.file_format}")[:255],
            mime_type=kind.mime_type,
            file_format=kind.file_format,
            kind=AIAttachmentKind(kind.kind),
            size_bytes=len(upload.content),
            checksum=checksum,
            storage_key=key,
            extracted_text=text,
            extraction_note=note[:500] if note else None,
        )
        session.add(attachment)
        created.append(attachment)
    await session.flush()
    return created


async def post_message(
    session: AsyncSession,
    user: CurrentUser,
    conversation_id: uuid.UUID,
    *,
    content: str,
    uploads: list[Upload],
    model_id: str | None,
    permission_mode: AIPermissionMode | None = None,
    page_context: PageContext | None = None,
) -> tuple[AIMessage, AIRun, list[AIAttachment]]:
    settings = get_settings()
    provider = await agent_provider(session, user.organization_id)
    if provider.row is None and not settings.ai_api_key:
        raise AINotConfiguredError("Настройте провайдера, чтобы включить ИИ-агента")
    conversation = await get_conversation(session, user, conversation_id)
    if await active_run(session, conversation.id) is not None:
        raise ConflictError(
            "The agent is still working on the previous request",
            errors=[field_error(None, "RUN_IN_PROGRESS")],
        )
    content = (content or "").strip()
    if not content and not uploads:
        raise ValidationError.single(
            "content", "REQUIRED_FIELD_MISSING", "Message text or files are required"
        )
    if len(content) > 20_000:
        raise ValidationError.single("content", "TOO_LONG", "Message is too long")
    if page_context is not None and page_context.kind == "project_tasks":
        if page_context.project_id is None:
            raise ValidationError.single(
                "page_context", "PROJECT_REQUIRED", "A project context requires project_id"
            )
        project = await project_service.project(session, user, page_context.project_id)
        if not project_service.manages(project, user):
            raise ValidationError.single(
                "page_context",
                "PROJECT_MANAGER_REQUIRED",
                "Only a project manager or organization administrator may create task plans",
            )
        if page_context.lesson_id is not None:
            raise ValidationError.single(
                "page_context", "INVALID_PAGE_CONTEXT", "Project task context cannot include a lesson"
            )
    catalog = provider.catalog
    model = (
        catalog.get(model_id)
        if model_id
        else next((spec for spec in catalog.models if spec.id == conversation.model), catalog.get(None))
    )
    conversation.model = model.id
    if permission_mode is not None:
        set_permission_mode(session, user, conversation, permission_mode)
    attachments = await _prepare_uploads(session, user, conversation, uploads, model)
    if provider.row is None and not user.is_admin:
        await quota.reserve(get_sessionmaker(), user, provider.plan.limit)
    run = AIRun(
        id=uuid.uuid4(),
        conversation_id=conversation.id,
        organization_id=user.organization_id,
        user_id=user.id,
        model=conversation.model,
        custom_provider_updated_at=provider.revision,
        status=AIRunStatus.queued,
        page_context=msgspec.to_builtins(page_context) if page_context is not None else None,
        kb_space_id=await memory.context_space_id(session, user, page_context),
    )
    session.add(run)
    await session.flush()
    message = await add_message(
        session,
        conversation.id,
        run_id=run.id,
        role=AIMessageRole.user,
        content=content,
        attachment_ids=[str(a.id) for a in attachments],
    )
    if conversation.title == DEFAULT_TITLE and content:
        conversation.title = content.splitlines()[0][:80]
    conversation.updated_at = utcnow()
    await session.flush()
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="ai.request_submitted",
        target_type="ai_conversation",
        target_id=conversation.id,
        metadata={"run_id": run.id, "model": run.model, "attachments": len(attachments)},
    )
    emit_event(
        session,
        "ai.request_submitted",
        aggregate_type="ai_run",
        aggregate_id=run.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        payload={"run_id": run.id, "conversation_id": conversation.id, "model": run.model},
    )
    return message, run, attachments


async def decide(
    session: AsyncSession,
    user: CurrentUser,
    run_id: uuid.UUID,
    approve: bool,
    comment: str | None,
    permission_mode: AIPermissionMode | None = None,
) -> tuple[AIRun, AIMessage | None]:
    """Resolve a pending action or plan. Approving a plan switches the conversation to the chosen mode."""
    run = await get_run(session, user, run_id, lock=True)
    if (
        run.status != AIRunStatus.awaiting_confirmation
        or not run.pending_action
        or run.pending_action.get("kind") == "question"
    ):
        raise ConflictError("The run is not waiting for a confirmation")
    comment = (comment or "").strip() or None
    if run.pending_action.get("kind") == "plan":
        return run, await _decide_plan(session, user, run, approve, comment, permission_mode)
    if run.pending_action.get("kind") == "task_plan":
        return run, await _decide_task_plan(session, user, run, approve, comment)
    run.pending_action = {
        **run.pending_action,
        "decision": "approved" if approve else "rejected",
        "comment": comment,
    }
    run.status = AIRunStatus.queued
    run.queued_at = utcnow()
    return run, None


async def _decide_task_plan(
    session: AsyncSession, user: CurrentUser, run: AIRun, approve: bool, comment: str | None
) -> AIMessage:
    pending = run.pending_action or {}
    call_id = pending.get("tool_call_id")
    if not isinstance(call_id, str) or not call_id:
        raise ConflictError("The task plan is malformed")
    created_tasks: list[dict[str, object]] = []
    if approve:
        try:
            proposal = msgspec.json.decode(
                json.dumps(
                    {
                        "project_id": pending.get("project_id"),
                        "tasks": pending.get("tasks"),
                        "warnings": pending.get("warnings", []),
                    }
                ),
                type=ProjectTaskProposal,
            )
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            raise ConflictError(f"The task plan is malformed: {exc}") from None
        project = await project_service.project(session, user, proposal.project_id, manage=True)
        if project.name != pending.get("project_name"):
            raise ConflictError("The project changed after the proposal; request a fresh plan")
        member_ids = set(
            await session.scalars(select(ProjectMember.user_id).where(ProjectMember.project_id == project.id))
        )
        if any(not set(task.assignee_ids) <= member_ids for task in proposal.tasks):
            raise ConflictError("Suggested assignees changed; request a fresh plan")
        tasks = await project_service.create_tasks_batch(session, user, project, proposal.tasks)
        deletion_order: list[int] = []
        visited: set[int] = set()

        def visit(index: int) -> None:
            if index in visited:
                return
            visited.add(index)
            for dependency in proposal.tasks[index].depends_on:
                visit(dependency)
            deletion_order.append(index)

        for index in range(len(tasks)):
            visit(index)
        deletion_order.reverse()
        for task in tasks:
            created_tasks.append({"id": str(task.id), "title": task.title})
        session.add(
            AIAction(
                id=uuid.uuid4(),
                organization_id=user.organization_id,
                user_id=user.id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                tool_call_id=call_id,
                method="POST",
                path=f"/api/v1/projects/{project.id}/tasks/batch",
                description=f"Создание плана задач проекта «{project.name}»"[:500],
                intent="Создать утверждённый план задач целиком",
                request_query={},
                request_body={"tasks": [msgspec.to_builtins(item) for item in proposal.tasks]},
                response_status=201,
                response_body={"tasks": created_tasks},
                before=None,
                reversibility="reversible",
                compensation=[
                    {
                        "method": "DELETE",
                        "path": f"/projects/{project.id}/tasks/{tasks[index].id}",
                        "query": {},
                        "body": None,
                    }
                    for index in deletion_order
                ],
                note=None,
                entity_type=None,
                entity_id=None,
                parent_type="project",
                parent_id=str(project.id),
            )
        )
    result = {
        "status": "approved" if approve else "rejected",
        "comment": comment,
        "created_tasks": created_tasks,
        "detail": "The approved task plan was created atomically. Report the result; do not create duplicates."
        if approve
        else "The user rejected the task plan. Ask focused follow-up questions if needed, then propose a revised plan. Do not create tasks yet.",
    }
    message = await add_message(
        session,
        run.conversation_id,
        run_id=run.id,
        role=AIMessageRole.tool,
        tool_call_id=call_id,
        tool_name="propose_project_tasks",
        content=json.dumps(result, ensure_ascii=False),
    )
    run.pending_action = None
    run.status = AIRunStatus.queued
    run.queued_at = utcnow()
    run.tool_calls_count += 1
    return message


async def _decide_plan(
    session: AsyncSession,
    user: CurrentUser,
    run: AIRun,
    approve: bool,
    comment: str | None,
    permission_mode: AIPermissionMode | None,
) -> AIMessage:
    assert run.pending_action is not None
    if approve and permission_mode not in EXECUTION_MODES:
        raise ValidationError.single(
            "permission_mode",
            "PERMISSION_MODE_REQUIRED",
            "Choose how to execute the plan: default, accept_edits or auto",
        )
    if approve and permission_mode is not None:
        conversation = await session.get(AIConversation, run.conversation_id)
        assert conversation is not None
        set_permission_mode(session, user, conversation, permission_mode)
        result = {
            "status": "approved",
            "permission_mode": permission_mode.value,
            "comment": comment,
            "detail": "The user approved the plan. Plan mode is off: execute the approved plan now.",
        }
    else:
        result = {
            "status": "rejected",
            "comment": comment,
            "detail": "The user did not approve the plan. Stay in plan mode and revise it.",
        }
    message = await add_message(
        session,
        run.conversation_id,
        run_id=run.id,
        role=AIMessageRole.tool,
        tool_call_id=run.pending_action["tool_call_id"],
        tool_name=EXIT_PLAN_TOOL_NAME,
        content=json.dumps(result, ensure_ascii=False),
    )
    run.pending_action = None
    run.status = AIRunStatus.queued
    run.queued_at = utcnow()
    run.tool_calls_count += 1
    return message


async def answer_question(
    session: AsyncSession,
    user: CurrentUser,
    run_id: uuid.UUID,
    tool_call_id: str,
    option: str | None,
    text: str,
) -> tuple[AIRun, AIMessage]:
    run = await get_run(session, user, run_id, lock=True)
    pending = run.pending_action or {}
    if (
        run.status != AIRunStatus.awaiting_confirmation
        or pending.get("kind") != "question"
        or pending.get("tool_call_id") != tool_call_id
    ):
        raise ConflictError("The run is not waiting for this question")
    text = text.strip()
    if option is not None and option not in pending.get("options", []):
        raise ValidationError.single("option", "INVALID_OPTION", "Choose one of the proposed options")
    if not option and not text:
        raise ValidationError.single("text", "ANSWER_REQUIRED", "Select an option or enter your answer")
    message = await add_message(
        session,
        run.conversation_id,
        run_id=run.id,
        role=AIMessageRole.tool,
        tool_call_id=tool_call_id,
        tool_name="ask_user",
        content=json.dumps(
            {"question": pending["question"], "option": option, "text": text}, ensure_ascii=False
        ),
    )
    run.pending_action = None
    run.status = AIRunStatus.queued
    run.queued_at = utcnow()
    run.tool_calls_count += 1
    return run, message


async def cancel(
    session: AsyncSession, user: CurrentUser, run_id: uuid.UUID
) -> tuple[AIRun, list[AIMessage]]:
    run = await get_run(session, user, run_id, lock=True)
    if run.status not in AI_ACTIVE_RUN_STATUSES:
        return run, []
    previous = run.status
    run.status = AIRunStatus.cancelled
    run.pending_action = None
    run.finished_at = utcnow()
    closed: list[AIMessage] = []
    if previous != AIRunStatus.running:  # a running executor closes its own tool calls when it notices
        closed = await close_dangling_tool_calls(session, run.conversation_id, "cancelled by the user")
    return run, closed


async def delete_conversation(
    session: AsyncSession, user: CurrentUser, conversation_id: uuid.UUID
) -> list[str]:
    conversation = await get_conversation(session, user, conversation_id)
    if await active_run(session, conversation.id) is not None:
        raise ConflictError("Cancel the active run first", errors=[field_error(None, "RUN_IN_PROGRESS")])
    keys = list(
        await session.scalars(
            select(AIAttachment.storage_key).where(AIAttachment.conversation_id == conversation.id)
        )
    )
    await pii_store.delete_scope(session, AIPiiScopeType.agent_conversation, conversation.id)
    await session.delete(conversation)
    await session.flush()
    return keys
