"""Register the single transcription endpoint with its own upload limit."""

from litestar import Controller, Request, Response, post
from litestar.datastructures import UploadFile

from app.core.errors import AppError, ValidationError
from app.core.permissions import CurrentUser
from app.domains.transcription.config import MIB
from app.domains.transcription.formatter import format_txt
from app.domains.transcription.service import TranscriptionService


def build_transcription_controller(service: TranscriptionService | None) -> type[Controller]:
    class TranscriptionController(Controller):
        path = "/transcription"
        tags = ["Transcription"]

        @post(
            status_code=200,
            media_type="text/plain",
            request_max_body_size=service.settings.max_file_bytes + MIB if service else MIB,
        )
        async def transcribe(self, request: Request, current_user: CurrentUser) -> Response[str]:
            if service is None:
                raise AppError("Invalid transcription settings", code="ML_CONFIG", status_code=503)
            async with service.slot() as worker:
                form = await request.form()
                parts = list(form.multi_items())
                upload = form.get("file")
                try:
                    if not isinstance(upload, UploadFile) or len(parts) != 1:
                        raise ValidationError.single(
                            "file", "FILE_REQUIRED", "Provide one recording in the file field"
                        )
                    transcript = await service.transcribe(upload, worker)
                finally:
                    for _, value in parts:
                        if isinstance(value, UploadFile):
                            await value.close()
            return Response(
                format_txt(transcript),
                media_type="text/plain",
                headers={
                    "Content-Disposition": 'attachment; filename="transcription.txt"',
                    "Cache-Control": "no-store",
                },
            )

    return TranscriptionController
