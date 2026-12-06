"""CSV import of employees: job creation (API) and asynchronous processing (worker)."""

import csv
import io
import logging
import uuid
from datetime import timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import AppError, ValidationError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import ImportStatus, utcnow
from app.db.models import CsvImportError, CsvImportJob, User
from app.domains.departments.service import parse_department_path
from app.domains.users.service import invite_employee

logger = logging.getLogger("app.csv_import")

EXPECTED_HEADERS = {"email", "first_name", "last_name", "position", "department"}
STALE_PROCESSING_AFTER = timedelta(minutes=10)


async def create_import_job(
    session: AsyncSession, current: CurrentUser, filename: str | None, content: bytes | None
) -> CsvImportJob:
    settings = get_settings()
    if content is None:
        raise ValidationError.single("file", "FILE_REQUIRED", "CSV file is required")
    if len(content) > settings.csv_max_file_size_bytes:
        raise ValidationError.single("file", "FILE_TOO_LARGE", "CSV file is too large")
    if not content:
        raise ValidationError.single("file", "EMPTY_FILE", "CSV file is empty")
    job = CsvImportJob(
        id=uuid.uuid4(),
        organization_id=current.organization_id,
        created_by=current.id,
        filename=(filename or "import.csv")[:255],
        content=content,
        status=ImportStatus.pending,
    )
    session.add(job)
    await session.flush()
    record_action(
        session,
        organization_id=current.organization_id,
        actor_id=current.id,
        action="csv_import.started",
        target_type="csv_import_job",
        target_id=job.id,
        changes={"status": "pending"},
    )
    emit_event(
        session,
        "csv_import.started",
        aggregate_type="csv_import_job",
        aggregate_id=job.id,
        actor_id=current.id,
        organization_id=current.organization_id,
        payload={"job_id": job.id},
    )
    return job


class _FileInvalid(Exception):
    pass


def _parse(content: bytes) -> list[dict[str, str]]:
    settings = get_settings()
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _FileInvalid("File must be UTF-8 encoded") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""))
    headers = [h.strip().lower() for h in (reader.fieldnames or [])]
    if set(headers) != EXPECTED_HEADERS or len(headers) != len(EXPECTED_HEADERS):
        raise _FileInvalid("Headers must be exactly: email, first_name, last_name, position, department")
    reader.fieldnames = headers
    rows: list[dict[str, str]] = []
    for row in reader:
        if None in row:
            raise _FileInvalid(f"Row {reader.line_num} has too many columns")
        rows.append({k: (v or "").strip() for k, v in row.items()})
        if len(rows) > settings.csv_max_rows:
            raise _FileInvalid(f"File has more than {settings.csv_max_rows} rows")
    return rows


