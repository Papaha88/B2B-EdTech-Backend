"""Email task creation and SMTP sending (async, with retry)."""

from __future__ import annotations

import logging
from email.message import EmailMessage
import base64
import hashlib
from typing import Any

import aiosmtplib
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.config import get_settings
from app.notifications.models import EmailTask

logger = logging.getLogger(__name__)

TEMPLATES: dict[str, str] = {
    "onboarding_invite": (
        "Welcome to EdTech LMS!\n\n"
        "You have been invited to join your organization's learning workspace.\n"
        "Activate your account and set your password using this one-time link "
        "(valid for {ttl_hours} hours):\n\n"
        "{activation_url}\n\n"
        "If you did not expect this invitation, ignore this email."
    ),
    "workspace_invite": (
        "Hello!\n\n"
        "You have been invited to join the workspace '{workspace_name}' on EdTech LMS.\n"
        "Accept the invitation using this link (valid for {ttl_hours} hours):\n\n"
        "{accept_url}\n\n"
        "If you did not expect this invitation, ignore this email."
    ),
    "assignment_created": (
        "Hello {first_name}!\n\n"
        "A new lesson \"{lesson_title}\" has been assigned to you.\n"
        "Due: {due_at}\nRequired: {is_required}\n\n"
        "Open your dashboard to start learning."
    ),
    "course_assigned": (
        "Hello {first_name}!\n\n"
        "The course \"{course_title}\" has been assigned to you. "
        "It contains {lesson_count} published lessons.\n"
        "Due: {due_at}\nRequired: {is_required}\n\n"
        "Open your dashboard to start learning."
    ),
}


def _token_cipher() -> Fernet:
    from app.infrastructure.config import get_settings

    key = base64.urlsafe_b64encode(
        hashlib.sha256(get_settings().jwt_secret_str.encode("utf-8")).digest()
    )
    return Fernet(key)


def encrypt_onboarding_token(raw_token: str) -> str:
    return _token_cipher().encrypt(raw_token.encode("utf-8")).decode("ascii")


def decrypt_onboarding_token(encrypted_token: str) -> str:
    try:
        return _token_cipher().decrypt(encrypted_token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError) as exc:
        raise ValueError("Invalid onboarding token envelope") from exc


async def enqueue_email(
    session: AsyncSession,
    *,
    recipient_email: str,
    template: str,
    payload: dict[str, Any],
    organization_id: Any | None = None,
) -> EmailTask:
    if template not in TEMPLATES:
        raise ValueError(f"Unknown email template: {template}")
    task = EmailTask(
        organization_id=organization_id,
        recipient_email=recipient_email,
        template=template,
        payload=payload,
    )
    session.add(task)
    await session.flush()
    # Spec 10.2: notification.requested is part of the minimal event contract
    from app.events.outbox import emit_event

    await emit_event(
        session,
        event_type="notification.requested",
        aggregate_type="email_task",
        aggregate_id=task.id,
        actor_id=None,
        organization_id=organization_id,
        payload={"template": template, "recipient_email": recipient_email, "email_task_id": str(task.id)},
    )
    return task


async def send_email(task: EmailTask) -> None:
    """Send one email via SMTP. Raises on failure; caller handles retry."""
    settings = get_settings()
    payload = dict(task.payload)
    if task.template == "onboarding_invite":
        encrypted_token = payload.pop("encrypted_token", None)
        if not isinstance(encrypted_token, str):
            raise ValueError("Onboarding email is missing its token envelope")
        payload["activation_url"] = (
            get_settings().public_base_url.rstrip("/")
            + "/api/v1/auth/activate?token="
            + decrypt_onboarding_token(encrypted_token)
        )
    body = TEMPLATES[task.template].format(**payload)
    message = EmailMessage()
    message["From"] = f"{settings.smtp_sender_name} <{settings.smtp_sender_email}>"
    message["To"] = task.recipient_email
    message["Subject"] = {
        "onboarding_invite": "Activate your EdTech LMS account",
        "assignment_created": "New lesson assigned to you",
        "course_assigned": "New course assigned to you",
        "workspace_invite": "You are invited to join a workspace on EdTech LMS",
    }[task.template]
    message.set_content(body)

    smtp_password = settings.smtp_password.get_secret_value()
    logger.info(
        "SMTP send starting: host=%s port=%s tls=%s user_configured=%s "
        "password_configured=%s sender_email=%s sender_name=%s",
        settings.smtp_host,
        settings.smtp_port,
        settings.smtp_use_tls,
        bool(settings.smtp_user),
        bool(smtp_password),
        settings.smtp_sender_email,
        settings.smtp_sender_name,
    )
    try:
        await aiosmtplib.send(
            message,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_user or None,
            password=smtp_password or None,
            use_tls=settings.smtp_use_tls,
            start_tls=False,
        )
    except Exception as exc:
        logger.error(
            "SMTP send failed: host=%s port=%s error_type=%s",
            settings.smtp_host,
            settings.smtp_port,
            type(exc).__name__,
        )
        raise
    logger.info("SMTP send completed: host=%s port=%s", settings.smtp_host, settings.smtp_port)


async def process_pending_emails(
    session: AsyncSession, *, limit: int = 20, task_id: Any | None = None
) -> int:
    """Worker loop body: send pending emails, mark sent or record errors.

    Failed tasks are skipped for a backoff window before being retried.
    """
    settings = get_settings()
    from app.infrastructure.db.base import utcnow

    now = utcnow()
    query = select(EmailTask).where(EmailTask.status == "pending")
    if task_id is not None:
        query = query.where(EmailTask.id == task_id)
    result = await session.execute(
        query.order_by(EmailTask.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    tasks = list(result.scalars())
    sent = 0
    for task in tasks:
        # Exponential backoff: wait retry_backoff * 2^(attempts-1) after a failure
        if task.attempts > 0 and task.last_error:
            # last_error is set on failure; approximate the failure time by
            # updated_at if present, else retry immediately
            retry_not_before = None
            updated = getattr(task, "updated_at", None)
            if updated is not None:
                from datetime import timedelta

                wait = settings.email_retry_backoff_seconds * (2 ** (task.attempts - 1))
                retry_not_before = updated + timedelta(seconds=wait)
            if retry_not_before is not None and now < retry_not_before:
                continue
        try:
            await send_email(task)
            task.status = "sent"
            task.sent_at = utcnow()
            sent += 1
        except Exception as exc:  # noqa: BLE001 - record and retry later
            task.attempts += 1
            task.last_error = str(exc)[:500]
            if task.attempts >= settings.email_max_retries:
                task.status = "failed"
    await session.commit()
    return sent
