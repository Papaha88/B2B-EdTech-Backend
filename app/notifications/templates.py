"""Safe tenant-scoped notification template operations."""
from __future__ import annotations

import re
import html as html_escape
import uuid
from typing import Any

import bleach
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError, ValidationError
from app.events.outbox import emit_event
from app.notifications.models import NotificationTemplate

VARIABLES = {
    "onboarding_invite": {"employee_first_name", "organization_name", "activation_url", "ttl_hours"},
    "assignment_created": {"employee_first_name", "organization_name", "lesson_title", "due_at", "is_required"},
}
DEFAULTS = {
    "onboarding_invite": ("Activate your EdTech LMS account", "Hello {{ employee_first_name }}, activate your account: {{ activation_url }} (valid for {{ ttl_hours }} hours)."),
    "assignment_created": ("New lesson assigned to you", "Hello {{ employee_first_name }}, a new lesson {{ lesson_title }} was assigned. Due: {{ due_at }}. Required: {{ is_required }}."),
}
TOKEN = re.compile(r"{{\s*([a-z_]+)\s*}}")


def _validate(template_key: str, subject: str, text: str, html: str | None, values: dict[str, Any]) -> None:
    allowed = VARIABLES.get(template_key)
    if allowed is None:
        raise NotFoundError("Template not found")
    if not subject.strip() or not text.strip():
        raise ValidationError("Subject and plain text body are required")
    full_text = subject + "\n" + text + "\n" + (html or "")
    used = set(TOKEN.findall(full_text))
    required = {"activation_url"} if template_key == "onboarding_invite" else {"lesson_title"}
    if re.sub(TOKEN, "", full_text).find("{{") >= 0 or not used.issubset(allowed) or not required.issubset(used):
        raise ValidationError("Template contains invalid or missing variables", errors=[{"field": "template", "code": "INVALID_TEMPLATE_VARIABLES"}])
    if html is not None:
        clean = bleach.clean(TOKEN.sub("value", html), tags={"p", "br", "strong", "em", "ul", "ol", "li", "a"}, attributes={"a": ["href", "title"]}, protocols={"https", "http"}, strip=True)
        if clean != TOKEN.sub("value", html):
            raise ValidationError("HTML template contains unsupported markup", errors=[{"field": "body_html_template", "code": "UNSAFE_HTML"}])
        if re.search(r"href\s*=\s*['\"]https?://[^'\"]*{{", html, re.IGNORECASE):
            raise ValidationError("Dynamic URLs are not allowed in HTML attributes", errors=[{"field": "body_html_template", "code": "UNSAFE_URL"}])


def render(template: str, values: dict[str, Any]) -> str:
    return TOKEN.sub(lambda match: str(values[match.group(1)]), template)


async def list_templates(session: AsyncSession, organization_id: uuid.UUID) -> list[dict[str, Any]]:
    result = await session.execute(select(NotificationTemplate).where(NotificationTemplate.organization_id == organization_id))
    rows = {row.template_key: row for row in result.scalars()}
    output = []
    for key, (subject, body) in DEFAULTS.items():
        row = rows.get(key)
        output.append({"template_key": key, "subject_template": row.subject_template if row else subject, "body_text_template": row.body_text_template if row else body, "body_html_template": row.body_html_template if row else None, "enabled": row.enabled if row else True, "version": row.version if row else 0, "updated_by": row.updated_by if row else None, "updated_at": row.updated_at if row else None, "available_variables": sorted(VARIABLES[key])})
    return output


async def put_template(session: AsyncSession, *, organization_id: uuid.UUID, actor_id: uuid.UUID, key: str, subject: str, text: str, html: str | None, enabled: bool, expected_version: int | None) -> NotificationTemplate:
    _validate(key, subject, text, html, {})
    row = (await session.execute(select(NotificationTemplate).where(NotificationTemplate.organization_id == organization_id, NotificationTemplate.template_key == key).with_for_update())).scalar_one_or_none()
    actual = row.version if row else 0
    if expected_version != actual:
        raise ConflictError("Notification template version is stale")
    if row is None:
        row = NotificationTemplate(organization_id=organization_id, template_key=key, version=1)
        session.add(row)
    else:
        row.version += 1
    row.subject_template, row.body_text_template, row.body_html_template, row.enabled, row.updated_by = subject, text, html, enabled, actor_id
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="notification_template.updated", target_type="notification_template", target_id=row.id, changes={"version": row.version, "enabled": row.enabled})
    await emit_event(session, event_type="notification_template.updated", aggregate_type="notification_template", aggregate_id=row.id, actor_id=actor_id, organization_id=organization_id, payload={"template_key": key, "version": row.version, "enabled": enabled})
    return row


def render_html(template: str, values: dict[str, Any]) -> str:
    escaped = {key: html_escape.escape(str(value), quote=True) for key, value in values.items()}
    return TOKEN.sub(lambda match: escaped[match.group(1)], template)
