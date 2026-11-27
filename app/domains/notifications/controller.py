"""In-app notifications (own) and organization email-template overrides."""

import uuid
from datetime import datetime
from typing import Annotated, Any

import msgspec
from litestar import Controller, get, post, put
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.auth import permission_guard
from app.core.errors import ConflictError, NotFoundError, ValidationError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.core.sanitize import validate_email_html
from app.core.schemas import Limit, Offset, Page, Schema
from app.db.base import utcnow
from app.db.models import Notification, NotificationTemplate
from app.domains.notifications.email import CUSTOMIZABLE_TEMPLATES, VARIABLE_RE, render

# ------------------------------------------------------------------ in-app


class NotificationResponse(Schema, kw_only=True):
    id: uuid.UUID
    type: str
    title: str
    body: str
    data: dict[str, Any]
    read_at: datetime | None
    created_at: datetime


class UnreadCount(Schema, kw_only=True):
    unread: int


class MarkedCount(Schema, kw_only=True):
    marked: int


class NotificationController(Controller):
    path = "/notifications"
    tags = ["Notifications"]

    @get("/")
    async def list_notifications(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Limit = 20,
        offset: Offset = 0,
        unread_only: bool = False,
    ) -> Page[NotificationResponse]:
        stmt = select(Notification).where(Notification.user_id == current_user.id)
        if unread_only:
            stmt = stmt.where(Notification.read_at.is_(None))
        total = await db_session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await db_session.scalars(
            stmt.order_by(
                Notification.read_at.is_not(None), Notification.created_at.desc(), Notification.id.desc()
            )
            .limit(limit)
            .offset(offset)
        )
        return Page(
            items=[
                NotificationResponse(
                    id=n.id,
                    type=n.type,
                    title=n.title,
                    body=n.body,
                    data=n.data,
                    read_at=n.read_at,
                    created_at=n.created_at,
                )
                for n in rows
            ],
            total=total or 0,
            limit=limit,
            offset=offset,
        )

    @get("/unread-count")
    async def unread_count(self, db_session: AsyncSession, current_user: CurrentUser) -> UnreadCount:
        count = await db_session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == current_user.id, Notification.read_at.is_(None))
        )
        return UnreadCount(unread=count or 0)

    @post("/{notification_id:uuid}/read", status_code=204)
    async def mark_read(
        self, db_session: AsyncSession, current_user: CurrentUser, notification_id: uuid.UUID
    ) -> None:
        result = await db_session.execute(
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.user_id == current_user.id,
                Notification.read_at.is_(None),
            )
            .values(read_at=utcnow())
        )
        if result.rowcount == 0:
            raise NotFoundError("Notification not found")

    @post("/read-all", status_code=200)
    async def mark_all(self, db_session: AsyncSession, current_user: CurrentUser) -> MarkedCount:
        result = await db_session.execute(
            update(Notification)
            .where(Notification.user_id == current_user.id, Notification.read_at.is_(None))
            .values(read_at=utcnow())
        )
        return MarkedCount(marked=result.rowcount or 0)


# ------------------------------------------------------------------ templates


class TemplateResponse(Schema, kw_only=True):
    template_key: str
    subject_template: str
    body_text_template: str
    body_html_template: str | None
    enabled: bool
    version: int
    updated_by: uuid.UUID | None
    updated_at: datetime | None
    available_variables: list[str]


class TemplateUpdate(Schema, kw_only=True):
    subject_template: Annotated[str, msgspec.Meta(min_length=1, max_length=255)]
    body_text_template: Annotated[str, msgspec.Meta(min_length=1, max_length=20000)]
    expected_version: Annotated[int, msgspec.Meta(ge=0)]
    body_html_template: Annotated[str, msgspec.Meta(max_length=20000)] | None = None
    enabled: bool = True


class TemplatePreviewRequest(Schema, kw_only=True):
    subject_template: Annotated[str, msgspec.Meta(min_length=1, max_length=255)]
    body_text_template: Annotated[str, msgspec.Meta(min_length=1, max_length=20000)]
    body_html_template: Annotated[str, msgspec.Meta(max_length=20000)] | None = None


class TemplatePreview(Schema, kw_only=True):
    subject: str
    body_text: str
    body_html: str | None


def _response(key: str, custom: NotificationTemplate | None) -> TemplateResponse:
    spec = CUSTOMIZABLE_TEMPLATES[key]
    if custom is None:
        return TemplateResponse(
            template_key=key,
            subject_template=spec.subject,
            body_text_template=spec.body_text,
            body_html_template=spec.body_html,
            enabled=True,
            version=0,
            updated_by=None,
            updated_at=None,
            available_variables=list(spec.variables),
        )
    return TemplateResponse(
        template_key=key,
        subject_template=custom.subject_template,
        body_text_template=custom.body_text_template,
        body_html_template=custom.body_html_template,
        enabled=custom.enabled,
        version=custom.version,
        updated_by=custom.updated_by,
        updated_at=custom.updated_at,
        available_variables=list(spec.variables),
    )


