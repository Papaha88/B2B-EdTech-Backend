"""Employee management: invite, activate, list, update, CSV import."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError, ValidationError
from app.auth.security import generate_onboarding_token, hash_password, hash_token
from app.events.outbox import emit_event
from app.infrastructure.config import get_settings
from app.notifications.service import encrypt_onboarding_token, enqueue_email
from app.users.models import CsvImportError, CsvImportJob, OnboardingToken, User

CSV_HEADERS = ["email", "first_name", "last_name", "position", "department"]
REQUIRED_CSV_FIELDS = ["email", "first_name", "last_name"]


async def invite_employee(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    email: str,
    first_name: str,
    last_name: str,
    position: str | None = None,
    department: str | None = None,
) -> tuple[User, str]:
    """Create a pending employee and a one-time onboarding token."""
    email = email.strip().lower()
    existing = await session.execute(
        select(User).where(
            User.organization_id == organization_id, User.email == email
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("Employee with this email already exists")

    department_id = None
    if department:
        from app.users.models import Department

        department_result = await session.execute(
            select(Department).where(
                Department.organization_id == organization_id,
                Department.name == department.strip(),
            )
        )
        department_row = department_result.scalar_one_or_none()
        if department_row is None:
            department_row = Department(
                organization_id=organization_id, name=department.strip()
            )
            session.add(department_row)
            await session.flush()
        department_id = department_row.id

    user = User(
        organization_id=organization_id,
        email=email,
        first_name=first_name,
        last_name=last_name,
        position=position,
        department_id=department_id,
        status="pending",
        role_code="employee",
    )
    session.add(user)
    await session.flush()

    raw_token, token_hash = generate_onboarding_token()
    settings = get_settings()
    token = OnboardingToken(
        user_id=user.id,
        token_hash=token_hash,
        expires_at=datetime.now(timezone.utc)
        + timedelta(hours=settings.onboarding_token_ttl_hours),
    )
    session.add(token)

    await enqueue_email(
        session,
        recipient_email=email,
        template="onboarding_invite",
        payload={
            "ttl_hours": settings.onboarding_token_ttl_hours,
            "encrypted_token": encrypt_onboarding_token(raw_token),
        },
        organization_id=organization_id,
    )
    await emit_event(
        session,
        event_type="user.invited",
        aggregate_type="user",
        aggregate_id=user.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"email": email},
    )
    return user, raw_token


async def activate_employee(
    session: AsyncSession, *, raw_token: str, password: str
) -> User:
    """Activate account with a one-time onboarding token; token is consumed."""
    token_hash = hash_token(raw_token)
    result = await session.execute(
        select(OnboardingToken).where(OnboardingToken.token_hash == token_hash)
    )
    token = result.scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if (
        token is None
        or token.used_at is not None
        or token.expires_at < now
    ):
        raise NotFoundError("Activation token is invalid or expired")

    user = await session.get(User, token.user_id)
    if user is None:
        raise NotFoundError("User not found")
    if user.status == "blocked":
        raise NotFoundError("Activation token is invalid or expired")

    token.used_at = now
    user.status = "active"
    user.password_hash = hash_password(password)

    await emit_event(
        session,
        event_type="user.activated",
        aggregate_type="user",
        aggregate_id=user.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        payload={},
    )
    return user


async def list_employees(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[User], int]:
    total_result = await session.execute(
        select(func.count()).select_from(User).where(User.organization_id == organization_id)
    )
    total = total_result.scalar_one()
    result = await session.execute(
        select(User)
        .where(User.organization_id == organization_id)
        .order_by(User.created_at, User.id)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars()), total


async def get_employee(
    session: AsyncSession, *, organization_id: uuid.UUID, employee_id: uuid.UUID
) -> User:
    user = await session.get(User, employee_id)
    if user is None or user.organization_id != organization_id:
        raise NotFoundError("Employee not found")
    return user


async def update_employee(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    employee_id: uuid.UUID,
    fields: dict[str, Any],
) -> User:
    user = await get_employee(session, organization_id=organization_id, employee_id=employee_id)
    allowed = {"first_name", "last_name", "position", "status"}
    for key, value in fields.items():
        if key in allowed and value is not None:
            setattr(user, key, value)
    await emit_event(
        session,
        event_type="user.updated",
        aggregate_type="user",
        aggregate_id=user.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"fields": sorted(k for k in fields if k in allowed)},
    )
    return user


def parse_csv_content(
    content: bytes,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Validate headers and rows.

    Returns (valid_rows, row_errors, row_numbers) where row_numbers maps each
    valid row's email to its 1-based line number in the file.
    """
    errors: list[dict[str, Any]] = []
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValidationError("File must be UTF-8 encoded CSV")

    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or sorted(reader.fieldnames) != sorted(CSV_HEADERS):
        raise ValidationError(
            "Invalid CSV headers",
            errors=[{"field": "headers", "code": "INVALID_HEADERS"}],
        )

    valid: list[dict[str, Any]] = []
    valid_row_numbers: dict[str, int] = {}
    seen_emails: set[str] = set()
    max_rows = get_settings().csv_max_rows
    for row_number, row in enumerate(reader, start=2):  # header is row 1
        if row_number - 1 > max_rows:
            raise ValidationError(
                "CSV contains too many rows",
                errors=[{"field": "file", "code": "TOO_MANY_ROWS"}],
            )
        row_errors: list[dict[str, str]] = []
        for field in REQUIRED_CSV_FIELDS:
            value = (row.get(field) or "").strip()
            if not value:
                row_errors.append({"field": field, "code": "REQUIRED_FIELD_MISSING"})
        email = (row.get("email") or "").strip().lower()
        if email and "@" not in email:
            row_errors.append({"field": "email", "code": "INVALID_EMAIL"})
        if email in seen_emails:
            row_errors.append({"field": "email", "code": "DUPLICATE_IN_FILE"})
        if row_errors:
            for err in row_errors:
                errors.append(
                    {
                        "row_number": row_number,
                        "field": err["field"],
                        "error_code": err["code"],
                        "error_message": f"{err['code']} in row {row_number}",
                    }
                )
            continue
        seen_emails.add(email)
        valid.append(
            {
                "email": email,
                "first_name": row["first_name"].strip(),
                "last_name": row["last_name"].strip(),
                "position": (row.get("position") or "").strip() or None,
                "department": (row.get("department") or "").strip() or None,
            }
        )
        valid_row_numbers[email] = row_number
    return valid, errors, valid_row_numbers


