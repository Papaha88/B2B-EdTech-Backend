"""Journal of agent actions: human-readable descriptions, "before" snapshots and compensations for rollback.

Every mutating API call of the agent is recorded with how to undo it. Undo is semantic (compensating API
calls made as the user), not a database restore: creations are deleted, updates restore the
previous values, assignments are revoked. Operations that cannot be undone through the API (deletions,
publishing a new version of an existing lesson, sent invitations) are marked irreversible; whether the agent
asks before running them depends on the conversation's permission mode (see `modes.py`).
"""

import html
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

from app.domains.ai.tools import API_PREFIX, ApiGateway, ApiResult, Principal, is_analytics_export

Reversibility = Literal["reversible", "irreversible", "noop"]


@dataclass(frozen=True, slots=True)
class Step:
    method: str
    path: str
    query: dict[str, Any] = field(default_factory=dict)
    body: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {"method": self.method, "path": self.path, "query": self.query, "body": self.body}


@dataclass(slots=True)
class Ctx:
    params: dict[str, str]
    query: dict[str, Any]
    body: Any
    before: Any
    response: Any

    def b(self, key: str, default: Any = None) -> Any:
        return self.body.get(key, default) if isinstance(self.body, dict) else default

    def r(self, key: str, default: Any = None) -> Any:
        return self.response.get(key, default) if isinstance(self.response, dict) else default

    def old(self, key: str, default: Any = None) -> Any:
        return self.before.get(key, default) if isinstance(self.before, dict) else default


Describe = Callable[[Ctx], str]
Compensate = Callable[[Ctx], list[Step]]


@dataclass(frozen=True, slots=True)
class ActionSpec:
    method: str
    template: str
    describe: Describe
    compensate: Compensate | None  # None -> irreversible; returns [] -> nothing to undo
    snapshot: str | None = None  # GET template fetched before the call
    creates: str | None = None  # entity type created (id taken from the response)
    parent: tuple[str, str] | None = None  # (entity type, path param) the action belongs to
    note: str | None = None
    safe: bool = False

    @property
    def pattern(self) -> re.Pattern[str]:
        regex = re.sub(r"\\\{(\w+)\\\}", r"(?P<\1>[^/]+)", re.escape(API_PREFIX + self.template))
        return re.compile(f"^{regex}$")


def _q(value: Any) -> str:
    return f"«{value}»" if value not in (None, "") else "—"


BLOCK_TYPE_LABELS = {
    "text": "Текст",
    "image": "Картинка",
    "video_link": "Видео",
    "video_file": "Видеофайл",
    "question_single": "Вопрос с одним ответом",
    "question_multiple": "Вопрос с несколькими ответами",
    "question_matching": "Вопрос на сопоставление",
    "definition_card": "Карточка-определение",
}
HINT_CHARS = 60


def block_label(block_type: Any) -> str:
    return BLOCK_TYPE_LABELS.get(str(block_type), str(block_type or "?"))


def _plain(value: Any) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))
    text = " ".join(text.split())
    return text if len(text) <= HINT_CHARS else text[: HINT_CHARS - 1].rstrip(" ,.;:—-") + "…"


def block_hint(block_type: Any, payload: Any) -> str:
    """A short human-readable hint of what the block says (prompt, term, first words of the text)."""
    if not isinstance(payload, dict):
        return ""
    match str(block_type):
        case "text":
            return _plain(payload.get("content"))
        case "question_single" | "question_multiple" | "question_matching":
            return _plain(payload.get("prompt"))
        case "definition_card":
            return _plain(payload.get("term"))
        case "image":
            return _plain(payload.get("alt"))
        case "video_link":
            return urlparse(str(payload.get("url") or "")).hostname or ""
    return ""


def _describe_block(c: Ctx) -> str:
    hint = block_hint(c.b("type"), c.b("payload"))
    return f"Добавление блока «{block_label(c.b('type'))}» в урок" + (f": «{hint}»" if hint else "")