def _validate(key: str, subject: str, text: str, html: str | None) -> None:
    spec = CUSTOMIZABLE_TEMPLATES[key]
    errors: list[dict[str, Any]] = []
    if "\r" in subject or "\n" in subject:
        errors.append(field_error("subject_template", "INVALID_SUBJECT", "Subject must be a single line"))
    used: set[str] = set()
    for field, value in (
        ("subject_template", subject),
        ("body_text_template", text),
        ("body_html_template", html),
    ):
        if not value:
            continue
        found = VARIABLE_RE.findall(value)
        unknown = sorted(set(found) - set(spec.variables))
        if unknown:
            errors.append(
                field_error(field, "INVALID_TEMPLATE_VARIABLES", f"Unknown variables: {', '.join(unknown)}")
            )
        if "{{" in VARIABLE_RE.sub("", value) or "}}" in VARIABLE_RE.sub("", value):
            errors.append(
                field_error(field, "INVALID_TEMPLATE_VARIABLES", "Malformed {{ variable }} placeholder")
            )
        used.update(found)
    missing = [v for v in spec.required if v not in used]
    if missing:
        errors.append(
            field_error(
                "body_text_template",
                "INVALID_TEMPLATE_VARIABLES",
                f"Required variables: {', '.join(missing)}",
            )
        )
    if html:
        for code, message in validate_email_html(html):
            errors.append(field_error("body_html_template", code, message))
    if errors:
        raise ValidationError("Template is invalid", errors=errors)


def _known(key: str) -> None:
    if key not in CUSTOMIZABLE_TEMPLATES:
        raise NotFoundError("Template not found")


class NotificationTemplateController(Controller):
    path = "/notification-templates"
    tags = ["Notification templates"]
    guards = [permission_guard("notification_templates:manage")]

    async def _custom(
        self, session: AsyncSession, org_id: uuid.UUID, key: str
    ) -> NotificationTemplate | None:
        return await session.scalar(
            select(NotificationTemplate).where(
                NotificationTemplate.organization_id == org_id, NotificationTemplate.template_key == key
            )
        )

    @get("/")
    async def list_templates(
        self, db_session: AsyncSession, current_user: CurrentUser
    ) -> list[TemplateResponse]:
        customs = {
            t.template_key: t
            for t in await db_session.scalars(
                select(NotificationTemplate).where(
                    NotificationTemplate.organization_id == current_user.organization_id
                )
            )
        }
        return [_response(key, customs.get(key)) for key in CUSTOMIZABLE_TEMPLATES]

    @get("/{template_key:str}")
    async def get_template(
        self, db_session: AsyncSession, current_user: CurrentUser, template_key: str
    ) -> TemplateResponse:
        _known(template_key)
        return _response(
            template_key, await self._custom(db_session, current_user.organization_id, template_key)
        )

    @put("/{template_key:str}")
    async def save_template(
        self, db_session: AsyncSession, current_user: CurrentUser, template_key: str, data: TemplateUpdate
    ) -> TemplateResponse:
        _known(template_key)
        html = (data.body_html_template or "").strip() or None
        _validate(template_key, data.subject_template, data.body_text_template, html)
        custom = await db_session.scalar(
            select(NotificationTemplate)
            .where(
                NotificationTemplate.organization_id == current_user.organization_id,
                NotificationTemplate.template_key == template_key,
            )
            .with_for_update()
        )
        current_version = custom.version if custom else 0
        if data.expected_version != current_version:
            raise ConflictError(
                "Template was changed by someone else",
                errors=[field_error("expected_version", "STALE_VERSION")],
                extra={"current_version": current_version},
            )
        if custom is None:
            custom = NotificationTemplate(
                id=uuid.uuid4(),
                organization_id=current_user.organization_id,
                template_key=template_key,
                version=0,
            )
            db_session.add(custom)
        custom.subject_template = data.subject_template
        custom.body_text_template = data.body_text_template
        custom.body_html_template = html
        custom.enabled = data.enabled
        custom.version = current_version + 1
        custom.updated_by = current_user.id
        custom.updated_at = utcnow()
        await db_session.flush()
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="notification_template.updated",
            target_type="notification_template",
            target_id=template_key,
            changes={"version": custom.version, "enabled": custom.enabled},
        )
        emit_event(
            db_session,
            "notification_template.updated",
            aggregate_type="notification_template",
            aggregate_id=custom.id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            payload={"template_key": template_key, "version": custom.version, "enabled": custom.enabled},
        )
        return _response(template_key, custom)

    @post("/{template_key:str}/preview", status_code=200)
    async def preview(
        self, current_user: CurrentUser, template_key: str, data: TemplatePreviewRequest
    ) -> TemplatePreview:
        _known(template_key)
        html = (data.body_html_template or "").strip() or None
        _validate(template_key, data.subject_template, data.body_text_template, html)
        values = {v: f"example_{v}" for v in CUSTOMIZABLE_TEMPLATES[template_key].variables}
        return TemplatePreview(
            subject=render(data.subject_template, values),
            body_text=render(data.body_text_template, values),
            body_html=render(html, values, escape=True) if html else None,
        )