async def create_csv_import_job(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    filename: str,
    content: bytes,
) -> CsvImportJob:
    """Create a pending import job; processing happens in the background worker."""
    settings = get_settings()
    if len(content) > settings.csv_max_file_size_bytes:
        raise ValidationError(
            "File is too large",
            errors=[{"field": "file", "code": "FILE_TOO_LARGE"}],
        )
    job = CsvImportJob(
        organization_id=organization_id,
        created_by=actor_id,
        filename=filename,
        status="pending",
        content=content,
    )
    session.add(job)
    await session.flush()
    await emit_event(
        session,
        event_type="csv_import.started",
        aggregate_type="csv_import_job",
        aggregate_id=job.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"filename": filename},
    )
    return job


async def process_csv_import_job(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    allow_stale_processing: bool = False,
) -> CsvImportJob:
    """Process one pending import job (idempotently: existing users are
    recorded as skipped rows, never duplicated; a job already processed is
    returned unchanged).

    ``allow_stale_processing`` lets the worker pick up a job stuck in
    ``processing`` (e.g. after a crash); re-running is safe because row
    creation is idempotent by email and prior error rows are cleared.
    """
    job = await session.get(CsvImportJob, job_id)
    if job is None:
        raise NotFoundError("Import job not found")
    reprocess = allow_stale_processing and job.status == "processing"
    if job.status not in ("pending", "failed") and not reprocess:
        return job  # already processed - do not re-run

    if reprocess:
        # Clear artifacts of the interrupted run so counters and errors
        # reflect only the completed pass.
        from sqlalchemy import delete

        await session.execute(delete(CsvImportError).where(CsvImportError.job_id == job.id))
        job.created_rows = 0
        job.skipped_rows = 0
        job.error_rows = 0
        job.error_summary = ""

    organization_id = job.organization_id
    actor_id = job.created_by or job.organization_id  # fallback: org as actor
    try:
        valid, errors, row_numbers = parse_csv_content(job.content)
        job.total_rows = len(valid) + len({e["row_number"] for e in errors})
        job.status = "processing"
        await session.flush()
        created, skipped, error_rows = 0, 0, 0
        for row in valid:
            existing = await session.execute(
                select(User).where(
                    User.organization_id == organization_id, User.email == row["email"]
                )
            )
            if existing.scalar_one_or_none() is not None:
                session.add(
                    CsvImportError(
                        job_id=job.id,
                        row_number=row_numbers[row["email"]],
                        field="email",
                        error_code="DUPLICATE_EXISTING_USER",
                        error_message="DUPLICATE_EXISTING_USER in imported row",
                    )
                )
                error_rows += 1
                skipped += 1
                continue
            await invite_employee(
                session,
                organization_id=organization_id,
                actor_id=actor_id,
                email=row["email"],
                first_name=row["first_name"],
                last_name=row["last_name"],
                position=row.get("position"),
                department=row.get("department"),
            )
            created += 1
        for err in errors:
            session.add(CsvImportError(job_id=job.id, **err))
        # error_rows counts distinct bad rows (a row with several field
        # errors is still one bad row)
        error_rows += len({e["row_number"] for e in errors})
        job.created_rows = created
        job.skipped_rows = skipped
        job.error_rows = error_rows
        job.status = "completed_with_errors" if error_rows else "completed"
    except ValidationError as exc:
        # Whole-file errors (bad headers, encoding, too many rows) fail the job
        job.status = "failed"
        job.error_summary = exc.detail
        session.add(
            CsvImportError(
                job_id=job.id,
                row_number=0,
                field="file",
                error_code="FILE_INVALID",
                error_message=exc.detail[:255],
            )
        )
    await emit_event(
        session,
        event_type="csv_import.completed",
        aggregate_type="csv_import_job",
        aggregate_id=job.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={
            "created": job.created_rows,
            "skipped": job.skipped_rows,
            "errors": job.error_rows,
            "status": job.status,
        },
    )
    return job


async def get_csv_import_job(
    session: AsyncSession, *, organization_id: uuid.UUID, job_id: uuid.UUID
) -> tuple[CsvImportJob, list[CsvImportError]]:
    job = await session.get(CsvImportJob, job_id)
    if job is None or job.organization_id != organization_id:
        raise NotFoundError("Import job not found")
    errors_result = await session.execute(
        select(CsvImportError)
        .where(CsvImportError.job_id == job_id)
        .order_by(CsvImportError.row_number)
    )
    return job, list(errors_result.scalars())