def _person(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    name = f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()
    email = data.get("email")
    return f"{name} ({email})" if name and email else name or email or ""


def _restore_fields(
    fields: tuple[str, ...], empty_for_none: tuple[str, ...] = ()
) -> Callable[[Ctx], dict[str, Any]]:
    """Previous values of the fields the call changed. Some PATCH endpoints treat null as "keep", so
    clearing those fields is expressed with an empty string (the API normalises it to null)."""

    def build(c: Ctx) -> dict[str, Any]:
        if not isinstance(c.body, dict) or not isinstance(c.before, dict):
            return {}
        restored = {}
        for key in fields:
            if key in c.body:
                value = c.old(key)
                restored[key] = "" if value is None and key in empty_for_none else value
        return restored

    return build


def _patch_back(path: str, fields: tuple[str, ...], empty_for_none: tuple[str, ...] = ()) -> Compensate:
    def comp(c: Ctx) -> list[Step]:
        body = _restore_fields(fields, empty_for_none)(c)
        return [Step("PATCH", path.format(**c.params), body=body)] if body else []

    return comp


def _delete_created(path: str) -> Compensate:
    return lambda c: [Step("DELETE", path.format(id=c.r("id"), **c.params))] if c.r("id") else []


def _grant_scope(source: dict[str, Any]) -> dict[str, Any]:
    return {k: source.get(k) for k in ("department_id", "workspace_id") if source.get(k)}


def _same_grant(grant: dict[str, Any], role: str, scope: dict[str, Any]) -> bool:
    return (
        grant.get("role_code") == role
        and (grant.get("department_id") or None) == (scope.get("department_id") or None)
        and (grant.get("workspace_id") or None) == (scope.get("workspace_id") or None)
    )


def _role_assign_comp(c: Ctx) -> list[Step]:
    role = c.b("role_code")
    scope = _grant_scope(c.body if isinstance(c.body, dict) else {})
    if any(_same_grant(g, role, scope) for g in c.before or []):
        return []  # the grant already existed: the call changed nothing
    return [Step("DELETE", f"/employees/{c.params['employee_id']}/roles/{role}", query=scope)]


def _role_revoke_comp(c: Ctx) -> list[Step]:
    role = c.params["role_code"]
    grant = next((g for g in c.before or [] if _same_grant(g, role, c.query)), None)
    if grant is None:
        return []
    body = {"role_code": role, "permissions": grant.get("permissions") or [], **_grant_scope(grant)}
    return [Step("POST", f"/employees/{c.params['employee_id']}/roles", body=body)]


def _member_comp(c: Ctx) -> list[Step]:
    org_id = c.b("organization_id")
    old = next((m for m in c.before or [] if m.get("organization_id") == org_id), None)
    flags = (
        {k: old.get(k, False) for k in ("can_read", "can_write", "can_assign")}
        if old
        else {"can_read": False, "can_write": False, "can_assign": False}
    )
    return [
        Step(
            "POST",
            f"/workspaces/{c.params['workspace_id']}/members",
            body={"organization_id": org_id, **flags},
        )
    ]


def _template_comp(c: Ctx) -> list[Step]:
    if not isinstance(c.before, dict) or c.r("version") is None:
        return []
    body = {
        "subject_template": c.old("subject_template"),
        "body_text_template": c.old("body_text_template"),
        "body_html_template": c.old("body_html_template"),
        "enabled": c.old("enabled", True),
        "expected_version": c.r("version"),
    }
    return [Step("PUT", f"/notification-templates/{c.params['template_key']}", body=body)]


def _assignments_comp(c: Ctx) -> list[Step]:
    created = c.response if isinstance(c.response, list) else []
    return [
        Step("POST", f"/assignments/{a['id']}/revoke") for a in created if isinstance(a, dict) and a.get("id")
    ]


def _status_flip(target: str, when: str, endpoint: str) -> Compensate:
    return lambda c: (
        [Step("POST", f"/departments/{c.params['department_id']}/{endpoint}")]
        if c.old("status") == when
        else []
    )


LESSON_FIELDS = ("title", "description", "tags", "retry_on_incorrect", "duration_seconds")
EMPLOYEE_FIELDS = ("first_name", "last_name", "position", "status", "department_id")

SPECS: tuple[ActionSpec, ...] = (
    # departments
    ActionSpec(
        "POST",
        "/departments",
        lambda c: f"Создание департамента {_q(c.b('name'))}",
        _delete_created("/departments/{id}"),
        creates="department",
    ),
    ActionSpec(
        "PATCH",
        "/departments/{department_id}",
        lambda c: f"Переименование департамента {_q(c.old('name'))} → {_q(c.b('name'))}",
        _patch_back("/departments/{department_id}", ("name",)),
        snapshot="/departments/{department_id}",
        parent=("department", "department_id"),
    ),
    ActionSpec(
        "POST",
        "/departments/{department_id}/move",
        lambda c: f"Перемещение департамента {_q(c.old('name'))}",
        lambda c: [
            Step(
                "POST",
                f"/departments/{c.params['department_id']}/move",
                body={"new_parent_id": c.old("parent_id")},
            )
        ],
        snapshot="/departments/{department_id}",
        parent=("department", "department_id"),
    ),
    ActionSpec(
        "POST",
        "/departments/{department_id}/archive",
        lambda c: f"Архивация департамента {_q(c.old('name'))}",
        _status_flip("archived", "active", "restore"),
        snapshot="/departments/{department_id}",
        parent=("department", "department_id"),
    ),
    ActionSpec(
        "POST",
        "/departments/{department_id}/restore",
        lambda c: f"Восстановление департамента {_q(c.old('name'))}",
        _status_flip("active", "archived", "archive"),
        snapshot="/departments/{department_id}",
        parent=("department", "department_id"),
    ),
    ActionSpec(
        "DELETE",
        "/departments/{department_id}",
        lambda c: f"Удаление департамента {_q(c.old('name'))}",
        None,
        snapshot="/departments/{department_id}",
    ),
    # employees
    ActionSpec(
        "POST",
        "/employees",
        lambda c: f"Приглашение сотрудника {_person(c.body) or c.b('email')}",
        _delete_created("/employees/{id}"),
        creates="employee",
        note="письмо-приглашение уже отправлено и не отзывается",
    ),
    ActionSpec(
        "PATCH",
        "/employees/{employee_id}",
        lambda c: f"Изменение сотрудника {_person(c.before)}",
        _patch_back("/employees/{employee_id}", EMPLOYEE_FIELDS, ("position",)),
        snapshot="/employees/{employee_id}",
        parent=("employee", "employee_id"),
    ),
    ActionSpec(
        "DELETE",
        "/employees/{employee_id}",
        lambda c: f"Удаление сотрудника {_person(c.before)}",
        None,
        snapshot="/employees/{employee_id}",
    ),
    ActionSpec("POST", "/employees/imports", lambda c: "Импорт сотрудников из CSV", None),
    ActionSpec(
        "POST",
        "/employees/{employee_id}/roles",
        lambda c: f"Выдача роли {_q(c.b('role_code'))} сотруднику",
        _role_assign_comp,
        snapshot="/employees/{employee_id}/roles",
        parent=("employee", "employee_id"),
    ),
    ActionSpec(
        "DELETE",
        "/employees/{employee_id}/roles/{role_code}",
        lambda c: f"Отзыв роли {_q(c.params.get('role_code'))} у сотрудника",
        _role_revoke_comp,
        snapshot="/employees/{employee_id}/roles",
        parent=("employee", "employee_id"),
    ),
    # courses
    ActionSpec(
        "POST",
        "/courses",
        lambda c: f"Создание курса {_q(c.b('title'))}",
        _delete_created("/courses/{id}"),
        creates="course",
    ),
    ActionSpec(
        "PATCH",
        "/courses/{course_id}",
        lambda c: f"Изменение курса {_q(c.old('title'))}",
        _patch_back("/courses/{course_id}", ("title", "description")),
        snapshot="/courses/{course_id}",
        parent=("course", "course_id"),
    ),
    ActionSpec(
        "DELETE",
        "/courses/{course_id}",
        lambda c: f"Удаление курса {_q(c.old('title'))}",
        None,
        snapshot="/courses/{course_id}",
    ),
    # lessons
    ActionSpec(
        "POST",
        "/lessons",
        lambda c: f"Создание урока {_q(c.b('title'))}",
        _delete_created("/lessons/{id}"),
        creates="lesson",
    ),
    ActionSpec(
        "PATCH",
        "/lessons/{lesson_id}",
        lambda c: f"Изменение урока {_q(c.old('title'))}",
        _patch_back("/lessons/{lesson_id}", LESSON_FIELDS),
        snapshot="/lessons/{lesson_id}",
        parent=("lesson", "lesson_id"),
    ),
    ActionSpec(
        "DELETE",
        "/lessons/{lesson_id}",
        lambda c: f"Удаление урока {_q(c.old('title'))}",
        None,
        snapshot="/lessons/{lesson_id}",
    ),
    ActionSpec(
        "POST",
        "/lessons/{lesson_id}/blocks",
        _describe_block,
        lambda c: (
            [Step("DELETE", f"/lessons/{c.params['lesson_id']}/blocks/{c.r('id')}")] if c.r("id") else []
        ),
        parent=("lesson", "lesson_id"),
    ),
    ActionSpec(
        "PATCH",
        "/lessons/{lesson_id}/blocks/order",
        lambda c: "Изменение порядка блоков урока",
        None,
        parent=("lesson", "lesson_id"),
    ),
    ActionSpec(
        "PATCH",
        "/lessons/{lesson_id}/blocks/{block_id}",
        lambda c: "Изменение блока урока",
        None,
        parent=("lesson", "lesson_id"),
        note="прежнее содержимое блока не сохраняется",
    ),
    ActionSpec(
        "DELETE",
        "/lessons/{lesson_id}/blocks/{block_id}",
        lambda c: "Удаление блока из урока",
        None,
        parent=("lesson", "lesson_id"),
    ),
    ActionSpec(
        "POST",
        "/lessons/{lesson_id}/images",
        lambda c: "Загрузка картинки для урока",
        lambda c: [],
        parent=("lesson", "lesson_id"),
    ),
    ActionSpec(
        "POST",
        "/lessons/{lesson_id}/documents",
        lambda c: "Прикрепление документа к уроку",
        lambda c: (
            [Step("DELETE", f"/lessons/{c.params['lesson_id']}/documents/{c.r('id')}")] if c.r("id") else []
        ),
        parent=("lesson", "lesson_id"),
    ),
    ActionSpec(
        "DELETE",
        "/lessons/{lesson_id}/documents/{document_id}",
        lambda c: "Удаление документа урока",
        None,
        parent=("lesson", "lesson_id"),
    ),
    ActionSpec(
        "POST",
        "/lessons/{lesson_id}/publish",
        lambda c: f"Публикация урока {_q(c.old('title'))}",
        None,
        snapshot="/lessons/{lesson_id}",
        parent=("lesson", "lesson_id"),
        note="опубликованную версию нельзя снять с публикации",
    ),
    # assignments
    ActionSpec(
        "POST",
        "/assignments",
        lambda c: (
            "Назначение "
            + ("курса" if c.b("course_id") else "урока")
            + (
                f" сотрудникам ({len(c.b('employee_ids'))})"
                if c.b("employee_ids")
                else f" департаментам ({len(c.b('department_ids') or [])})"
            )
        ),
        _assignments_comp,
        note="откат отзывает созданные назначения (они остаются в истории со статусом revoked)",
    ),
    ActionSpec("POST", "/assignments/{assignment_id}/revoke", lambda c: "Отзыв назначения", None),
    # workspaces
    ActionSpec(
        "POST",
        "/workspaces",
        lambda c: f"Создание workspace {_q(c.b('name'))}",
        _delete_created("/workspaces/{id}"),
        creates="workspace",
    ),
    ActionSpec("DELETE", "/workspaces/{workspace_id}", lambda c: "Удаление workspace", None),
    ActionSpec(
        "POST",
        "/workspaces/{workspace_id}/members",
        lambda c: "Изменение доступа организации к workspace",
        _member_comp,
        snapshot="/workspaces/{workspace_id}/members",
        parent=("workspace", "workspace_id"),
    ),
    ActionSpec(
        "POST",
        "/workspaces/{workspace_id}/invite",
        lambda c: f"Приглашение в workspace: {c.b('email')}",
        None,
    ),
    ActionSpec("POST", "/workspaces/invitations/accept", lambda c: "Принятие приглашения в workspace", None),
    # knowledge base
    ActionSpec(
        "POST",
        "/kb/documents/{document_id}/proposals",
        lambda c: (
            ("Правка страницы базы знаний" if c.b("apply") else "Предложение правки страницы базы знаний")
            + (f": {_q(c.b('summary'))}" if c.b("summary") else "")
        ),
        None,
        note="откат — через историю версий страницы",
    ),
    # misc
    ActionSpec(
        "PUT",
        "/notification-templates/{template_key}",
        lambda c: f"Изменение шаблона письма {_q(c.params.get('template_key'))}",
        _template_comp,
        snapshot="/notification-templates/{template_key}",
    ),
    ActionSpec(
        "POST",
        "/notification-templates/{template_key}/preview",
        lambda c: "Предпросмотр шаблона письма",
        lambda c: [],
        safe=True,
    ),
    ActionSpec(
        "PATCH",
        "/me",
        lambda c: "Изменение профиля администратора",
        _patch_back("/me", ("first_name", "last_name", "position"), ("position",)),
        snapshot="/me",
    ),
    ActionSpec(
        "POST",
        "/notifications/{notification_id}/read",
        lambda c: "Отметка уведомления",
        lambda c: [],
        safe=True,
    ),
    ActionSpec(
        "POST", "/notifications/read-all", lambda c: "Отметка всех уведомлений", lambda c: [], safe=True
    ),
)

_COMPILED = [(spec, spec.pattern) for spec in SPECS]

RESOURCE_NOUNS = {
    "employees": "сотрудники",
    "departments": "департаменты",
    "courses": "курсы",
    "lessons": "уроки",
    "assignments": "назначения",
    "attempts": "попытки",
    "workspaces": "workspace'ы",
    "catalog": "каталог",
    "dashboard": "дашборд",
    "analytics": "аналитика",
    "leaderboard": "рейтинг",
    "achievements": "достижения",
    "subscription": "подписка",
    "plans": "тарифы",
    "notification-templates": "шаблоны писем",
    "notifications": "уведомления",
    "audit-log": "журнал аудита",
    "me": "профиль",
}


def match(method: str, path: str) -> tuple[ActionSpec, dict[str, str]] | None:
    best: tuple[ActionSpec, dict[str, str]] | None = None
    for spec, pattern in _COMPILED:
        if spec.method != method.upper():
            continue
        found = pattern.match(path)
        if found and (best is None or len(found.groupdict()) < len(best[1])):
            best = (spec, found.groupdict())
    return best


def read_description(path: str) -> str:
    if is_analytics_export("GET", path):
        return "Выгрузка аналитики"
    parts = [p for p in path.removeprefix(API_PREFIX).split("/") if p]
    noun = RESOURCE_NOUNS.get(parts[0], parts[0]) if parts else "данные"
    return f"Просмотр: {noun}" + (" (подробно)" if len(parts) > 1 else "")


@dataclass(slots=True)
class Prepared:
    method: str
    path: str
    query: dict[str, Any]
    body: Any
    spec: ActionSpec | None
    params: dict[str, str]
    before: Any
    description: str

    @property
    def mutating(self) -> bool:
        return self.method != "GET"

    @property
    def reversible_hint(self) -> bool | None:
        if not self.mutating:
            return None
        return self.spec is not None and self.spec.compensate is not None


async def prepare(
    gateway: ApiGateway,
    principal: Principal,
    method: str,
    path: str,
    query: dict[str, Any],
    body: Any,
    request_id: str,
) -> Prepared:
    method = method.upper()
    if method == "GET":
        return Prepared(method, path, query, body, None, {}, None, read_description(path))
    matched = match(method, path)
    spec, params = matched if matched else (None, {})
    before = None
    if spec is not None and spec.snapshot:
        snap = await gateway.request(
            principal, "GET", API_PREFIX + spec.snapshot.format(**params), request_id=request_id + "s"
        )
        before = snap.body if snap.ok else None
        if isinstance(before, dict) and isinstance(before.get("items"), list):
            before = before["items"]
    ctx = Ctx(params, query, body, before, None)
    try:
        description = spec.describe(ctx) if spec else f"{method} {path.removeprefix(API_PREFIX)}"
    except Exception:
        description = f"{method} {path.removeprefix(API_PREFIX)}"
    return Prepared(method, path, query, body, spec, params, before, description)


@dataclass(slots=True)
class ActionOutcome:
    reversibility: Reversibility
    compensation: list[dict[str, Any]]
    entity_type: str | None
    entity_id: str | None
    parent_type: str | None
    parent_id: str | None
    note: str | None


def outcome(prepared: Prepared, result: ApiResult) -> ActionOutcome:
    spec = prepared.spec
    parent_type = parent_id = None
    if spec and spec.parent:
        parent_type, parent_id = spec.parent[0], (prepared.params.get(spec.parent[1]) or "").lower() or None
    entity_type = entity_id = None
    if spec and spec.creates and result.ok and isinstance(result.body, dict) and result.body.get("id"):
        entity_type, entity_id = spec.creates, str(result.body["id"]).lower()
    if not result.ok:
        return ActionOutcome("noop", [], None, None, parent_type, parent_id, "запрос завершился ошибкой")
    if spec is None or spec.compensate is None:
        return ActionOutcome(
            "irreversible", [], entity_type, entity_id, parent_type, parent_id, spec.note if spec else None
        )
    ctx = Ctx(prepared.params, prepared.query, prepared.body, prepared.before, result.body)
    try:
        steps = spec.compensate(ctx)
    except Exception:
        return ActionOutcome(
            "irreversible", [], entity_type, entity_id, parent_type, parent_id, "не удалось построить откат"
        )
    return ActionOutcome(
        "reversible" if steps else "noop",
        [s.as_dict() for s in steps],
        entity_type,
        entity_id,
        parent_type,
        parent_id,
        spec.note,
    )
