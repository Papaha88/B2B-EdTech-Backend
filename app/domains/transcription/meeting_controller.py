"""Publish a transcript on an internal calendar meeting."""

import json
import uuid

from litestar import Controller, Request, Response, delete, get, post
from litestar.datastructures import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.errors import AppError, ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.base import CalendarEventStatus, CalendarEventType
from app.db.models import CalendarEvent, CalendarEventAttendee, MeetingTranscript
from app.db.session import get_sessionmaker
from app.domains.assistant import service as assistant
from app.domains.assistant.controller import get_assistant_llm
from app.domains.transcription import meeting_notes
from app.domains.transcription.config import MIB
from app.domains.transcription.meeting_jobs import recording_path, remove_recording
from app.domains.transcription.service import TranscriptionService

NO_STORE = {"Cache-Control": "no-store"}


class MeetingTranscriptOut(Schema):
    status: str
    available: bool
    can_upload: bool
    can_delete: bool
    max_file_size_mb: int | None
    text: str | None = None
    error_code: str | None = None


class MeetingNotesIn(Schema):
    project_id: uuid.UUID


class MeetingNotesProject(Schema):
    id: uuid.UUID
    name: str


class MeetingNotesProjects(Schema):
    projects: list[MeetingNotesProject]
    recommended_project_id: str | None


class MeetingNotesOut(Schema):
    document_id: str


async def meeting_for(
    session: AsyncSession, user: CurrentUser, event_id: uuid.UUID, *, write: bool = False
) -> CalendarEvent:
    invited = (
        select(CalendarEventAttendee.id)
        .where(
            CalendarEventAttendee.event_id == CalendarEvent.id,
            CalendarEventAttendee.organization_id == user.organization_id,
            CalendarEventAttendee.user_id == user.id,
        )
        .exists()
    )
    statement = select(CalendarEvent).where(
        CalendarEvent.id == event_id,
        CalendarEvent.organization_id == user.organization_id,
        CalendarEvent.type == CalendarEventType.internal_meeting,
        (CalendarEvent.owner_id == user.id) | invited,
    )
    event = await session.scalar(statement.with_for_update() if write else statement)
    if event is None:
        raise NotFoundError("Meeting not found")
    if write and event.owner_id != user.id:
        raise ForbiddenError("Only the organizer can manage the recording")
    return event


async def transcript_for(session: AsyncSession, event_id: uuid.UUID) -> MeetingTranscript | None:
    return await session.scalar(select(MeetingTranscript).where(MeetingTranscript.event_id == event_id))


