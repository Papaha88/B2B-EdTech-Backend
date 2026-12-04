"""Email queue: templates, enqueueing (with org overrides), rendering and SMTP delivery."""

import html
import json
import logging
import re
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

import aiosmtplib
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.events import emit_event
from app.core.security import decrypt_secret, encrypt_secret
from app.db.base import EmailStatus
from app.db.models import EmailTask, NotificationTemplate

logger = logging.getLogger("app.email")

VARIABLE_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")


@dataclass(frozen=True, slots=True)
class TemplateSpec:
    key: str
    variables: tuple[str, ...]
    required: tuple[str, ...]
    subject: str
    body_text: str
    body_html: str | None = None
    customizable: bool = True


TEMPLATES: dict[str, TemplateSpec] = {
    "email_verification": TemplateSpec(
        key="email_verification",
        variables=("code", "ttl_minutes"),
        required=("code",),
        subject="Confirm your EdTech LMS email address",
        body_text="Your email confirmation code is {{ code }}. It expires in {{ ttl_minutes }} minutes.",
        customizable=False,
    ),
    "onboarding_invite": TemplateSpec(
        key="onboarding_invite",
        variables=("employee_first_name", "organization_name", "activation_url", "ttl_hours"),
        required=("activation_url",),
        subject="Activate your EdTech LMS account",
        body_text=(
            "Hello {{ employee_first_name }}, activate your account: {{ activation_url }} "
            "(valid for {{ ttl_hours }} hours)."
        ),
    ),
    "assignment_created": TemplateSpec(
        key="assignment_created",
        variables=("employee_first_name", "organization_name", "lesson_title", "due_at", "is_required"),
        required=("lesson_title",),
        subject="New lesson assigned to you",
        body_text=(
            "Hello {{ employee_first_name }}, a new lesson {{ lesson_title }} was assigned. "
            "Due: {{ due_at }}. Required: {{ is_required }}."
        ),
    ),
    "course_assigned": TemplateSpec(
        key="course_assigned",
        variables=("employee_first_name", "organization_name", "course_title", "lesson_count", "due_at"),
        required=("course_title",),
        subject="New course assigned to you",
        body_text=(
            "Hello {{ employee_first_name }}, the course {{ course_title }} ({{ lesson_count }} lessons) "
            "was assigned to you. Due: {{ due_at }}."
        ),
        customizable=False,
    ),
    "workspace_invite": TemplateSpec(
        key="workspace_invite",
        variables=("workspace_name", "organization_name", "accept_url", "ttl_hours"),
        required=("accept_url",),
        subject="You are invited to a shared workspace",
        body_text=(
            "{{ organization_name }} invites your organization to the workspace {{ workspace_name }}. "
            "Accept the invitation: {{ accept_url }} (valid for {{ ttl_hours }} hours)."
        ),
        customizable=False,
    ),
}

TEMPLATES["ai_escalation"] = TemplateSpec(
    key="ai_escalation",
    variables=(
        "employee_name",
        "employee_email",
        "lesson_title",
        "lesson_url",
        "question",
        "answer",
        "comment",
    ),
    required=("question",),
    subject="Вопрос методологу от сотрудника {{ employee_name }}",
    body_text=(
        "Сотрудник {{ employee_name }} ({{ employee_email }}) просит помощи методолога.\n\n"
        "Урок: {{ lesson_title }}\nСсылка: {{ lesson_url }}\n\n"
        "Вопрос сотрудника:\n{{ question }}\n\n"
        "Ответ ИИ-помощника:\n{{ answer }}\n\n"
        "Комментарий сотрудника:\n{{ comment }}\n"
    ),
    customizable=False,
)

_MEETING_FOOTER = (
    "Когда: {{ when }}\n"
    "Ссылка на созвон: {{ meeting_url }}\n\n"
    "Описание:\n{{ description }}\n\n"
    "Ответить на приглашение и посмотреть детали: {{ calendar_url }}\n\n"
    "{{ calendar_note }}\n"
)
TEMPLATES["calendar_invite"] = TemplateSpec(
    key="calendar_invite",
    variables=(
        "title",
        "when",
        "organizer_name",
        "meeting_url",
        "description",
        "calendar_url",
        "calendar_note",
    ),
    required=("title", "when"),
    subject="Приглашение: {{ title }} — {{ when }}",
    body_text="{{ organizer_name }} приглашает вас на встречу «{{ title }}».\n\n" + _MEETING_FOOTER,
    customizable=False,
)
TEMPLATES["calendar_update"] = TemplateSpec(
    key="calendar_update",
    variables=(
        "title",
        "when",
        "organizer_name",
        "meeting_url",
        "description",
        "calendar_url",
        "calendar_note",
    ),
    required=("title", "when"),
    subject="Встреча изменена: {{ title }} — {{ when }}",
    body_text="{{ organizer_name }} изменил(а) встречу «{{ title }}». Актуальные данные:\n\n"
    + _MEETING_FOOTER,
    customizable=False,
)
TEMPLATES["calendar_cancel"] = TemplateSpec(
    key="calendar_cancel",
    variables=(
        "title",
        "when",
        "organizer_name",
        "meeting_url",
        "description",
        "calendar_url",
        "calendar_note",
    ),
    required=("title", "when"),
    subject="Встреча отменена: {{ title }} — {{ when }}",
    body_text=(
        "Встреча «{{ title }}» ({{ when }}) отменена или вы больше не в списке участников.\n"
        "Организатор: {{ organizer_name }}.\n\n"
        "{{ calendar_note }}\n"
    ),
    customizable=False,
)
TEMPLATES["calendar_reminder"] = TemplateSpec(
    key="calendar_reminder",
    variables=(
        "title",
        "when",
        "minutes",
        "start_time",
        "meeting_url",
        "calendar_url",
        "organizer_name",
        "description",
    ),
    required=("title", "when"),
    subject="Напоминание: «{{ title }}» в {{ start_time }}",
    body_text=(
        "Встреча «{{ title }}» начнётся примерно через {{ minutes }} мин.\n\n"
        "Когда: {{ when }}\n"
        "Ссылка на созвон: {{ meeting_url }}\n"
        "Календарь: {{ calendar_url }}\n"
    ),
    customizable=False,
)