async def process_job(session: AsyncSession, job: CsvImportJob) -> None:
    """Process one job inside the caller's transaction; each row gets its own SAVEPOINT."""
    await session.execute(delete(CsvImportError).where(CsvImportError.job_id == job.id))
    job.status = ImportStatus.processing
    job.started_at = utcnow()
    job.created_rows = job.skipped_rows = job.error_rows = job.total_rows = 0
    errors: list[CsvImportError] = []

    def add_error(row_number: int, field: str | None, code: str, message: str) -> None:
        errors.append(
            CsvImportError(
                id=uuid.uuid4(),
                job_id=job.id,
                row_number=row_number,
                field=field,
                error_code=code,
                error_message=message,
            )
        )

    try:
        rows = _parse(job.content or b"")
    except _FileInvalid as exc:
        add_error(0, None, "FILE_INVALID", str(exc))
        job.status = ImportStatus.failed
        job.error_summary = str(exc)
    else:
        job.total_rows = len(rows)
        seen: set[str] = set()
        for index, row in enumerate(rows, start=2):  # header is line 1
            row_errors: list[tuple[str | None, str, str]] = []
            email = row["email"].lower()
            for field in ("email", "first_name", "last_name"):
                if not row[field]:
                    row_errors.append((field, "REQUIRED_FIELD_MISSING", f"{field} is required"))
            if email and ("@" not in email or len(email) > 320):
                row_errors.append(("email", "INVALID_EMAIL", "Invalid email"))
            if len(row["first_name"]) > 128 or len(row["last_name"]) > 128 or len(row["position"]) > 128:
                row_errors.append((None, "FIELD_TOO_LONG", "Field exceeds 128 characters"))
            if email and email in seen:
                row_errors.append(("email", "DUPLICATE_IN_FILE", "Duplicate email in file"))
            if row["department"]:
                try:
                    parse_department_path(row["department"])
                except AppError as exc:
                    row_errors.append(("department", exc.code, exc.detail))
            if email:
                seen.add(email)
            if row_errors:
                job.error_rows += 1
                for field, code, message in row_errors:
                    add_error(index, field, code, message)
                continue
            exists = await session.scalar(select(User.id).where(User.email == email))
            if exists:
                job.skipped_rows += 1
                add_error(index, "email", "DUPLICATE_EXISTING_USER", "User already exists")
                continue
            try:
                async with session.begin_nested():
                    await invite_employee(
                        session,
                        organization_id=job.organization_id,
                        actor_id=job.created_by,
                        email=email,
                        first_name=row["first_name"],
                        last_name=row["last_name"],
                        position=row["position"] or None,
                        department_path=row["department"] or None,
                        actor_type="system",
                    )
                job.created_rows += 1
            except IntegrityError as exc:
                if getattr(exc.orig.__cause__, "constraint_name", None) != "uq_users_email":
                    raise
                job.skipped_rows += 1
                add_error(index, "email", "DUPLICATE_EXISTING_USER", "User already exists")
            except AppError as exc:
                if exc.errors and exc.errors[0].get("code") == "DUPLICATE_EXISTING_USER":
                    job.skipped_rows += 1
                    add_error(index, "email", "DUPLICATE_EXISTING_USER", "User already exists")
                    continue
                job.error_rows += 1
                field = exc.errors[0].get("field") if exc.errors else None
                add_error(index, field or "department", exc.code, exc.detail)
        job.status = ImportStatus.completed_with_errors if job.error_rows else ImportStatus.completed
        job.error_summary = None
    session.add_all(errors)
    job.finished_at = utcnow()
    record_action(
        session,
        organization_id=job.organization_id,
        actor_id=job.created_by,
        action="csv_import.completed",
        target_type="csv_import_job",
        target_id=job.id,
        changes={"status": job.status},
        actor_type="system",
        metadata={
            "total_rows": job.total_rows,
            "created_rows": job.created_rows,
            "skipped_rows": job.skipped_rows,
            "error_rows": job.error_rows,
        },
    )
    emit_event(
        session,
        "csv_import.completed",
        aggregate_type="csv_import_job",
        aggregate_id=job.id,
        actor_id=job.created_by,
        organization_id=job.organization_id,
        payload={
            "job_id": job.id,
            "status": job.status,
            "total_rows": job.total_rows,
            "created_rows": job.created_rows,
            "skipped_rows": job.skipped_rows,
            "error_rows": job.error_rows,
        },
    )


async def process_next_job(sessionmaker: async_sessionmaker[AsyncSession]) -> bool:
    """Claim one pending (or stale processing) job with SKIP LOCKED. Returns True if a job was processed."""
    async with sessionmaker() as session, session.begin():
        stale_before = utcnow() - STALE_PROCESSING_AFTER
        job = await session.scalar(
            select(CsvImportJob)
            .where(
                or_(
                    CsvImportJob.status == ImportStatus.pending,
                    (CsvImportJob.status == ImportStatus.processing)
                    & (func.coalesce(CsvImportJob.started_at, CsvImportJob.created_at) < stale_before),
                )
            )
            .order_by(CsvImportJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return False
        await session.refresh(job, ["content"])
        logger.info("processing csv import job %s", job.id)
        await process_job(session, job)
        return True