def build_meeting_transcript_controller(
    service: TranscriptionService | None,
) -> type[Controller]:
    root = service.settings.meeting_spool_dir if service else None

    def enabled() -> bool:
        return bool(
            service
            and root
            and root.is_dir()
            and (service.queue is not None or service.settings.python.is_file())
        )

    def view(event: CalendarEvent, user: CurrentUser, job: MeetingTranscript | None) -> MeetingTranscriptOut:
        organizer = event.owner_id == user.id
        available = enabled()
        return MeetingTranscriptOut(
            status=job.status if job else "none",
            available=available,
            can_upload=available and organizer and event.status == CalendarEventStatus.confirmed,
            can_delete=organizer and job is not None,
            max_file_size_mb=service.settings.max_file_size_mb if service else None,
            text=job.transcript if job else None,
            error_code=job.error_code if job and organizer else None,
        )

    class MeetingTranscriptController(Controller):
        path = "/calendar/events/{event_id:uuid}/transcript"
        tags = ["Calendar"]

        @get("/projects")
        async def notes_projects(
            self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID
        ) -> MeetingNotesProjects:
            await meeting_for(db_session, current_user, event_id)
            await meeting_notes.ready(db_session, event_id)
            rows = await meeting_notes.candidates(db_session, current_user)
            return MeetingNotesProjects(
                projects=[MeetingNotesProject(id=p.id, name=p.name) for p, _ in rows],
                recommended_project_id=None,
            )

        @post("/recommend-project", status_code=200)
        async def recommend_project(
            self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID, request: Request
        ) -> MeetingNotesProjects:
            await meeting_for(db_session, current_user, event_id, write=True)
            job = await meeting_notes.ready(db_session, event_id)
            rows = await meeting_notes.candidates(db_session, current_user)
            result = await assistant.send_message(
                db_session,
                get_sessionmaker(),
                current_user,
                get_assistant_llm(request.app),
                get_settings(),
                assistant.ChatRequest(
                    message=json.dumps({"event_id": str(event_id)}),
                    action_type="meeting_project",
                    thread_id=None,
                    lesson_id=None,
                    selected_text=None,
                    block_type=None,
                    page_type="calendar",
                    client_message_id=f"meeting-project:{job.id.hex}",
                ),
            )
            return MeetingNotesProjects(
                projects=[MeetingNotesProject(id=p.id, name=p.name) for p, _ in rows],
                recommended_project_id=(result.reply.suggestion or {}).get("project_id"),
            )

        @post("/notes", status_code=201)
        async def create_notes(
            self,
            db_session: AsyncSession,
            current_user: CurrentUser,
            event_id: uuid.UUID,
            data: MeetingNotesIn,
            request: Request,
        ) -> MeetingNotesOut:
            await meeting_for(db_session, current_user, event_id, write=True)
            job = await meeting_notes.ready(db_session, event_id)
            rows = await meeting_notes.candidates(db_session, current_user)
            if data.project_id not in {p.id for p, _ in rows}:
                raise ForbiddenError("Нет права добавлять документы в базу знаний этого проекта.")
            result = await assistant.send_message(
                db_session,
                get_sessionmaker(),
                current_user,
                get_assistant_llm(request.app),
                get_settings(),
                assistant.ChatRequest(
                    message=json.dumps({"event_id": str(event_id), "project_id": str(data.project_id)}),
                    action_type="meeting_notes",
                    thread_id=None,
                    lesson_id=None,
                    selected_text=None,
                    block_type=None,
                    page_type="calendar",
                    client_message_id=f"meeting-notes:{uuid.uuid5(job.id, str(data.project_id)).hex}",
                ),
            )
            suggestion = result.reply.suggestion or {}
            if "document_id" not in suggestion:
                raise AppError("Не удалось создать конспект.", code="AI_PROVIDER_ERROR", status_code=502)
            return MeetingNotesOut(document_id=suggestion["document_id"])

        @get()
        async def get_transcript(
            self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID
        ) -> Response[MeetingTranscriptOut]:
            event = await meeting_for(db_session, current_user, event_id)
            job = await transcript_for(db_session, event_id)
            return Response(view(event, current_user, job), headers=NO_STORE)

        @post(
            status_code=202, request_max_body_size=service.settings.max_file_bytes + MIB if service else MIB
        )
        async def upload_recording(
            self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID, request: Request
        ) -> Response[MeetingTranscriptOut]:
            event = await meeting_for(db_session, current_user, event_id, write=True)
            if not enabled() or service is None or root is None:
                raise AppError("Meeting transcription is unavailable", code="ML_UNAVAILABLE", status_code=503)
            if event.status != CalendarEventStatus.confirmed:
                raise ConflictError("The meeting is cancelled", code="EVENT_CANCELLED")
            old_job = await transcript_for(db_session, event_id)
            if old_job is not None and old_job.status != "failed":
                raise ConflictError("This meeting already has a transcript job", code="TRANSCRIPT_EXISTS")

            form = await request.form()
            parts = list(form.multi_items())
            upload = form.get("file")
            job = MeetingTranscript(id=uuid.uuid4(), event_id=event_id, status="queued")
            path = recording_path(root, job.id)
            try:
                if not isinstance(upload, UploadFile) or len(parts) != 1:
                    raise ValidationError.single("file", "FILE_REQUIRED", "Provide one recording")
                await service.save_upload(upload, path)
                if old_job is not None:
                    await db_session.delete(old_job)
                    await db_session.flush()
                db_session.add(job)
                await db_session.commit()
            except BaseException:
                remove_recording(path)
                raise
            finally:
                for _, value in parts:
                    if isinstance(value, UploadFile):
                        await value.close()
            if old_job is not None:
                remove_recording(recording_path(root, old_job.id))
            return Response(view(event, current_user, job), status_code=202, headers=NO_STORE)

        @delete(status_code=204)
        async def delete_transcript(
            self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID
        ) -> None:
            await meeting_for(db_session, current_user, event_id, write=True)
            job = await transcript_for(db_session, event_id)
            if job is not None:
                await db_session.delete(job)
                await db_session.commit()
                if root is not None:
                    remove_recording(recording_path(root, job.id))

    return MeetingTranscriptController