CUSTOMIZABLE_TEMPLATES = {k: v for k, v in TEMPLATES.items() if v.customizable}


def render(template: str, values: dict[str, Any], *, escape: bool = False) -> str:
    def repl(match: re.Match[str]) -> str:
        value = values.get(match.group(1))
        text = "" if value is None else str(value)
        return html.escape(text) if escape else text

    return VARIABLE_RE.sub(repl, template)


async def enqueue_email(
    session: AsyncSession,
    *,
    recipient: str,
    template: str,
    values: dict[str, Any],
    organization_id: uuid.UUID | None,
    secret_values: dict[str, str] | None = None,
    actor_id: uuid.UUID | None = None,
) -> EmailTask:
    """Create an EmailTask (+ `notification.requested`). Org overrides are snapshotted at enqueue time."""
    spec = TEMPLATES[template]
    status = EmailStatus.pending
    snapshot = {
        "subject": spec.subject,
        "body_text": spec.body_text,
        "body_html": spec.body_html,
        "version": 0,
    }
    if spec.customizable and organization_id is not None:
        custom = await session.scalar(
            select(NotificationTemplate).where(
                NotificationTemplate.organization_id == organization_id,
                NotificationTemplate.template_key == template,
            )
        )
        if custom is not None:
            if not custom.enabled:
                status = EmailStatus.suppressed
            snapshot = {
                "subject": custom.subject_template,
                "body_text": custom.body_text_template,
                "body_html": custom.body_html_template,
                "version": custom.version,
            }
    payload: dict[str, Any] = {
        "values": {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in values.items()},
        "template_snapshot": snapshot,
    }
    if secret_values:
        payload["secret_values"] = encrypt_secret(json.dumps(secret_values))
    task = EmailTask(
        id=uuid.uuid4(),
        organization_id=organization_id,
        recipient_email=recipient,
        template=template,
        payload=payload,
        status=status,
    )
    session.add(task)
    if status == EmailStatus.pending:
        emit_event(
            session,
            "notification.requested",
            aggregate_type="email_task",
            aggregate_id=task.id,
            actor_id=actor_id,
            organization_id=organization_id,
            payload={"email_task_id": task.id, "template": template},
        )
    return task


def _derived_values(template: str, values: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
    settings = get_settings()
    base = settings.public_base_url.rstrip("/")
    result = dict(values)
    if template == "onboarding_invite" and secrets.get("token"):
        result["activation_url"] = f"{base}/activate?token={secrets['token']}"
    if template == "workspace_invite" and secrets.get("token"):
        result["accept_url"] = f"{base}/workspaces/invitations/accept?token={secrets['token']}"
    return result


def build_message(task: EmailTask) -> EmailMessage:
    settings = get_settings()
    payload = task.payload or {}
    snapshot = payload.get("template_snapshot") or {}
    spec = TEMPLATES.get(task.template)
    subject_tpl = snapshot.get("subject") or (spec.subject if spec else task.template)
    text_tpl = snapshot.get("body_text") or (spec.body_text if spec else "")
    html_tpl = snapshot.get("body_html")
    secrets: dict[str, str] = {}
    if payload.get("secret_values"):
        decrypted = decrypt_secret(payload["secret_values"])
        if decrypted is None:
            raise RuntimeError("Cannot decrypt email secrets (JWT_SECRET rotated?)")
        secrets = json.loads(decrypted)
    if task.template == "email_verification":
        values = {**(payload.get("values") or {}), **secrets}
    else:
        values = _derived_values(task.template, payload.get("values") or {}, secrets)
    subject = render(subject_tpl, values)
    if "\r" in subject or "\n" in subject:
        raise ValueError("Email subject must not contain line breaks")
    message = EmailMessage()
    message["From"] = f"{settings.smtp_sender_name} <{settings.smtp_sender_email}>"
    message["To"] = task.recipient_email
    message["Subject"] = subject
    message.set_content(render(text_tpl, values))
    if html_tpl:
        message.add_alternative(render(html_tpl, values, escape=True), subtype="html")
    invitation = payload.get("calendar")
    if invitation:
        # shown as an invitation by mail clients, and attached as a file for the rest
        method = invitation["method"]
        message.add_alternative(invitation["ics"], subtype="calendar", params={"method": method})
        message.add_attachment(
            invitation["ics"].encode("utf-8"),
            maintype="application",
            subtype="ics",
            filename="invite.ics" if method == "REQUEST" else "cancel.ics",
        )
    return message


async def send_message(message: EmailMessage) -> None:
    settings = get_settings()
    use_tls_port = settings.smtp_port == 465
    await aiosmtplib.send(
        message,
        hostname=settings.smtp_host,
        port=settings.smtp_port,
        username=settings.smtp_user or None,
        password=settings.smtp_password or None,
        use_tls=settings.smtp_use_tls and use_tls_port,
        start_tls=settings.smtp_use_tls and not use_tls_port,
        timeout=30,
    )
