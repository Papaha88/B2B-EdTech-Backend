"""Transcribe an uploaded recording and publish notes in the selected project's knowledge base."""

import uuid
from pathlib import Path

from litestar import Controller, Litestar, Request, Response, get, post
from litestar.datastructures import UploadFile
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.auth import load_current_user
from app.core.errors import AppError, ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.base import utcnow
from app.db.models import KBSpace, Project, ProjectRecording
from app.db.session import get_sessionmaker
from app.domains.assistant import service as assistant
from app.domains.assistant.controller import get_assistant_llm
from app.domains.assistant.scenarios import AIProviderError, ChatContext, Reply
from app.domains.knowledge_base import access, documents
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.content import markdown
from app.domains.transcription.config import MIB
from app.domains.transcription.meeting_jobs import ACTIVE, recording_path, remove_recording
from app.domains.transcription.meeting_notes import summarize_recording
from app.domains.transcription.service import TranscriptionService

PROJECT_SPOOL = "project-recordings"
ACTION = "project_recording_notes"
NO_STORE = {"Cache-Control": "no-store"}


class ProjectRecordingOut(Schema):
    status: str
    available: bool
    max_file_size_mb: int | None
    filename: str | None = None
    document_id: uuid.UUID | None = None
    error_code: str | None = None


async def project_space(session: AsyncSession, user: CurrentUser, space_id: uuid.UUID) -> KBSpace:
    space, _ = await access.get_space(session, user, space_id, Level.edit)
    if space.project_id is None or not await session.scalar(
        select(Project.id).where(
            Project.id == space.project_id,
            Project.organization_id == user.organization_id,
            Project.archived_at.is_(None),
        )
    ):
        raise NotFoundError("Active project knowledge base not found")
    return space


def build_project_recording_controller(transcription: TranscriptionService | None) -> type[Controller]:
    parent = transcription.settings.meeting_spool_dir if transcription else None
    root = parent / PROJECT_SPOOL if parent is not None else None
    size = transcription.settings.max_file_size_mb if transcription else None

    def available() -> bool:
        return bool(
            transcription
            and root
            and root.is_dir()
            and (transcription.queue is not None or transcription.settings.python.is_file())
        )

    def view(job: ProjectRecording | None) -> ProjectRecordingOut:
        return ProjectRecordingOut(
            status=job.status if job else "none",
            available=available(),
            max_file_size_mb=size,
            filename=job.filename if job else None,
            document_id=job.document_id if job else None,
            error_code=job.error_code if job else None,
        )

    class ProjectRecordingController(Controller):
        path = "/kb/spaces/{space_id:uuid}/transcription"
        tags = ["Knowledge base"]

        @get()
        async def status(
            self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
        ) -> Response[ProjectRecordingOut]:
            await project_space(db_session, current_user, space_id)
            job = await db_session.scalar(
                select(ProjectRecording).where(
                    ProjectRecording.space_id == space_id, ProjectRecording.user_id == current_user.id
                )
            )
            return Response(view(job), headers=NO_STORE)

        @post(status_code=202, request_max_body_size=(size + 1) * MIB if size else MIB)
        async def upload(
            self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID, request: Request
        ) -> Response[ProjectRecordingOut]:
            await project_space(db_session, current_user, space_id)
            if not available() or transcription is None or root is None:
                raise AppError("Transcription is unavailable", code="ML_UNAVAILABLE", status_code=503)
            form = await request.form()
            parts = list(form.multi_items())
            upload = form.get("file")
            job_id = uuid.uuid4()
            path = recording_path(root, job_id)
            try:
                if not isinstance(upload, UploadFile) or len(parts) != 1:
                    raise ValidationError.single("file", "FILE_REQUIRED", "Provide one recording")
                basename = (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1].replace("\0", "")
                filename = " ".join(basename.split())[:255] or "Запись"
                await transcription.save_upload(upload, path)
                pending = {
                    "id": job_id,
                    "status": "queued",
                    "filename": filename,
                    "created_at": utcnow(),
                }
                statement = (
                    insert(ProjectRecording)
                    .values(space_id=space_id, user_id=current_user.id, **pending)
                    .on_conflict_do_update(
                        index_elements=[ProjectRecording.space_id, ProjectRecording.user_id],
                        set_={
                            **pending,
                            "document_id": None,
                            "error_code": None,
                            "lease_token": None,
                            "lease_until": None,
                        },
                        where=ProjectRecording.status.not_in(ACTIVE),
                    )
                    .returning(ProjectRecording)
                )
                job = await db_session.scalar(statement)
                if job is None:
                    raise ConflictError("A recording is already being processed", code="TRANSCRIPT_EXISTS")
                await db_session.commit()
            except BaseException:
                remove_recording(path)
                raise
            finally:
                for _, value in parts:
                    if isinstance(value, UploadFile):
                        await value.close()
            return Response(view(job), status_code=202, headers=NO_STORE)

    return ProjectRecordingController


async def complete_project(app: Litestar, job_id: uuid.UUID, token: uuid.UUID, transcript: str) -> bool:
    maker = get_sessionmaker()
    async with maker.begin() as session:
        job = await session.scalar(
            select(ProjectRecording).where(
                ProjectRecording.id == job_id,
                ProjectRecording.lease_token == token,
                ProjectRecording.status == "processing",
            )
        )
        if job is None:
            return False
        organization_id = await session.scalar(
            select(KBSpace.organization_id).where(KBSpace.id == job.space_id)
        )
        user = await load_current_user(session, organization_id, job.user_id) if organization_id else None
        if user is None:
            raise ForbiddenError("The uploader no longer has access")
        # Keep the transcript out of chat history and out of public assistant requests.
        session.info[ACTION] = (job, token, transcript)
        await assistant.send_message(
            session,
            maker,
            user,
            get_assistant_llm(app),
            get_settings(),
            assistant.ChatRequest(
                message="",
                action_type=ACTION,
                thread_id=None,
                lesson_id=None,
                selected_text=None,
                block_type=None,
                page_type="kb",
                client_message_id=f"{ACTION}:{job.id.hex}",
            ),
        )
        if job.status != "ready":
            raise AIProviderError("The assistant did not publish the notes")
    return True


async def project_notes(ctx: ChatContext) -> Reply:
    inputs = ctx.session.info.get(ACTION)
    if inputs is None:
        raise ForbiddenError("This scenario requires a queued recording")
    job, token, transcript = inputs
    space = await project_space(ctx.session, ctx.user, job.space_id)
    text = await summarize_recording(
        ctx, f"База знаний: {space.name}\nФайл: {job.filename}\n<transcript>\n{transcript}\n</transcript>"
    )
    # Lock only for publication. Losing the lease must not create a second page.
    locked = await ctx.session.scalar(
        select(ProjectRecording)
        .where(
            ProjectRecording.id == job.id,
            ProjectRecording.lease_token == token,
            ProjectRecording.status == "processing",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise ConflictError("Recording lease expired")
    user = await load_current_user(ctx.session, ctx.user.organization_id, ctx.user.id)
    if user is None:
        raise ForbiddenError("The uploader no longer has access")
    access.forget(ctx.session)
    space = await project_space(ctx.session, user, locked.space_id)
    document = await documents.create(
        ctx.session,
        user,
        space,
        parent_id=None,
        title=f"Конспект: {Path(locked.filename).stem}",
        doc=markdown.parse(text),
        event_payload={"project_recording_id": str(locked.id)},
    )
    locked.document_id = document.id
    locked.status = "ready"
    locked.lease_until = None
    locked.lease_token = None
    return Reply(
        text="Конспект сохранён в базе знаний проекта.",
        origin="generated",
        suggestion={"document_id": str(document.id), "space_id": str(space.id)},
    )


assistant.register_scenario(ACTION, project_notes, label="Конспект записи проекта", guarded=False)
