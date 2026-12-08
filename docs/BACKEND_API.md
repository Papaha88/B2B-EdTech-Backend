# B2B EdTech LMS — спецификация бэкенда и API (для переписывания с нуля)

> Документ составлен по коду прежней реализации (ветка `prod`, ноябрь 2026). Старый код из репозитория удалён: этот файл — единственная спецификация, по которой бэкенд пишется с нуля. Упоминания путей вроде `app/...` или `main.py` — это ориентиры на структуру старой реализации, а не существующие файлы; структуру можно улучшать, сохраняя контракт API и поведение.
> **Вне объёма:** корпоративный календарь (`/calendar/*`, `app/calendar`) и AI-ассистент (`/ai/*`, `app/ai`, RAG/Qdrant). Их не переносим; связанные с ними события, письма и настройки тоже опущены.
> В конце (§12) — список багов и расхождений текущей реализации, которые **не надо** повторять.

---

## 1. Что это за проект

Multi-tenant платформа корпоративного обучения: компания (организация) регистрируется, строит дерево департаментов, заводит сотрудников (вручную или CSV-импортом), собирает **микроуроки из типизированных блоков** (текст, картинка, видео-ссылка, вопросы, карточки определений), объединяет их в курсы, **назначает** уроки/курсы сотрудникам или целым департаментам, сотрудники проходят уроки в линейном «плеере», а администратор видит прогресс, аналитику, рейтинг, аудит. Есть достижения, полуанонимные отзывы на уроки, in-app уведомления, email-уведомления с редактируемыми шаблонами, офлайн-пакеты уроков для PWA и совместные (межорганизационные) workspace'ы.

Ключевые свойства:

- **Multi-tenant isolation.** Все данные привязаны к `organization_id`. Чужой объект всегда отвечает единообразным `404` (не `403`), чтобы не раскрывать факт существования.
- **Версионирование контента.** Опубликованная версия урока неизменяема. Правка опубликованного урока создаёт новый draft (копию блоков). Назначение и попытка закрепляются за конкретной версией.
- **Server-side source of truth.** Порядок блоков, правильность ответов, прогресс, балл, завершение считаются только на сервере. Ключи ответов (`correct_option_key(s)`, `correct_pairs`) никогда не уходят клиенту-ученику.
- **Event-driven.** Каждое бизнес-изменение пишет доменное событие в **transactional outbox** (PostgreSQL) в той же транзакции; отдельный воркер публикует их в **Kafka**; консьюмеры строят аналитику в **ClickHouse**, отправляют email и создают in-app уведомления.
- **Audit log.** Неизменяемый журнал бизнес-действий с tenant- и department-scope.

## 2. Технологический стек

| Слой | Технология |
|---|---|
| Язык | Python 3.14, пакетный менеджер **uv** |
| Web-фреймворк | **Litestar 2.24** (`litestar[jwt,standard]`), async, REST/JSON, OpenAPI/Swagger из коробки |
| Валидация DTO | Pydantic v2 (DTO отдельно от ORM-моделей), pydantic-settings для конфига |
| БД (source of truth) | **PostgreSQL 17**, SQLAlchemy 2 (async, asyncpg), Alembic-миграции (применяются при старте api: `alembic upgrade head`) |
| Шина событий | **Kafka** (Confluent 7.7, aiokafka), один топик `edtech.domain.events`, transactional outbox |
| Аналитика (read model) | **ClickHouse** 24 (`clickhouse-driver`, native-порт 9000), таблица событий на `ReplacingMergeTree`, batch-insert |
| Кэш / rate limit | **Redis 7** (`REDIS_URL`) — см. §4.6 |
| Почта | Yandex SMTP через aiosmtplib (STARTTLS, порт 587) |
| Пароли | Argon2 (argon2-cffi) |
| JWT | HS256 (Litestar `JWTAuth`) |
| Санитизация | bleach (HTML-подмножество в блоках и email-шаблонах) |
| Шифрование токена в email-очереди | `cryptography.Fernet` |
| Контейнеры | Docker Compose: `api`, `workers`, `postgres`, `kafka` (+zookeeper), `clickhouse`, `redis` |
| Тесты | pytest + pytest-asyncio |

## 3. Архитектура

### 3.1. Процессы

| Процесс | Команда | Что делает |
|---|---|---|
| `api` | `uvicorn main:app` (порт 8000) | Litestar REST API под префиксом `/api/v1`; опционально раздаёт собранный фронтенд (PWA) из `STATIC_DIR` |
| `workers` | `python -m app.infrastructure.workers` | Один asyncio-процесс, `asyncio.gather` всех фоновых циклов (§4.4). Перед стартом ждёт, пока миграции создадут `outbox_events` (до ~60 с) |

### 3.2. Модули (`app/`)

```
api/            контроллеры Litestar, DTO, маппинг ошибок
auth/           JWT, Argon2, guards, RBAC+ABAC permissions
organizations/  организация, workspace, членство, приглашения, регистрация
departments/    дерево департаментов (adjacency list + materialized path)
users/          сотрудники, онбординг-токены, CSV-импорт
courses/        курсы
lessons/        уроки, версии, блоки, валидация/санитизация, хранилище картинок
assignments/    назначения (на сотрудников и департаменты)
attempts/       плеер: попытки, ответы, прогресс, скоринг
achievements/   достижения и уровни
reviews/        полуанонимные отзывы на уроки
analytics/      дашборды, rollup по департаментам, лидерборд, CSV, запись в ClickHouse
events/         outbox-модель, emit_event, publisher в Kafka
notifications/  email-очередь + SMTP, редактируемые шаблоны, in-app уведомления (consumer, rules, cleanup)
subscriptions/  тарифы и подписка
audit/          AuditRecord, request_id
offline/        офлайн-пакеты уроков
web/            раздача PWA, кэш-заголовки, HTTPS/HSTS, совместимость версий клиента
infrastructure/ config, db engine/session, workers
```

**Слои:** контроллер тонкий (парсинг/валидация → загрузка пользователя → проверка прав → вызов сервиса → DTO). Бизнес-правила — в сервисах. Сервис, меняющий состояние, в той же транзакции пишет `AuditRecord` (`record_action`) и outbox-событие (`emit_event`).

### 3.3. Транзакции

Зависимость `get_db_session` даёт одну `AsyncSession` на запрос: `commit` после успешного хендлера, `rollback` при исключении. Поэтому состояние + аудит + outbox-событие коммитятся атомарно. Сессия: `expire_on_commit=False`, `autoflush=False`.

### 3.4. Middleware (порядок как в `main.py`)

1. **delivery_middleware** — (а) при `HTTPS_REDIRECT=true` редиректит HTTP→HTTPS `308` (кроме `/health`); (б) если задан `MIN_CLIENT_VERSION` и заголовок `X-Client-Version` клиента меньше — отвечает `426 CLIENT_OUTDATED` (кроме `/version`, `/health`, `/schema*`; отсутствующий/непарсящийся заголовок не блокируется); (в) на каждый ответ ставит `X-App-Version`, `X-Min-Client-Version` (если задан), для путей API — `Cache-Control: no-store` (если хендлер не задал свой), на HTTPS — `Strict-Transport-Security` (по умолчанию 1 год в production).
2. **JWT auth** (Litestar `JWTAuth`).
3. **RequestId** — генерирует `uuid4` на запрос, кладёт в `scope["request_id"]` и в contextvar (подхватывается аудитом и телом ошибок).
4. **Security headers** — `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.
5. **Rate limit** — защита от подбора, только для эндпоинтов `/auth/*` с угадываемыми секретами (`login`, `register`, `activate`, `organization`, `verify-email` и т. п.): `RATE_LIMIT_ATTEMPTS` (10) запросов в минуту на `IP + путь`. `/auth/refresh` не ограничивается: refresh-токен подписан, подбирать нечего, а фронтенд вызывает его при каждой загрузке страницы.

CORS: `CORS_ORIGINS` (через запятую), `allow_headers=*`, `expose_headers=[X-App-Version, X-Min-Client-Version, ETag]`.

OpenAPI: `/api/v1/schema` (Swagger: `/api/v1/schema/swagger/`), схема безопасности `BearerToken` (http bearer JWT).

---

## 4. Event-driven архитектура (Kafka + ClickHouse)

### 4.1. Transactional outbox

`emit_event(session, event_type, aggregate_type, aggregate_id, actor_id?, organization_id?, workspace_id?, department_id?, payload?, event_version=1)`:

- проверяет, что `event_type` входит в реестр `EVENT_TYPES` (иначе `ValueError`);
- добавляет строку `outbox_events` в **текущую** транзакцию — событие появляется только если бизнес-изменение закоммичено.

Таблица `outbox_events`: `id`, `event_id` (uuid, unique), `event_type`, `event_version`, `occurred_at`, `actor_id`, `organization_id`, `workspace_id`, `department_id`, `aggregate_type`, `aggregate_id`, `payload` (JSONB), `status` (`pending` / `published` / `failed`), `attempts`, `last_error`, `created_at`, `published_at`.

### 4.2. Envelope события в Kafka

Топик `KAFKA_TOPIC_DOMAIN_EVENTS` = `edtech.domain.events`, ключ сообщения = `organization_id` (или `aggregate_id`, если орг нет) — порядок событий внутри тенанта. Значение — JSON:

```json
{
  "event_id": "uuid", "event_type": "assignment.created", "event_version": 1,
  "occurred_at": "ISO-8601", "actor_id": "uuid|null", "organization_id": "uuid|null",
  "workspace_id": "uuid|null", "department_id": "uuid|null",
  "aggregate_type": "assignment", "aggregate_id": "uuid", "payload": { }
}
```

Payload несёт только ID и технические поля (никаких имён департаментов, текстов отзывов и т.п.).

### 4.3. Outbox publisher

Цикл каждые `KAFKA_OUTBOX_POLL_INTERVAL` (1 с): берёт до `KAFKA_OUTBOX_BATCH_SIZE` (100) `pending` событий по `created_at`, публикует идемпотентным продюсером (`acks=all`, `enable_idempotence=True`). Успех → `published` + `published_at`; ошибка → `attempts++`, `last_error`; после 5 попыток → `failed`.

### 4.4. Фоновые воркеры (процесс `workers`)

| Цикл | Тип | Что делает |
|---|---|---|
| `outbox_publisher_loop` | poll PG | Outbox → Kafka (§4.3) |
| `analytics_consumer_loop` | Kafka, group `edtech-analytics` | Батчами пишет события в ClickHouse (§4.5), пропуская события удалённых аккаунтов. Ручной commit offset только после успешного insert (at-least-once); битые сообщения пропускает |
| `notifications_consumer_loop` | Kafka, group `edtech-notifications` | На событие `notification.requested` сразу отправляет конкретный `EmailTask` (`payload.email_task_id`) |
| `email_worker_loop` | poll PG | Страховочный опрос `email_tasks` со статусом `pending` (до 20 шт., `FOR UPDATE SKIP LOCKED`), экспоненциальный backoff `EMAIL_RETRY_BACKOFF_SECONDS * 2^(attempts-1)`, после `EMAIL_MAX_RETRIES` (3) → `failed` |
| `in_app_notifications_consumer_loop` | Kafka, group `edtech-in-app-notifications` | По правилам (§4.7) создаёт строки `notifications`; на `attempt.completed` также начисляет достижения |
| `csv_import_worker_loop` | poll PG | Обрабатывает `csv_import_jobs` в статусе `pending` (и «зависшие» `processing` старше 10 мин) |
| `notification_cleanup_loop` | раз в час | Удаляет **прочитанные** in-app уведомления старше 30 дней |

Все консьюмеры идемпотентны по `event_id` (in-app: уникальный индекс `(event_id, user_id)`; ClickHouse: `ReplacingMergeTree ORDER BY event_id`; email: задача отправляется только из статуса `pending` под row-lock).

### 4.5. ClickHouse

При старте консьюмера (idempotent DDL):

```sql
CREATE DATABASE IF NOT EXISTS edtech_analytics;
CREATE TABLE IF NOT EXISTS edtech_analytics.events (
  event_id UUID, event_type String, event_version UInt8,
  occurred_at DateTime64(3,'UTC'), actor_id Nullable(UUID),
  organization_id Nullable(UUID), department_id Nullable(UUID),
  aggregate_type String, aggregate_id UUID, payload String  -- JSON
) ENGINE = ReplacingMergeTree() ORDER BY event_id;
```

Это append-only read model для аналитики/BI. **Важно:** HTTP-эндпоинты аналитики сейчас считают всё по PostgreSQL (source of truth); ClickHouse только накапливает поток событий (в ответах аналитики есть поле `eventual_consistency_note`). При переписывании можно перевести тяжёлые агрегаты на ClickHouse, но контракт ответов должен остаться прежним.

**Аналитика ИИ** (исключение из правила выше: считается в ClickHouse). DDL — `app/domains/analytics/clickhouse_schema.py` (`ensure_schema`, вызывается консьюмером и API при первом подключении). Поверх `events` materialized views строят типизированные таблицы:

| Таблица | Источник | Ключ / движок |
|---|---|---|
| `ai_requests` | `ai.request_finished`, одна строка на запрос | `ReplacingMergeTree`, `ORDER BY (organization_id, toDate(occurred_at), event_id)` |
| `ai_llm_calls` | `ai.request_finished`, `ARRAY JOIN payload.calls` — строка на вызов модели | то же + `call_index` |
| `ai_feedback` | `ai.feedback_submitted`, последняя оценка сообщения | `ReplacingMergeTree(occurred_at)`, `ORDER BY (organization_id, message_id)` |

Запросы читают с `FINAL` (доставка at-least-once). TTL нет — история KPI не удаляется, в отличие от `ai_chat_logs`. Тексты промптов и ответов в ClickHouse не попадают. При удалении аккаунта в этих таблицах `user_id` обнуляется (`ALTER … UPDATE`), счётчики сохраняются; сырые `events` удаляются как раньше.

### 4.6. Redis

Redis входит в инфраструктуру (`docker-compose`, `REDIS_URL`, зависимость `redis>=5`) и предназначен для **rate limiting и кэша**. В текущем коде клиент Redis фактически не подключён: rate limit Litestar работает на in-memory store (лимит считается отдельно в каждом процессе/реплике). **При переписывании:** использовать Redis как store для `RateLimitConfig` Litestar (общий лимит на все реплики) и, при необходимости, как кэш (например, дерево департаментов, лидерборд, справочник планов).

### 4.7. Реестр событий

| Домен | События |
|---|---|
| Организация / workspace | `organization.created`, `workspace.created`, `workspace.member_added`, `workspace.member_updated`, `workspace.deleted`, `workspace.invited` |
| Пользователи | `user.invited`, `user.activated`, `user.updated`, `user.deleted`, `user.department_changed`, `user.role_assigned`, `user.role_revoked` |
| CSV | `csv_import.started`, `csv_import.completed` |
| Департаменты | `department.created`, `department.updated` (rename/restore), `department.moved`, `department.archived`, `department.deleted` |
| Курсы | `course.created`, `course.updated`, `course.deleted`, `course.assigned` |
| Уроки | `lesson.created`, `lesson.updated` (метаданные, добавление/удаление блока), `lesson.deleted`, `lesson.published`, `lesson.image_uploaded`, `lesson.video_uploaded`, `lesson.block_order_changed`, `lesson.review_submitted` |
| Назначения / прохождение | `assignment.created`, `assignment.revoked`, `attempt.started`, `attempt.answer_submitted`, `attempt.completed`, `achievement.earned` |
| Прочее | `notification.requested` (создан EmailTask), `notification_template.updated`, `audit.action_recorded` (на каждую запись аудита), `subscription.viewed` |

(События `ai.*` и `calendar.*` из текущего реестра не переносим.)

**Правила in-app уведомлений** (`event_type` → тип уведомления, получатели):

| Событие | type | Получатели | Заголовок / текст |
|---|---|---|---|
| `assignment.created` | `lesson_assigned` | `payload.employee_id` (активный, своей орг) | «Назначен новый урок» / «Вам назначен урок «{lesson_title}»» |
| `assignment.revoked` | `lesson_unassigned` | `payload.employee_id` | «Назначение отменено» |
| `attempt.completed` | `lesson_completed` | `actor_id` | «Урок пройден» / ««{lesson_title}» — оценка: {score_percent}%» |
| `achievement.earned` | `achievement_earned` | `payload.employee_id` | «Новое достижение!» / «Получено достижение «{level_title}»» |
| `user.activated` | `account_activated` | `actor_id` | «Аккаунт активирован» |
| `user.department_changed` | `department_changed` | `payload.employee_id` | «Смена отдела» |
| `user.role_assigned` | `role_granted` | `payload.employee_id` | «Назначена роль» |
| `lesson.review_submitted` | `lesson_reviewed` | все активные admin орг | «Новый отзыв на урок» / «…оценку {rating}/5» |
| `csv_import.completed` | `import_finished` | admin | «Создано: …, пропущено: …, ошибок: …» |
| `user.invited` | `employee_invited` | admin | «Сотрудник приглашён» |
| `lesson.published` | `lesson_published` | admin | «…новая версия урока (v{version_number})» |
| `course.created` | `course_created` | admin | «Создан курс» |
| `department.moved` | `department_moved` | admin | «Структура департаментов обновлена» |
| `user.deleted` | `employee_deleted` | admin | «Сотрудник удалён» |

`{lesson_title}`/`{course_title}` консьюмер дочитывает из БД по `payload.lesson_id`/`course_id`; в `notification.data` кладутся использованные поля.

**Начисление достижений:** на `attempt.completed` консьюмер пересчитывает прогресс достижений сотрудника (§9.6), для каждого достигнутого уровня делает `INSERT … ON CONFLICT DO NOTHING` в `achievement_awards` (id = uuid5 от `org:employee:achievement:level`), и для впервые вставленных пишет аудит `achievement.earned` и событие `achievement.earned` (которое уже породит in-app уведомление).

### 4.8. Email-пайплайн

1. Сервис вызывает `enqueue_email(recipient, template, payload, organization_id)` → строка `email_tasks` (`pending`) + событие `notification.requested`.
2. Для `onboarding_invite` и `assignment_created` применяется кастомный шаблон организации (§7.17): если он выключен (`enabled=false`) — задача сразу `suppressed`, письмо не шлётся; иначе в payload сохраняется снапшот шаблона (subject/text/html + значения + версия).
3. Отправка: Kafka-триггер (`notifications_consumer_loop`) либо поллер. Сырой онбординг-токен хранится в payload только **зашифрованным** (Fernet, ключ = SHA-256 от `JWT_SECRET`) и расшифровывается в момент отправки.
4. Шаблоны: `onboarding_invite` (ссылка активации, TTL), `assignment_created`, `course_assigned`, `workspace_invite`. Тема письма валидируется на отсутствие `\r\n`; HTML-версия рендерится с HTML-экранированием значений.

---

## 5. Общие соглашения API

### 5.1. Базовое

- Префикс: `/api/v1`. JSON, UUID-идентификаторы, даты — ISO-8601 с таймзоной.
- **Пагинация** (offset): `limit` (1..100, по умолчанию 20; где-то 50), `offset` (≥0). Ответ: `{ "items": [...], "total": N, "limit": L, "offset": O }`. Сортировка всегда стабильная (`created_at, id` или аналог).
- Аудит-лог — cursor-пагинация (§7.18).
- `DELETE` и `POST …/read` без тела отвечают `204` (Litestar по умолчанию), `POST`-создание — `201`.

### 5.2. Аутентификация

- `Authorization: Bearer <access_token>`.
- Access-токен (HS256, TTL `JWT_ACCESS_TOKEN_EXPIRE_MINUTES`=60): `sub` = `organization_id`, extras: `user_id`, `token_type="access"`, `role_code`, `email`.
- Refresh-токен (TTL `JWT_REFRESH_TOKEN_EXPIRE_DAYS`=14): `sub` = `organization_id`, extras: `user_id`, `token_type="refresh"`. Refresh нельзя использовать как access и наоборот.
- **Каждый запрос перечитывает пользователя из БД:** пользователь должен существовать, принадлежать `organization_id` из токена и иметь `status=active` — иначе `401`. Роль для проверок берётся из БД, не из токена.
- Без токена доступны: `/auth/register`, `/auth/login`, `/auth/activate`, `/auth/refresh`, `/auth/organization` (должен быть публичным — см. §12), `/plans`, `/health`, `/version`, `/schema*`, статика PWA.

### 5.3. Роли и права (RBAC + ABAC)

У пользователя есть **основная роль** `users.role_code` (`admin` или `employee`; при регистрации — `admin`, при приглашении — `employee`) и произвольное число **делегированных ролей** `user_role_assignments` (`role_code`, опционально `department_id` и/или `workspace_id`, плюс доп. `permissions`).

Базовые права ролей:

| Роль | Права |
|---|---|
| `admin` | `*` (всё в своей организации) |
| `employee` | `profile:read:self`, `assignments:read:self`, `lessons:take` |
| `methodist` | `lessons:manage`, `courses:manage`, `courses:read` (+ можно выдать `lessons:publish`, `notification_templates:manage`) |
| `department_manager` | `employees:read:department`, `assignments:read:department`, `analytics:read:department`, `audit:read:department` (+ можно выдать `assignments:create:department`) |
| `observer` | `courses:read`, `assignments:read`, `analytics:read` |

`check_permission(user, permission, department_id?, workspace_id?)`:

1. `admin` — всегда разрешено.
2. Если основная роль `employee`/`methodist` и право входит в её базовые права, а scope не запрошен — разрешено.
3. Иначе перебираются гранты: право должно быть в `grant.permissions ∪ базовые права grant.role_code`;
   - грант с `workspace_id` подходит только для того же `workspace_id`, и организация пользователя должна быть членом workspace с `can_read`;
   - грант без `department_id` подходит, только если `department_id` не запрошен;
   - грант с `department_id` подходит, если запрошенный департамент лежит в его поддереве (`target.path` начинается с `scope.path`).
4. Иначе `403 FORBIDDEN`.

`effective_roles(user)` = основная роль ∪ роли грантов (кроме `admin`).

### 5.4. Tenant isolation и workspaces

- Всё фильтруется по `organization_id` текущего пользователя. Чужой/несуществующий объект → `404 NOT_FOUND` с одинаковым текстом.
- Курсы и уроки могут принадлежать workspace. Доступ к workspace (`get_workspace_access(permission)`): организация — владелец, либо член `workspace_members` с флагом `can_read` / `can_write` / `can_assign`. Нет доступа → `404 Workspace not found`.
- Курс/урок чужой организации виден, если он в workspace, где у нас есть `can_read`; создавать урок в чужом курсе/workspace — нужно `can_write`; назначать — `can_assign`.

### 5.5. Формат ошибок (RFC 7807-подобный)

```json
{
  "type": "https://api.edtech.local/errors/not_found",
  "title": "Resource not found",
  "status": 404,
  "code": "NOT_FOUND",
  "detail": "Lesson not found",
  "request_id": "uuid",
  "errors": [ { "field": "lesson_id", "code": "LESSON_NOT_PUBLISHED" } ]
}
```

`errors` присутствует только если не пуст. Внутренние ошибки → `500 INTERNAL_ERROR` без деталей.

| HTTP | code | Когда |
|---|---|---|
| 401 | `AUTHENTICATION_ERROR` | нет/плохой токен, неактивный пользователь, неверные креды |
| 403 | `FORBIDDEN` | недостаточно прав |
| 404 | `NOT_FOUND`, `DEPARTMENT_NOT_FOUND` | объекта нет или он чужой |
| 409 | `CONFLICT` | конфликт состояния (дубль, устаревшая версия, порядок ответов…) |
| 409 | `DEPARTMENT_LIMIT_REACHED`, `DEPARTMENT_CYCLE`, `DEPARTMENT_NOT_EMPTY`, `PARENT_ARCHIVED`, `DEPARTMENT_ARCHIVED`, `DEPARTMENT_NAME_EXISTS` | правила дерева |
| 413 | `TREE_TOO_LARGE` | `/departments/tree` больше лимита |
| 422 | `VALIDATION_ERROR` | валидация (в т.ч. ошибки Pydantic/Litestar) |
| 422 | `DEPARTMENT_DEPTH_EXCEEDED` | глубина дерева |
| 426 | `CLIENT_OUTDATED` | устаревший веб-клиент (+ поле `min_client_version`) |
| 429 | `RATE_LIMITED` | rate limit |

Полевые коды в `errors[].code` (неполный список): `FILE_REQUIRED`, `FILE_TOO_LARGE`, `EMPTY_FILE`, `UNSUPPORTED_IMAGE_FORMAT`, `INVALID_HEADERS`, `TOO_MANY_ROWS`, `REQUIRED_FIELD_MISSING`, `INVALID_EMAIL`, `DUPLICATE_IN_FILE`, `DUPLICATE_EXISTING_USER`, `DEPARTMENT_PATH_INVALID`, `UNSAFE_URL`, `PROVIDER_NOT_ALLOWED`, `INVALID_ASSET_ID`, `INVALID_OPTIONS`, `INVALID_CORRECT_KEY(S)`, `INVALID_MATCHING_ITEMS`, `INVALID_CORRECT_PAIRS`, `UNSUPPORTED_BLOCK_TYPE`, `INVALID_BLOCK_ORDER`, `EMPTY_LESSON`, `ACTIVE_ASSIGNMENTS`, `LESSON_NOT_PUBLISHED`, `NO_PUBLISHED_LESSONS`, `EMPLOYEE_NOT_FOUND`, `EMPLOYEE_NOT_ACTIVE`, `NO_ACTIVE_EMPLOYEES`, `TOO_MANY_EMPLOYEES`, `ASSIGNMENT_COMPLETED`, `INVALID_OPTION_KEY(S)`, `INVALID_PAIRS`, `DUPLICATE_PAIR_ITEMS`, `LESSON_NOT_COMPLETED`, `INVALID_RATING`, `ROLE_NOT_ASSIGNABLE`, `SCOPE_REQUIRED`, `INVALID_ROLE_SCOPE`, `UNKNOWN_PERMISSION`, `INVALID_TEMPLATE_VARIABLES`, `UNSAFE_HTML`, `INVALID_CURSOR`.

### 5.6. Аудит

`record_action(organization_id, actor_id, action, target_type, target_id, changes?, workspace_id?, department_id?, actor_type="user"|"system", metadata?)` — пишет `audit_records` в транзакции запроса + событие `audit.action_recorded`. В `changes` сохраняется только allowlist ключей: `status, role_code, department_id, name, parent_id, version, enabled, title`. `department_scope_ids` (JSONB-массив, GIN-индекс) = все департаменты, затронутые действием (target-департамент, `department_id`, before/after из `changes.department_id`/`parent_id`) — по нему фильтрует аудит для `department_manager`. `request_id` — из middleware.

---

## 6. Доменная модель (PostgreSQL)

Все таблицы: `id uuid PK`, большинство — `created_at`, `updated_at`.

| Таблица | Ключевые поля и ограничения |
|---|---|
| `organizations` | `name`, `slug` (unique, ≤64), `status` ∈ {active, suspended} |
| `workspaces` | `kind` ∈ {organization, cross_organization}, `name`, `owner_organization_id`, `status` ∈ {active, archived}; unique `(owner_organization_id, name)` |
| `workspace_members` | `workspace_id`, `organization_id`, `can_read`, `can_write`, `can_assign`; unique `(workspace_id, organization_id)` |
| `workspace_invitations` | `workspace_id`, `email`, `invited_by`, `token` (unique), `status` ∈ {pending, accepted, expired} |
| `plans` | `code` (unique: free/starter/team), `name`, `max_employees` (25/100/500), `price_monthly_usd` (0/29/99), `is_active` |
| `subscriptions` | `organization_id` (одна на орг), `plan_code`, `status` ∈ {active, past_due, cancelled}, `started_at`, `expires_at` |
| `roles` | `code` (unique): admin, employee, methodist, department_manager, observer |
| `users` | `organization_id`, `email` (lowercase, unique per org), `first_name`, `last_name`, `position`, `department_id` (nullable), `password_hash` (nullable), `status` ∈ {pending, active, blocked}, `role_code` |
| `user_role_assignments` | `organization_id`, `user_id`, `role_code` (FK roles), `department_id?`, `workspace_id?`, `permissions` (JSON list); unique `(user_id, role_code, coalesce(department_id), coalesce(workspace_id))` |
| `onboarding_tokens` | `user_id`, `token_hash` (SHA-256, unique), `expires_at` (TTL 72ч), `used_at` |
| `csv_import_jobs` | `organization_id`, `created_by`, `filename`, `content` (bytea), `status` ∈ {pending, processing, completed, completed_with_errors, failed}, `total_rows`, `created_rows`, `skipped_rows`, `error_rows`, `error_summary` |
| `csv_import_errors` | `job_id`, `row_number` (0 = ошибка файла), `field`, `error_code`, `error_message` |
| `departments` | `organization_id`, `parent_id` (FK self, RESTRICT), `name`, `path` (materialized path ID: `/{root}/…/{self}/`), `depth`, `status` ∈ {active, archived}; имя уникально среди siblings |
| `courses` | `organization_id`, `workspace_id?`, `title`, `description`, `created_by` |
| `lessons` | `organization_id`, `workspace_id?`, `course_id?` (урок может быть без курса), `title`, `description`, `duration_seconds?`, `retry_on_incorrect`, `tags` (lowercase), `status` ∈ {draft, published, archived}, `current_version_id`, `created_by` |
| `lesson_versions` | `lesson_id`, `version_number` (unique per lesson), `draft_revision` (счётчик правок draft), `status` ∈ {draft, published, archived} (максимум один published на урок — partial unique index), `title`, `description`, `duration_seconds`, `retry_on_incorrect` (снапшот), `published_at` |
| `blocks` | `lesson_version_id`, `type` (enum, §8), `position` (unique per version), `payload` (JSONB) |
| `assets` | `organization_id`, `storage_key` (unique), `mime_type`, `size_bytes`, `checksum` (SHA-256), `uploaded_by` |
| `assignments` | `organization_id`, `employee_id`, `lesson_id`, `lesson_version_id`, `assigned_by`, `due_at?`, `is_required`, `status` ∈ {assigned, in_progress, completed, expired, revoked}; unique `(employee_id, lesson_id, lesson_version_id)` |
| `attempts` | `assignment_id`, `employee_id`, `lesson_version_id`, `status` ∈ {in_progress, completed, abandoned}, `progress_percent`, `score_percent?`, `started_at`, `completed_at`; не больше одной `in_progress` на assignment (partial unique index) |
| `attempt_answers` | `attempt_id`, `block_id`, `answer_payload` (JSON), `is_correct?`, `answered_at`, `idempotency_key`; unique `(attempt_id, block_id)` и `(attempt_id, idempotency_key)` |
| `lesson_reviews` | `organization_id`, `lesson_id`, `lesson_version_id`, `employee_id`, `rating` 1..5 (CHECK), `comment`; unique `(lesson_id, employee_id)` |
| `achievement_awards` | `organization_id`, `employee_id`, `achievement_id`, `level`; unique `(employee_id, achievement_id, level)` (по сути per org) |
| `notifications` | `organization_id`, `user_id`, `type`, `title`, `body`, `data` (JSONB), `event_id`, `read_at`; unique `(event_id, user_id)`, индекс `(user_id, read_at)` |
| `notification_templates` | `organization_id`, `template_key`, `subject_template`, `body_text_template`, `body_html_template?`, `enabled`, `version`, `updated_by`; unique `(organization_id, template_key)` |
| `email_tasks` | `organization_id?`, `recipient_email`, `template`, `payload` (JSONB), `status` (pending/sent/failed/suppressed), `attempts`, `last_error`, `sent_at` |
| `audit_records` | см. §5.6; индексы `(organization_id, occurred_at, id)`, `(organization_id, department_id, occurred_at)`, GIN по `department_scope_ids` |
| `outbox_events` | см. §4.1 |

---

## 7. API — все эндпоинты

Ниже пути указаны относительно `/api/v1`. «Доступ» — кто может вызвать (сверх аутентификации).

### Самоудаление аккаунта

`DELETE /me` с действующим access-токеном и JSON `{"password": "текущий пароль"}` удаляет
аккаунт вызывающего пользователя. Неверный пароль возвращает `401`. После ответа `204`
старые access- и refresh-токены больше не действуют, а email можно зарегистрировать снова.

Связанные строки PostgreSQL удаляются в той же транзакции. Воркер повторяет очистку
аналитики ClickHouse, потоков запусков в Redis и файлов личных диалогов ИИ до успеха.
Общие материалы организации сохраняются. Уже опубликованные сообщения Kafka остаются
до истечения срока хранения топика. При их повторном чтении записи с UUID удалённого
пользователя пропускаются при загрузке в ClickHouse.

### 7.0. Сводная таблица

| # | Метод и путь | Доступ | Назначение |
|---|---|---|---|
| 1 | `GET /health` | публично | liveness |
| 2 | `GET /version` | публично | версия сборки и совместимость клиента |
| 3 | `GET /plans` | публично | список тарифов |
| 4 | `POST /auth/register` | публично | регистрация организации + админа |
| 5 | `POST /auth/login` | публично | вход (email + slug + пароль) |
| 6 | `POST /auth/activate` | публично | активация сотрудника по онбординг-токену |
| 7 | `POST /auth/organization` | публично | slug организации по онбординг-токену |
| 8 | `POST /auth/refresh` | публично | обновление пары токенов |
| 9 | `GET /me` | любой | свой профиль, роли и права |
| 10 | `PATCH /me` | любой | правка своего профиля |
| 11 | `GET /me/reviews` | любой | свои отзывы |
| 12 | `GET /employees` | admin / `employees:read:department` | список сотрудников |
| 13 | `POST /employees` | admin | пригласить сотрудника |
| 14 | `GET /employees/{id}` | admin / `employees:read:department` | сотрудник |
| 15 | `PATCH /employees/{id}` | admin | изменить сотрудника |
| 16 | `DELETE /employees/{id}` | admin | удалить сотрудника |
| 17 | `POST /employees/imports` | admin | CSV-импорт (multipart) |
| 18 | `GET /employees/imports/{job_id}` | admin | статус импорта и ошибки |
| 19 | `GET /employees/{id}/roles` | admin | делегированные роли |
| 20 | `POST /employees/{id}/roles` | admin | выдать роль |
| 21 | `DELETE /employees/{id}/roles/{role_code}` | admin | отозвать роль |
| 22 | `GET /departments` | admin | плоский список |
| 23 | `GET /departments/tree` | admin | всё дерево |
| 24 | `POST /departments` | admin | создать |
| 25 | `GET /departments/{id}` | admin | один узел |
| 26 | `PATCH /departments/{id}` | admin | переименовать |
| 27 | `POST /departments/{id}/move` | admin | переместить поддерево |
| 28 | `POST /departments/{id}/archive` | admin | архивировать |
| 29 | `POST /departments/{id}/restore` | admin | восстановить |
| 30 | `DELETE /departments/{id}` | admin | удалить пустой лист |
| 31 | `GET /departments/{id}/employees` | admin | сотрудники поддерева |
| 32 | `GET /departments/{id}/subtree` | admin | плоское поддерево |
| 33 | `GET /workspaces` | admin | доступные workspace'ы |
| 34 | `POST /workspaces` | admin | создать |
| 35 | `DELETE /workspaces/{id}` | admin (владелец) | удалить |
| 36 | `GET /workspaces/{id}/members` | admin | участники |
| 37 | `POST /workspaces/{id}/members` | admin (владелец) | добавить/обновить организацию-участника |
| 38 | `POST /workspaces/{id}/invite` | admin | пригласить организацию по email |
| 39 | `GET /catalog` | любой | каталог курсов в workspace'ах |
| 40 | `GET /courses` | admin / methodist / `courses:read` | список курсов |
| 41 | `POST /courses` | admin / `courses:manage` | создать курс |
| 42 | `PATCH /courses/{id}` | admin / `courses:manage` | изменить курс |
| 43 | `DELETE /courses/{id}` | admin | удалить пустой курс |
| 44 | `GET /lessons` | зависит от роли | список уроков |
| 45 | `POST /lessons` | `lessons:manage` | создать урок |
| 46 | `GET /lessons/{id}` | зависит от роли | урок |
| 47 | `PATCH /lessons/{id}` | `lessons:manage` | изменить метаданные |
| 48 | `DELETE /lessons/{id}` | `lessons:manage` | удалить |
| 49 | `POST /lessons/{id}/blocks` | `lessons:manage` | добавить блок в draft |
| 50 | `PATCH /lessons/{id}/blocks/order` | `lessons:manage` | переупорядочить блоки |
| 51 | `DELETE /lessons/{id}/blocks/{block_id}` | `lessons:manage` | удалить блок из draft |
| 52 | `POST /lessons/{id}/images` | `lessons:manage` | загрузить картинку (multipart) |
| 53 | `GET /lessons/images/{asset_id}` | по доступу к уроку | получить картинку |
| 53a | `POST /lessons/{id}/videos` | `lessons:manage` | загрузить видео MP4/WebM (multipart) |
| 53b | `GET /lessons/videos/{asset_id}/playback` | по доступу к уроку | короткоживущий URL стрима |
| 53c | `GET /lessons/videos/{asset_id}/stream?token=` | токен из playback | байты видео, HTTP Range |
| 54 | `POST /lessons/{id}/publish` | `lessons:publish` | опубликовать draft |
| 55 | `GET /lessons/{id}/versions` | admin / methodist / `lessons:manage` | список версий |
| 56 | `GET /lessons/{id}/versions/{n}` | зависит от роли | версия с блоками |
| 57 | `POST /lessons/{id}/review` | прошедший урок | оставить/обновить отзыв |
| 58 | `GET /lessons/{id}/reviews` | любой (published) | отзывы без авторов |
| 59 | `GET /lessons/{id}/reviews/summary` | любой (published) | средняя оценка и распределение |
| 60 | `GET /assignments` | зависит от роли | список назначений |
| 61 | `POST /assignments` | admin / `assignments:create:department` | назначить урок/курс |
| 62 | `GET /assignments/{id}` | admin / владелец | назначение |
| 63 | `POST /assignments/{id}/revoke` | admin | отозвать |
| 64 | `POST /assignments/{id}/attempts` | владелец / admin | начать/продолжить попытку |
| 65 | `GET /attempts/{id}/next-block` | владелец / admin | следующий блок |
| 66 | `POST /attempts/{id}/answers` | владелец / admin | ответить на блок |
| 67 | `POST /attempts/{id}/complete` | владелец / admin | завершить попытку |
| 68 | `GET /attempts/{id}/review` | владелец / admin | разбор завершённой попытки |
| 69 | `GET /dashboard/employee` | любой | свои назначения с прогрессом |
| 70 | `GET /dashboard/admin` | admin | сводка организации |
| 71 | `GET /analytics/lessons/{id}` | admin | метрики урока |
| 72 | `GET /analytics/departments` | admin / `analytics:read:department` | rollup по департаментам |
| 73 | `GET /analytics/departments/{id}` | admin / `analytics:read:department` | rollup поддерева |
| 74 | `GET /analytics/employees/export` | admin | CSV-отчёт |
| 75 | `GET /leaderboard` | admin / employee | рейтинг сотрудников |
| 76 | `GET /achievements/me` | любой | свои достижения |
| 77 | `GET /subscription` | admin | текущая подписка |
| 78 | `GET /notification-templates` | `notification_templates:manage` | список шаблонов |
| 79 | `GET /notification-templates/{key}` | то же | шаблон |
| 80 | `PUT /notification-templates/{key}` | то же | сохранить шаблон |
| 81 | `POST /notification-templates/{key}/preview` | то же | предпросмотр |
| 82 | `GET /audit-log` | admin / `audit:read:department` | журнал аудита |
| 83 | `GET /notifications` | любой | свои in-app уведомления |
| 84 | `GET /notifications/unread-count` | любой | счётчик непрочитанных |
| 85 | `POST /notifications/{id}/read` | любой | отметить прочитанным |
| 86 | `POST /notifications/read-all` | любой | отметить все |
| 87 | `GET /offline/lessons` | любой | манифест офлайн-уроков |
| 88 | `GET /offline/lessons/{assignment_id}` | владелец | офлайн-пакет урока |
| — | `GET/HEAD /`, `/{path}` | публично | раздача PWA (если задан `STATIC_DIR`) |

---

### 7.1. Служебные

**`GET /health`** → `{"status":"ok"}`. Без редиректа на HTTPS и без проверки версии клиента.

**`GET /version`** → `{"app_version": "dev", "api_version": "v1", "min_client_version": "1.4.0"|null, "server_time": "ISO"}`.

**`GET /plans`** → `[{"code","name","max_employees","price_monthly_usd"}]` — активные планы по возрастанию цены.

### 7.2. Auth

**`POST /auth/register`**
Тело: `organization_name` (2..255), `admin_email`, `admin_password` (≥8, буквы и цифры), `admin_first_name`, `admin_last_name` (1..128).
Логика (одна транзакция): сидирует роли и планы (идемпотентно); `409`, если уже есть пользователь-admin с этим email; slug = slugify(name) (`[^a-z0-9]+` → `-`), при занятости `-2`, `-3`…; создаёт организацию, workspace `kind=organization` (`"{name} workspace"`) + членство с полными правами, админа (`active`, `role_code=admin`), подписку `free/active`. Аудит `organization.created`, событие `organization.created`.
Ответ `201`: `{"organization": {"id","name","slug"}, "access_token", "refresh_token", "token_type": "bearer"}`.

**`POST /auth/login`**
Тело: `email`, `password`, `organization_slug`. Ищет орг по slug, пользователя по `(org, email)`. Всегда выполняет проверку Argon2 (для несуществующих — с фиктивным хэшем), чтобы время ответа не выдавало существование. Нет орг / орг не `active` / нет юзера / неверный пароль → `401 Invalid credentials`; пользователь не `active` → `401 Account is not active`.
Ответ: `TokenPair {access_token, refresh_token, token_type}`.

**`POST /auth/activate`**
Тело: `token` (сырой онбординг-токен из письма), `password` (правила как при регистрации). Ищет `onboarding_tokens` по SHA-256. Возвращает `404 Activation token is invalid or expired`, если токен отсутствует, использован или истёк, пользователь заблокирован или уже задал пароль. Помечает токен `used_at`, задаёт пароль и переводит ранее приглашённых пользователей из `pending` в `active`. Аудит + событие `user.activated`. Ответ: `TokenPair` (сразу логинит).

**`POST /auth/organization`**
Тело: `{token}`. Проверяет токен и пользователя так же, как `/auth/activate`, и возвращает `{"organization_slug": "acme"}` для экрана установки пароля.

**`POST /auth/refresh`**
Тело: `{refresh_token}`. Декодирует (только `token_type=refresh`), пользователь должен существовать, быть `active` и принадлежать орг из `sub`. Ответ: новая `TokenPair`. (Ротации/отзыва refresh-токенов нет.)

### 7.3. Me

`UserResponse`: `{id, email, first_name, last_name, position, status, role_code, department_id, department_path}` — `department_path` вычисляется на лету как человекочитаемый путь имён (`"HQ/Engineering"`).

`MeResponse` = `UserResponse` + доступ текущего пользователя, по которому клиент строит меню:

- `roles` — все действующие роли по алфавиту: основная (`role_code`) и выданные, например `["department_manager", "employee"]`.
- `permissions` — права основной роли без области: у администратора `["*"]`, у сотрудника `["assignments:read:self", "lessons:take", "profile:read:self"]`.
- `grants` — выданные роли, которые сейчас действуют: `{role_code, department_id, department_path, workspace_id, workspace_name, permissions}`. `permissions` — базовые права роли плюс дополнительные, по алфавиту. `department_path` — человекочитаемый путь отдела, `workspace_name` — название пространства. Роль на пространство, к которому организация потеряла доступ, и роль на удалённый отдел в список не попадают — так же, как не действуют при проверке прав. Порядок: по `role_code`, затем по отделу и пространству.

Чужие выданные роли по-прежнему видит только администратор (`GET /employees/{id}/roles`); в `UserResponse` сотрудников этих полей нет.

- **`GET /me`** → `MeResponse` текущего пользователя.
- **`PATCH /me`** — тело (все опциональны): `first_name`, `last_name` (1..128), `position` (≤128). Меняет только переданные не-null поля; если что-то изменилось — событие `user.updated` `{fields:[…]}`. Ответ `MeResponse`.
- **`GET /me/reviews?limit&offset`** → пагинированный список своих отзывов `{id, lesson_id, lesson_title, rating, comment, created_at, updated_at}` (новые первыми).

### 7.4. Сотрудники

**`GET /employees?limit&offset&department_id`**
admin — все сотрудники организации (опционально поддерево `department_id`). Не-admin — `department_id` обязателен (`403` без него) и нужно право `employees:read:department` на этот департамент. С `department_id` — все пользователи, чей департамент в поддереве (`path LIKE prefix%`). Порядок `created_at, id`. Ответ: `PaginatedUsers`.

**`POST /employees`** (admin)
Тело: `email`, `first_name`, `last_name`, `position?`, `department_id?` (канонично) или `department?` (legacy-путь строкой `"HQ/Engineering"`, ≤2559 символов).
Логика: email → lowercase; дубль в орг → `409`. `department_id` должен быть своим и `active` (`409 DEPARTMENT_ARCHIVED`). Строковый путь резолвится по дереву с авто-созданием недостающих узлов (если `CSV_AUTO_CREATE_DEPARTMENTS`). Создаёт пользователя `status=active`, `role_code=employee`, без пароля. Выпускает онбординг-токен (`secrets.token_urlsafe(32)`, хранится SHA-256, TTL `ONBOARDING_TOKEN_TTL_HOURS`=72) и ставит в очередь письмо `onboarding_invite` со ссылкой для установки пароля. Аудит + событие `user.invited` `{email}`. Ответ `201 UserResponse`.

**`GET /employees/{id}`** — admin; иначе право `employees:read:department` на департамент сотрудника. Ответ `UserResponse`.

**`PATCH /employees/{id}`** (admin)
Тело (все опциональны): `first_name`, `last_name`, `position`, `status` ∈ {pending, active, blocked}, `department_id`. Семантика `department_id`: ключ присутствует со значением `null` → отвязать; отсутствует → не трогать; uuid → привязать (департамент должен быть `active`). События: `user.updated` `{fields}` (если что-то изменилось) и `user.department_changed` `{old_department_id, new_department_id}` при смене отдела. Аудит `user.updated`.

**`DELETE /employees/{id}`** (admin) — жёсткое удаление пользователя (каскадно его назначения/попытки). Аудит + событие `user.deleted`. `204`.

**`POST /employees/imports`** (admin) — `multipart/form-data`, поле `file`.
Проверки на входе: файла нет → `422 FILE_REQUIRED`; больше `CSV_MAX_FILE_SIZE_BYTES` (5 МБ) → `422 FILE_TOO_LARGE`. Создаёт `csv_import_jobs` (`pending`, содержимое файла в БД), аудит + событие `csv_import.started`. Ответ `201`: `{id, status, total_rows, created_rows, skipped_rows, error_rows}`. Обработка — асинхронно воркером:
- UTF-8 (BOM допустим), заголовки ровно `email, first_name, last_name, position, department` (в любом порядке), не больше `CSV_MAX_ROWS` (10 000) строк. Нарушение → job `failed`, ошибка с `row_number=0`, `error_code=FILE_INVALID`.
- Построчно: обязательные `email, first_name, last_name` (`REQUIRED_FIELD_MISSING`), email содержит `@` (`INVALID_EMAIL`), дубль в файле (`DUPLICATE_IN_FILE`), синтаксис пути департамента (`DEPARTMENT_PATH_INVALID`/`DEPARTMENT_DEPTH_EXCEEDED`).
- Уже существующий email → строка пропущена с `DUPLICATE_EXISTING_USER`. Ошибки резолва департамента (`DEPARTMENT_NOT_FOUND`, `…LIMIT_REACHED`, `…DEPTH_EXCEEDED`, `…PATH_INVALID`) — ошибка строки, а не всего job.
- Валидные строки → тот же `invite_employee` (письма, события).
- Итог: `completed` или `completed_with_errors`; аудит (`actor_type=system`) и событие `csv_import.completed`. Повторная обработка идемпотентна (существующие — skip; при перезапуске «зависшего» job старые ошибки очищаются).

**`GET /employees/imports/{job_id}`** (admin) → `{id, status, total_rows, created_rows, skipped_rows, error_rows, errors: [{row_number, field, error_code, error_message}]}` (ошибки по `row_number`).

### 7.5. Делегированные роли сотрудника (admin)

**`GET /employees/{id}/roles`** → `[{role_code, department_id, workspace_id, permissions}]`.

**`POST /employees/{id}/roles`** — тело `{role_code, department_id?, workspace_id?, permissions: [] (≤32)}`. Правила:
- `admin` выдать нельзя (`ROLE_NOT_ASSIGNABLE`) — админство только через основную роль;
- `department_manager` требует `department_id` (`SCOPE_REQUIRED`);
- `observer` требует `workspace_id` и не допускает `department_id` (`INVALID_ROLE_SCOPE`);
- `employee` не допускает scope;
- `permissions` ⊆ разрешённых для роли: methodist {`lessons:manage`, `courses:manage`, `lessons:publish`, `notification_templates:manage`}, department_manager {`assignments:create:department`, `employees:read:department`, `assignments:read:department`, `analytics:read:department`, `audit:read:department`}, observer {`courses:read`, `assignments:read`, `analytics:read`}, employee {} (`UNKNOWN_PERMISSION`);
- департамент — свой и `active`; workspace — свой или с членством `can_read`.
Идемпотентно (такая же роль+scope уже есть → вернуть её). При создании: аудит + событие `user.role_assigned`. Ответ — объект роли.

**`DELETE /employees/{id}/roles/{role_code}?department_id&workspace_id`** — удаляет грант с точным совпадением scope (отсутствующий параметр = `NULL`). Нет такого → `404`. Аудит + событие `user.role_revoked`. `204`.

### 7.6. Департаменты (все — admin)

`DepartmentResponse`: `{id, organization_id, parent_id, name, path, depth, status, direct_employees, subtree_employees, children_count, created_at, updated_at}`.

Инварианты: adjacency list (`parent_id`) — источник истины, `path` (`/{root_id}/…/{id}/`) и `depth` — производные. Все структурные мутации (create/move/restore/delete) сериализуются per-tenant через `pg_advisory_xact_lock(hashtextextended(org_id))`. Лимиты: глубина ≤ `DEPARTMENTS_MAX_DEPTH` (10), узлов на орг ≤ `DEPARTMENTS_MAX_PER_ORG` (500). Имя (1..255, trim) уникально среди siblings. Родитель должен быть `active`.

| Эндпоинт | Описание |
|---|---|
| `GET /departments?limit&offset&parent_id&include_archived=false&search` | Плоский список (по умолчанию только active), фильтр по родителю и подстроке имени; порядок `name, id` |
| `GET /departments/tree` | Всё **активное** дерево одним ответом: `[{department, children:[…]}]`. Активные дети архивного узла поднимаются в корни. Больше лимита → `413 TREE_TOO_LARGE` |
| `POST /departments` | `{name, parent_id?}` → создать. Ошибки: `PARENT_ARCHIVED`, `DEPARTMENT_LIMIT_REACHED`, `DEPARTMENT_DEPTH_EXCEEDED`, `DEPARTMENT_NAME_EXISTS`. Событие `department.created` |
| `GET /departments/{id}` | Узел со счётчиками |
| `PATCH /departments/{id}` | `{name}` → переименовать (проверка уникальности). Событие `department.updated` |
| `POST /departments/{id}/move` | `{new_parent_id: uuid|null}` (null = в корень). Запрет переноса в себя/в своё поддерево (`DEPARTMENT_CYCLE`), новый родитель active, проверка глубины всего поддерева и уникальности имени; массово переписывает `path`/`depth` поддерева. Событие `department.moved` |
| `POST /departments/{id}/archive` | Мягкая деактивация узла (без каскада на детей), идемпотентно. Событие `department.archived` |
| `POST /departments/{id}/restore` | Вернуть в active; родитель должен быть active (`PARENT_ARCHIVED`). Событие `department.updated {fields:["status"]}` |
| `DELETE /departments/{id}` | Только пустой лист: есть дети или привязанные сотрудники → `409 DEPARTMENT_NOT_EMPTY`. Событие `department.deleted`. `204` |
| `GET /departments/{id}/employees?limit&offset` | Сотрудники всего поддерева → `PaginatedUsers` |
| `GET /departments/{id}/subtree?limit&offset&include_archived` | Плоское поддерево (включая сам узел), по `path` |

Резолв строкового пути (`"HQ/Engineering/Backend"`, используется в приглашении и CSV): сегменты 1..255 без пустых и без пробелов по краям, число сегментов ≤ max depth; ищет по имени среди детей; архивный узел на пути → `DEPARTMENT_NOT_FOUND`; недостающие создаёт (если авто-создание включено), иначе `DEPARTMENT_NOT_FOUND`.

### 7.7. Workspaces (все — admin)

`WorkspaceResponse`: `{id, kind, name, owner_organization_id, status}`. `WorkspaceMemberResponse`: `{id, workspace_id, organization_id, organization_name, can_read, can_write, can_assign}`.

- **`GET /workspaces`** — свои (owner) + где организация член с `can_read`.
- **`POST /workspaces`** — `{name (1..255), kind = "cross_organization" | "organization"}`. Владелец — текущая орг, она же член со всеми правами. Аудит + `workspace.created`.
- **`DELETE /workspaces/{id}`** — только владелец, иначе `404`. Аудит + `workspace.deleted`. `204`.
- **`GET /workspaces/{id}/members`** — нужен read-доступ к workspace.
- **`POST /workspaces/{id}/members`** — `{organization_id, can_read=true, can_write=false, can_assign=false}`. Только владелец. Upsert: новый участник → `workspace.member_added`, существующий → права перезаписываются, `workspace.member_updated`.
- **`POST /workspaces/{id}/invite`** — `{email, organization_slug?}`. Создаёт `workspace_invitations` (`pending`, случайный token), шлёт письмо `workspace_invite` со ссылкой принятия (TTL 72ч), событие `workspace.invited`. Ответ `{id, workspace_id, email, invited_by, token, status}`. (Эндпоинта принятия приглашения сейчас нет — см. §12.)

### 7.8. Каталог

**`GET /catalog?workspace_id&title&limit=20&offset=0`** — курсы, прикреплённые к какому-либо workspace (`workspace_id IS NOT NULL`), фильтр по workspace и подстроке названия (ILIKE). Ответ `PaginatedCourses`. (Сейчас без фильтра по доступу — см. §12; при переписывании ограничить workspace'ами, видимыми организации.)

### 7.9. Курсы

`CourseResponse`: `{id, organization_id, workspace_id, title, description, created_at, updated_at}`.

- **`GET /courses?limit&offset`** — admin: свои + из доступных workspace'ов. methodist (основная роль или грант): то же. Остальным нужен грант с `courses:read`: грант без workspace → только курсы своей орг; гранты с workspace → курсы этих workspace'ов. Нет грантов → `403`.
- **`POST /courses`** — `{title (1..255), description? (≤5000), workspace_id?}`. Не-admin: `courses:manage` в scope `workspace_id`. Workspace требует `can_write`. Аудит + `course.created`.
- **`PATCH /courses/{id}`** — `{title?, description?}`. Не-admin: `courses:manage` на workspace курса; для курса из чужого workspace — `can_write`. Аудит + `course.updated {fields}`.
- **`DELETE /courses/{id}`** (admin) — только курс без уроков (`409` иначе). Аудит + `course.deleted`.

### 7.10. Уроки

`LessonResponse`: `{id, course_id, workspace_id, title, description, status, tags, duration_seconds, retry_on_incorrect, current_version_id}`.

**Модель версий.** При создании урока создаётся версия 1 в статусе `draft`. Любая правка (метаданные, блоки) применяется к текущему draft; если draft'а нет (урок опубликован) — создаётся новая версия `N+1` как копия последней (метаданные + все блоки). Каждая правка draft увеличивает `draft_revision` (оптимистическая блокировка для порядка блоков). Публикация замораживает draft. Урок блокируется `SELECT … FOR UPDATE` при создании draft/публикации.

**`GET /lessons?limit&offset`**
- admin/methodist — все уроки организации + из видимых workspace'ов, включая черновики;
- сотрудник (основная роль employee без ролей admin/methodist) — только **опубликованные уроки, которые ему назначены** (distinct);
- остальные — по грантам с `courses:read` (как у курсов), только `published`; нет → `403`.

**`POST /lessons`** — `lessons:manage` (scope `workspace_id`). Тело: `course_id?`, `workspace_id?`, `title` (1..255), `description?` (≤5000), `tags` (≤20, нормализуются в trim+lowercase), `retry_on_incorrect=false`. Если указан курс: свой, или чужой в workspace с `can_write`; `workspace_id` должен совпадать с workspace курса, иначе урок наследует workspace курса. Без курса — standalone-урок (workspace проверяется на `can_write`). Статус `draft` + версия 1. Аудит + `lesson.created`.

**`GET /lessons/{id}`** — сотрудник: должен иметь назначение на урок; прочие не admin/methodist: `courses:read` (published) или `lessons:manage` (draft) на workspace урока. Не-опубликованный урок виден только admin/methodist (иначе `404`).

**`PATCH /lessons/{id}`** — `lessons:manage`. `{title?, description?, tags?, retry_on_incorrect?}`. Пишет в урок и синхронно в draft-версию (создавая её при необходимости). `draft_revision++`, событие `lesson.updated`.

**`DELETE /lessons/{id}`** — `lessons:manage`. Если есть назначения в статусе `assigned`/`in_progress` → `409 ACTIVE_ASSIGNMENTS` (сначала отозвать). Аудит + `lesson.deleted`.

**`POST /lessons/{id}/blocks`** — `lessons:manage`. Тело `{type, payload}` (§8). Payload валидируется и санитизируется, блок добавляется в конец draft (`position = max+1`), `draft_revision++`, аудит `lesson.block_added`, событие `lesson.updated`. Ответ `BlockResponse {id, type, position, payload}`.

**`PATCH /lessons/{id}/blocks/order`** — `lessons:manage`. Тело `{block_ids: [uuid] (≤500), expected_version: int ≥1}`. `expected_version` ≠ текущий `draft_revision` → `409 Draft version is stale`; `block_ids` должен быть перестановкой **всех** блоков draft ровно по одному разу (`INVALID_BLOCK_ORDER`). Позиции переписываются, `draft_revision++`. Аудит + `lesson.block_order_changed {version_number, block_ids}`. Ответ `{blocks: [BlockResponse], version: <новый draft_revision>}`.

**`DELETE /lessons/{id}/blocks/{block_id}`** — `lessons:manage`. Удаляет блок из draft (нет в draft → `404`), `draft_revision++`, аудит `lesson.block_deleted`, событие `lesson.updated`. `204`.

**`POST /lessons/{id}/images`** — `lessons:manage`. `multipart/form-data`, поле `file`. Ограничения: обязателен (`FILE_REQUIRED`), не пуст (`EMPTY_FILE`), ≤ `LESSON_IMAGE_MAX_FILE_SIZE_BYTES` (5 МБ, `FILE_TOO_LARGE`), формат по magic bytes: PNG, JPEG, GIF, WEBP (`UNSUPPORTED_IMAGE_FORMAT`). Файл кладётся в локальное хранилище `LESSON_IMAGE_STORAGE_PATH/<uuid4hex><ext>` (в compose — volume), создаётся `Asset` (mime, size, SHA-256). При ошибке в БД файл удаляется. Событие `lesson.image_uploaded`. Ответ `{id, mime_type, size_bytes, checksum, url: "/api/v1/lessons/images/{id}"}`. Картинку затем используют в блоке `image` через `asset_id`.

**`GET /lessons/images/{asset_id}`** — отдаёт байты. Asset своей организации. admin — любой; остальным — только если asset используется в блоке опубликованной/архивной версии опубликованного урока, и: employee — назначен этот урок; methodist — всегда; прочие — `courses:read` на workspace урока. Иначе `404`. Заголовки: `Cache-Control: private, max-age=31536000, immutable`, `ETag: "<sha256>"`, `If-None-Match` → `304`.

**`POST /lessons/{id}/videos`** — `lessons:manage`. `multipart/form-data`, поле `file`. Ограничения: обязателен (`FILE_REQUIRED`), не пуст (`EMPTY_FILE`), ≤ `LESSON_VIDEO_MAX_FILE_SIZE_BYTES` (1 ГиБ, `FILE_TOO_LARGE`), формат по сигнатуре: MP4 (`ftyp`) или WebM (EBML с doctype `webm`), иначе `UNSUPPORTED_VIDEO_TYPE`. Транскодирования нет: кодек должен воспроизводиться браузером (H.264/AAC, VP9/Opus). Файл пишется чанками в `LESSON_VIDEO_STORAGE_PATH/<uuid4hex><ext>`, создаётся `Asset` (mime, size, SHA-256). Событие `lesson.video_uploaded`. Ответ `{id, mime_type, size_bytes, checksum}`. Видео используют в блоке `video_file` через `asset_id`.

**`GET /lessons/videos/{asset_id}/playback`** — доступ как у `GET /lessons/images/{asset_id}`, но по блокам `video_file`; иначе `404`. Ответ `{url, expires_at}`: `url` = `/api/v1/lessons/videos/{id}/stream?token=…`, токен подписан JWT-секретом, привязан к asset и живёт `LESSON_VIDEO_TICKET_TTL_MINUTES` (240). Нужен потому, что `<video>` не умеет слать `Authorization`.

**`GET /lessons/videos/{asset_id}/stream?token=`** — без `Authorization`, авторизуется токеном (нет / невалиден / истёк / от другого asset → `401`). Один диапазон `Range: bytes=a-b`, `a-`, `-n` → `206` + `Content-Range`; без `Range`, несколько диапазонов или синтаксически неверный → `200` целиком; начало ≥ размера → `416` + `Content-Range: bytes */size`. Всегда `Accept-Ranges: bytes`, `Cache-Control: private, max-age=3600`.

**`POST /lessons/{id}/publish`** — `lessons:publish`. Если draft'а нет и текущая версия уже published — вернуть её (идемпотентно). Иначе: draft должен иметь ≥1 блок (`EMPTY_LESSON`) и непустой title. Предыдущая published-версия → `archived` (flush до публикации новой — partial unique index). Draft → `published`, `published_at=now`, `duration_seconds = lesson.duration_seconds или оценка (§8.3)`. Урок: `status=published`, `current_version_id`, синхронизация title/description/retry_on_incorrect. Аудит + `lesson.published {version_number}`. Ответ `LessonVersionResponse {id, version_number, status, title, published_at, draft_revision, retry_on_incorrect}`.

**`GET /lessons/{id}/versions`** — admin/methodist или `lessons:manage`. Список `LessonVersionResponse` по `version_number`.

**`GET /lessons/{id}/versions/{version_number}`** — сотрудник: только версия, к которой привязано его назначение (в т.ч. архивная). Прочие не admin/methodist: `lessons:manage` (draft) или `courses:read`. Draft виден только admin/methodist. Ответ:
```json
{"id","version_number","draft_revision","status","title","published_at","retry_on_incorrect",
 "blocks":[{"id","type","position","payload"}]}
```
Ключи ответов в `payload` видит только admin; всем остальным они вырезаются (`correct_option_key`, `correct_option_keys`, `correct_pairs`).

**Отзывы:**
- **`POST /lessons/{id}/review`** — `{rating: 1..5, comment?: ≤5000}`. Урок опубликован; у пользователя должна быть завершённая попытка этого урока (`409 LESSON_NOT_COMPLETED`). Upsert: один отзыв на `(lesson, employee)`, повтор обновляет оценку/комментарий и `lesson_version_id` (гонка на уникальном индексе обрабатывается). Пустой комментарий → `null`. Событие `lesson.review_submitted {lesson_id, rating, has_comment}` (без текста и автора). Ответ `{id, rating, comment, created_at, updated_at}`.
- **`GET /lessons/{id}/reviews?limit&offset`** — урок должен быть published (иначе только admin/methodist). **Полуанонимно**: `{id, rating, comment, created_at, updated_at}` — `employee_id` даже не выбирается из БД (DTO с `extra="forbid"`). Новые первыми.
- **`GET /lessons/{id}/reviews/summary`** → `{lesson_id, average_rating (2 знака) | null, total_reviews, distribution: {"1":n,…,"5":n}}`.

### 7.11. Назначения

`AssignmentResponse`: `{id, employee_id, lesson_id, lesson_version_id, due_at, is_required, status}`.

**`GET /assignments?employee_id&department_id&workspace_id&limit&offset`**
- admin — все, опционально фильтр `employee_id`;
- department_manager с `department_id` — назначения сотрудников поддерева (право `assignments:read:department`);
- observer — `workspace_id` обязателен (`assignments:read` на workspace), назначения уроков этого workspace;
- department_manager/observer без нужного scope → `403`;
- остальные — только свои.

**`POST /assignments`**
Тело: ровно одно из `lesson_id`/`course_id`; ровно одно из `employee_ids` (1..500) / `department_ids` (1..100); `due_at?` (обязательно с таймзоной); `is_required=false`.
Права: admin — любые цели. Не-admin — только `department_ids` (без `employee_ids`) и право `assignments:create:department` на каждый департамент (с workspace урока/курса).
Логика для урока:
- урок свой и `published` с `current_version_id` (`LESSON_NOT_PUBLISHED`); урок из workspace требует `can_assign`;
- `department_ids` разворачиваются в **снимок** активных сотрудников поддеревьев на момент создания (департаменты свои и active, иначе `404`/`DEPARTMENT_ARCHIVED`; пусто → `NO_ACTIVE_EMPLOYEES`; > 500 → `TOO_MANY_EMPLOYEES`). Для каждого сотрудника запоминается «источник» — самый глубокий выбранный департамент;
- все сотрудники свои (`EMPLOYEE_NOT_FOUND`) и `active` (`EMPLOYEE_NOT_ACTIVE`) — проверка до любой записи;
- идемпотентно: существующее `(employee, lesson, current_version)` пропускается;
- новое назначение: `status=assigned`, привязка к `current_version_id`; аудит `assignment.created`; письмо `assignment_created`; событие `assignment.created {lesson_id, course_id, employee_id, is_required, source_department_id?}` с `department_id` = источник или департамент сотрудника.
Логика для курса: берутся все опубликованные уроки курса (`NO_PUBLISHED_LESSONS`, если нет), для каждого — то же самое, но без писем по урокам; затем одно событие `course.assigned {lesson_count, assignment_count}` и по одному письму `course_assigned` каждому сотруднику.
Ответ `201`: список **созданных** назначений.

**`GET /assignments/{id}`** — admin любое; employee — только своё; прочим `403` («используйте scoped-список»).

**`POST /assignments/{id}/revoke`** (admin) — `completed` отозвать нельзя (`ASSIGNMENT_COMPLETED`); уже `revoked` — идемпотентно. Активная попытка → `abandoned`. Статус `revoked`. Аудит + `assignment.revoked {lesson_id, employee_id}`.

**`POST /assignments/{id}/attempts`** — владелец назначения (или admin орг). Есть `in_progress` попытка → вернуть её; есть `completed` → вернуть её (повторного прохождения нет); иначе создать попытку (`employee_id` = владелец назначения, `lesson_version_id` = версия назначения), назначение `assigned → in_progress`, событие `attempt.started`. Ответ `AttemptResponse {id, assignment_id, status, progress_percent, score_percent}`.

### 7.12. Попытки (плеер)

Все эндпоинты: попытка в своей орг, вызывающий — владелец попытки или admin; иначе `404`. Попытка блокируется `FOR UPDATE`.

**`GET /attempts/{id}/next-block`** — попытка не `in_progress` → `409`. Возвращает первый неотвеченный блок (по `position`) без ключей ответов: `{block_id, type, position, payload, total_blocks}`. Если у закреплённой версии `retry_on_incorrect=true`, раньше неотвеченных возвращается первый вопрос с неверным ответом. Всё отвечено → `{"ready_to_complete": true}`.

**`POST /attempts/{id}/answers`** — тело `{block_id, answer_payload: {}, idempotency_key (1..128)}`.
- Попытка `in_progress` (иначе `409`).
- Идемпотентность: тот же `idempotency_key` → вернуть сохранённый результат с `duplicate: true`; если с ключом пришли другой блок/ответ → `409`.
- Блок должен быть в версии попытки (`404`).
- **Линейность:** новый ответ разрешён только на первый неотвеченный блок (`409 Blocks must be answered in order`). Повторный ответ на уже отвеченный блок — только при `retry_on_incorrect` версии, для вопроса с предыдущим неверным ответом (ответ заменяется на месте, `retried: true`).
- Проверка ответа (§8.2); для невопросных блоков (text, image, video_link, video_file, definition_card) ответ — просто «просмотрено», `is_correct = null`, payload может быть `{}`.
- Прогресс: `progress_percent = floor(отвечено / всего блоков * 100)`.
- Событие `attempt.answer_submitted {block_id, block_type, is_correct, retried}`.
Ответ `{answer_id, is_correct: bool|null, duplicate, retried}`.

**`POST /attempts/{id}/complete`** — уже `completed` → вернуть (идемпотентно). Не все блоки отвечены → `409`. `score_percent = floor(верных / вопросов * 100)`, `null` если вопросов нет. Попытка `completed`, `progress_percent=100`, `completed_at`; назначение `completed`. Событие `attempt.completed {assignment_id, employee_id, score_percent, progress_percent}` (→ in-app уведомление и начисление достижений). Ответ `AttemptResponse`.

**`GET /attempts/{id}/review`** — только `completed` попытка (`409` иначе). Полный разбор **с ключами ответов**:
```json
{"attempt_id","assignment_id","status","score_percent","progress_percent","started_at","completed_at",
 "lesson_version_id","blocks":[{"block_id","type","position","payload",
   "answer": {"answer_payload","is_correct","answered_at"} | null}]}
```

### 7.13. Дашборды

**`GET /dashboard/employee?limit&offset`** (свой) →
`{assignments: [{assignment_id, lesson_id, due_at, is_required, status, progress_percent, score_percent}], total, limit, offset}`. Сортировка `due_at NULLS LAST, created_at, id`. Прогресс/балл — из последней не-abandoned попытки (0/null, если нет). Пагинируются назначения, а не join-строки.

**`GET /dashboard/admin`** (admin) → `{active_employees, lessons, lessons_by_status: {draft, published, archived}, assignments, completed_assignments, average_progress_percent (1 знак), departments (active)}`.

### 7.14. Аналитика

**`GET /analytics/lessons/{lesson_id}`** (admin) →
```json
{"lesson_id","assigned_count","completed_count","average_progress_percent","average_score_percent|null",
 "detail":[{"employee_id","employee_name","assignment_status","progress_percent","score_percent"}],
 "eventual_consistency_note":"ClickHouse read models may lag PostgreSQL"}
```
`detail` — по одной строке на назначение (последняя не-abandoned попытка), сортировка по фамилии/имени.

**`GET /analytics/departments?department_id`**
- admin → rollup по **корневым** департаментам + строка «без отдела»:
  `{departments: [{department_id, name, status, active_employees, assignments, completed, average_progress_percent, average_score_percent}], unassigned: {…те же метрики}, eventual_consistency_note}`.
  Принадлежность поддереву — чистый join по `path LIKE prefix%` без фильтра статуса (сотрудники архивных веток считаются под своим корнем, каждый ровно один раз).
- не-admin → `department_id` обязателен, право `analytics:read:department`; ответ как у следующего эндпоинта.

**`GET /analytics/departments/{department_id}`** (admin или `analytics:read:department`) → `{department_id, name, status, <метрики поддерева>, children: [{department_id, name, status, <метрики поддерева ребёнка>}], eventual_consistency_note}`.

**`GET /analytics/employees/export`** (admin) → `text/csv`, `Content-Disposition: attachment; filename=employees-report.csv`. Колонки: `employee_id, employee_name, department_path, assignment_status, progress_percent, score_percent`. Строка на каждое назначение (последняя попытка), сотрудники без назначений тоже попадают одной строкой. Аудит `data.exported`.

### 7.14a. Аналитика ИИ (admin, своя организация, ClickHouse)

Префикс `/ai/analytics`. Общие параметры: `date_from`, `date_to` (даты включительно в сутках `AI_QUOTA_UTC_OFFSET_HOURS`; по умолчанию последние 30 дней, максимум 366; `date_from > date_to` → 422), `surface` (`chat` | `kb_edit` | `agent`). ClickHouse недоступен → 503 `ANALYTICS_UNAVAILABLE`, остальное API работает.

| Роут | Ответ |
|---|---|
| `GET /summary` | `requests`, `model_requests`, `active_users`, `succeeded/refused/failed/timed_out/cancelled/awaiting_input`, `error_rate`, `latency_ms{avg,p50,p95,max}`, `ttft_ms{avg,p50,p95}`, `sla_threshold_ms` (`AI_RESPONSE_SLA_MS`, 7000), `within_sla_rate`, токены, `kb_answer_rate`, `feedback{positive,negative,rated,positive_rate}`, `note` |
| `GET /timeseries?granularity=day\|hour` | `points[{bucket, requests, active_users, failed, latency_p95_ms, prompt_tokens, completion_tokens}]`, пустые бакеты заполнены нулями |
| `GET /models` | по модели: `requests, llm_calls, tokens, latency_p50_ms, latency_p95_ms, ttft_p50_ms, error_rate` (доля вызовов со `status=error`; вызов, прерванный таймаутом запроса, записывается как `error/timeout` и учитывается, отменённый пользователем — нет) |
| `GET /scenarios` | по `surface`/`action_type`: запросы, люди, p50/p95, доля ошибок, токены |
| `GET /users?limit` | топ пользователей (имя и email из PostgreSQL) |
| `GET /failures?limit&cursor` | ошибки/таймауты/отмены, новые сверху, с `calls[]` по каждому вызову; keyset-курсор |
| `GET /export` | `text/csv` — строка на запрос; аудит `data.exported` |

Время ответа и SLA считаются по успешным запросам, дошедшим до модели (`status=ok`, `llm_calls>0`); отказы guard без вызова модели идут отдельным счётчиком.

**Событие `ai.request_finished`** — одно на запрос чата/`kb_edit` и на сегмент выполнения агента (до завершения, ошибки, отмены или ожидания пользователя). Payload: `request_id, surface, action_type, conversation_id, message_id, run_id, provider_type, model, status (ok|refused|error|timeout|cancelled|awaiting_input), error_kind, latency_ms, ttft_ms, queue_wait_ms, llm_calls, tool_calls, prompt_tokens, completion_tokens, is_from_kb, origin, calls[]`. Неуспешный запрос чата пишет событие в отдельной транзакции (основная откатывается). Время меряет `TracingLLMClient` (`app/domains/ai/telemetry.py`): задержка и время до первого фрагмента стрима каждого вызова. Прогрев воркера в метрики не попадает.

### 7.15. Лидерборд, достижения, подписка

**`GET /leaderboard?limit=20`** — admin или пользователь с основной ролью employee (иначе `403`). Ранжирует **сотрудников** по завершённым попыткам: средний `score_percent` ↓, число завершённых ↓, время последнего завершения ↑, `user.id`. Ответ `[{rank, employee_id, employee_name, score_percent (int, округл.), completed_lessons, completed_at}]`.

**`GET /achievements/me`** → `{employee_id, earned_levels, total_levels, achievements: [{id, title, description, current_value, current_rank, unit, earned_levels, current_level, next_level, levels: [{level, title, target, progress, progress_percent, achieved}]}]}` — каталог и формулы в §9.6.

**`GET /subscription`** (admin) → `{plan_code, plan_name, status, max_employees, started_at, expires_at}`; пишет событие `subscription.viewed`.

### 7.16. In-app уведомления (свои)

- **`GET /notifications?limit&offset&unread_only=false`** → `{items: [{id, type, title, body, data, read_at, created_at}], total, limit, offset}`; сначала непрочитанные, затем новые.
- **`GET /notifications/unread-count`** → `{unread: N}` (фронт опрашивает ~раз в 30 с).
- **`POST /notifications/{id}/read`** — только своё непрочитанное, иначе `404`. `204`/пусто.
- **`POST /notifications/read-all`** → `{marked: N}`.

### 7.17. Шаблоны email-уведомлений

Доступ: admin или право `notification_templates:manage` (грант без scope). Ключи и переменные:

| key | Переменные | Обязательная | Дефолт (subject / text) |
|---|---|---|---|
| `onboarding_invite` | `employee_first_name, organization_name, activation_url, ttl_hours` | `activation_url` | «Activate your EdTech LMS account» / «Hello {{ employee_first_name }}, activate your account: {{ activation_url }} (valid for {{ ttl_hours }} hours).» |
| `assignment_created` | `employee_first_name, organization_name, lesson_title, due_at, is_required` | `lesson_title` | «New lesson assigned to you» / «Hello {{ employee_first_name }}, a new lesson {{ lesson_title }} was assigned. Due: {{ due_at }}. Required: {{ is_required }}.» |

Синтаксис подстановки: `{{ var }}` (только `[a-z_]+`).

- **`GET /notification-templates`** → `[{template_key, subject_template, body_text_template, body_html_template, enabled, version (0 = дефолт), updated_by, updated_at, available_variables}]` — для всех известных ключей (кастом или дефолт).
- **`GET /notification-templates/{key}`** → один, неизвестный ключ → `404`.
- **`PUT /notification-templates/{key}`** — `{subject_template (1..255), body_text_template (1..20000), body_html_template? (≤20000), enabled=true, expected_version}`. Валидация: только разрешённые переменные, обязательная присутствует, нет «битых» `{{`; HTML — только теги `p, br, strong, em, ul, ol, li, a[href,title]` с http/https (`UNSAFE_HTML`), запрещены переменные внутри `href` (`UNSAFE_URL`). **Оптимистическая блокировка:** `expected_version` должен равняться текущей версии (0, если кастома нет), иначе `409`. Версия++. Аудит + `notification_template.updated`.
- **`POST /notification-templates/{key}/preview`** — `{subject_template, body_text_template, body_html_template?}` → `{subject, body_text, body_html}`, переменные заменены на `example_<var>`.

### 7.18. Аудит-лог

**`GET /audit-log?limit=50&cursor&start_at&end_at&action&target_type&target_id&actor_id&department_id`**
- admin — вся организация;
- department_manager — только с `department_id` и правом `audit:read:department`: записи, у которых `department_scope_ids` пересекается с поддеревом;
- остальным `403`.
Сортировка `occurred_at DESC, id DESC`, keyset-пагинация: `cursor` = base64url(`"{occurred_at_iso}|{id}"`), битый → `422 INVALID_CURSOR`.
Ответ: `{items: [{id, actor_user_id, actor_type, action, target_type, target_id, occurred_at, request_id, changes, metadata}], next_cursor: string|null}`.

Действия в аудите: `organization.created`, `user.invited/activated/updated/deleted`, `user.role_assigned/role_revoked`, `csv_import.started/completed`, `department.created/updated/moved/archived/restored/deleted`, `course.created/updated/deleted`, `lesson.created/updated/deleted/published`, `lesson.block_added/block_deleted/block_order_changed`, `assignment.created/revoked`, `workspace.created/deleted/member_added/member_updated`, `notification_template.updated`, `achievement.earned`, `data.exported`.

### 7.19. Офлайн-пакеты (PWA)

**`GET /offline/lessons?limit=50&offset`** — манифест: по одному элементу на **своё** назначение в статусе `assigned`/`in_progress` опубликованного урока. Сортировка `due_at NULLS LAST, created_at, id`. Элемент:
`{assignment_id, lesson_id, lesson_version_id, title, description, status, is_required, due_at, package_version, package_url: "/api/v1/offline/lessons/{assignment_id}", blocks_count, resources_count, downloadable_resources_count, limitations: ["external_video"|"missing_resource"], json_bytes, resources_bytes, total_bytes}`. Плюс `total, limit, offset, generated_at`. Назначение, пропавшее из манифеста (отозвано/завершено/истекло/урок снят), клиент удаляет с устройства.

**`GET /offline/lessons/{assignment_id}`** — полный пакет своего назначения (иначе `404`):
```json
{"package_version":"v1:<24 hex>","generated_at",
 "assignment":{"id","status","is_required","due_at"},
 "lesson":{"id","title","description","tags","duration_seconds","retry_on_incorrect"},
 "version":{"id","version_number","published_at"},
 "blocks":[{"id","type","position","payload"}],           // без ключей ответов
 "resources":[{"resource_id","block_id","kind":"image|external_video|video_file","url","mime_type","size_bytes",
               "checksum_sha256","provider","offline_available","reason":"external_provider|missing|streaming_only|null"}],
 "limitations":[...],"json_bytes","resources_bytes","total_bytes"}
```
- картинка (asset своей орг) → `offline_available: true`, `url` = `/api/v1/lessons/images/{id}`; отсутствующий asset → `false`, `reason: missing`;
- `video_link` → `kind: external_video`, `provider` ∈ youtube/vimeo/rutube/external, `offline_available: false`;
- `video_file` → `kind: video_file`, `url` = playback-эндпоинт, `offline_available: false`, `reason: streaming_only`;
- `package_version` = `"v1:" + sha256(canonical_json({format, version_id, blocks, resources}))[:24]` — меняется только при изменении скачиваемого содержимого;
- `ETag: "<package_version>"`, `Cache-Control: private, no-cache`; `If-None-Match` совпал → `304`.

### 7.20. Раздача веб-клиента (если задан `STATIC_DIR`)

`GET`/`HEAD` `/` и `/{path}` (без auth, вне OpenAPI), никогда не перекрывают `/api/v1/*` (неизвестный API-путь → JSON `404`). Защита от traversal и dotfiles. Путь без расширения, которого нет на диске → `index.html` (SPA-роутинг); отсутствующий файл с расширением → настоящий `404`. Кэш: `index.html`, `sw.js`/`service-worker.js` (+ `Service-Worker-Allowed: /`), `manifest.webmanifest|json` → `no-cache`; `assets/*` → `public, max-age=31536000, immutable`; прочее → `no-cache`. ETag = sha1 содержимого, `304` по `If-None-Match`.

---

## 8. Блоки уроков

### 8.1. Типы и payload (валидация на добавлении)

Все строки санитизируются bleach: разрешены `p, br, strong, em, ul, ol, li, h1–h4, blockquote, code, pre, a[href,title]`, остальное вырезается.

| type | payload (вход) | Правила / нормализация |
|---|---|---|
| `text` | `{content}` | непустая строка |
| `image` | `{asset_id, alt?}` | `asset_id` — строка-UUID в каноническом виде (`INVALID_ASSET_ID`) |
| `video_file` | `{asset_id}` | `asset_id` — строка-UUID в каноническом виде (`INVALID_ASSET_ID`); видео загружается через `POST /lessons/{id}/videos` |
| `video_link` | `{url}` | только `https`, хост `youtube.com`, `youtu.be`, `vimeo.com`, `rutube.ru` или их поддомены (`UNSAFE_URL` / `PROVIDER_NOT_ALLOWED`) |
| `question_single` | `{prompt, options: {key: label}, correct_option_key}` | 2..10 опций с непустыми ключом и текстом; `correct_option_key` ∈ ключи |
| `question_multiple` | `{prompt, options, correct_option_keys: [..]}` | непустое уникальное подмножество ключей; сохраняется отсортированным + `scoring_policy: "exact_set_v1"` |
| `question_matching` | `{prompt, left_items: [{key,label}], right_items: [{key,label}], correct_pairs: {left_key: right_key}}` | по 2..10 элементов, уникальные ключи, равные длины; `correct_pairs` — полная биекция; + `matching_policy: "one_to_one_v1"` |
| `definition_card` | `{term, definition}` | оба непустые |

Ученику (плеер, версия для не-admin, офлайн-пакет) отдаются payload без `correct_option_key`, `correct_option_keys`, `correct_pairs`.

### 8.2. Формат ответов и проверка

| type | `answer_payload` | Верно, если |
|---|---|---|
| `question_single` | `{"option_key": "a"}` (ровно этот ключ, значение ∈ options) | равен `correct_option_key` |
| `question_multiple` | `{"option_keys": ["a","c"]}` (непустой, уникальный, ⊆ options) | множество = `correct_option_keys` |
| `question_matching` | `{"pairs": [{"left_key","right_key"}, …]}` — пара на каждый левый элемент, каждый элемент ровно один раз | отображение = `correct_pairs` |
| прочие | любой (обычно `{}`) | `is_correct = null` |

Ошибки формата → `422` (`INVALID_OPTION_KEY(S)`, `INVALID_PAIRS`, `DUPLICATE_PAIR_ITEMS`).

### 8.3. Оценка длительности (при публикации, если `duration_seconds` урока не задан)

`text`: длина `content` / 15 с (≈900 симв/мин); вопрос: 30 с; `definition_card`: 10 с; `image`: 5 с; `video_link`, `video_file`: 0. Итог `int(total)`, минимум 60.

---

## 9. Прочие бизнес-правила

### 9.1. Онбординг
Приглашение сразу создаёт пользователя со статусом `active`. Пользователь получает письмо с одноразовой ссылкой (TTL 72 ч, в БД только SHA-256 токена). Фронт получает slug через `/auth/organization`, а `/auth/activate` задаёт пароль и выдаёт токены для входа.

### 9.2. Статусы назначения
`assigned` → (старт попытки) `in_progress` → (завершение) `completed`; `assigned|in_progress` → (admin revoke) `revoked`. `expired` есть в enum, но сейчас никем не выставляется (§12).

### 9.3. Попытки
Одна активная попытка на назначение; завершённая попытка финальна (повторное прохождение не предусмотрено); отзыв назначения переводит активную попытку в `abandoned`.

### 9.4. Публикация и назначения
Назначение привязано к версии, актуальной на момент назначения. Новая публикация не меняет существующие назначения; повторное назначение того же урока создаст новое назначение на новую версию (уникальность по `(employee, lesson, version)`).

### 9.5. Отзывы
Только по пройденному уроку, один на сотрудника (upsert), админ видит текст без автора.

### 9.6. Достижения (вычисляются на лету, уровни выдаются консьюмером)

Метрики по сотруднику (только его назначения в своей орг):
- `completed_lessons` — число назначений `completed`;
- `perfect_lessons` — завершённые с лучшей попыткой 100%;
- `average_score` — средний балл последних завершённых попыток;
- `completed_on_assignment_day` — завершено в UTC-день создания назначения;
- `required_completion_percent` — завершённые обязательные / обязательные не-revoked × 100;
- `ranking_position` — место в рейтинге орг (та же сортировка, что у лидерборда);
- `longest_streak` — максимум подряд идущих UTC-дней с завершениями;
- `completed_after_abandoning` — завершённые назначения, у которых была abandoned-попытка.

| id | Название | Метрика | Уровни (порог) |
|---|---|---|---|
| `first_lesson` | Первый урок | completed_lessons | 1 |
| `lesson_milestones` | На пути знаний | completed_lessons | 5, 10, 25, 50, 75 |
| `learning_streak` | Учебный ритм | longest_streak | 3, 7, 30 |
| `perfect_lessons` | Безупречно | perfect_lessons | 5, 20 |
| `average_score_90` | Стабильное мастерство | average_score | 90 |
| `same_day_completion` | Сразу в дело | completed_on_assignment_day | 1 |
| `all_required_assignments` | На все сто | required_completion_percent | 100 |
| `organization_top_three` | В тройке лидеров | ranking_position (≤) | 3 |
| `organization_number_one` | Лидер организации | ranking_position (≤) | 1 |
| `comeback` | Сила возвращения | completed_after_abandoning | 1 |

Уровень `achieved`, если `value ≥ target` (для рейтинга — `position ≤ target` и позиция есть). `progress_percent` = 100 при достижении, иначе `min(99, value/target*100)` (для рейтинга `min(99, target/value*100)`). `next_level` — номер первого недостигнутого уровня.

---

## 10. Конфигурация (env, без AI/календаря)

| Переменная | Дефолт | Назначение |
|---|---|---|
| `ENVIRONMENT` | local | local / test / production (в production обязателен реальный `JWT_SECRET`) |
| `DEBUG` | false | |
| `CORS_ORIGINS` | `*` | через запятую |
| `DATABASE_URL` | `postgresql+asyncpg://edtech:edtech@localhost:5432/edtech` | + `DB_POOL_SIZE`=10, `DB_MAX_OVERFLOW`=20, `DB_ECHO` |
| `REDIS_URL` | `redis://localhost:6379/0` | rate limit / кэш |
| `JWT_SECRET`, `JWT_ALGORITHM` | —, HS256 | также ключ шифрования онбординг-токенов в очереди писем |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` / `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | 60 / 14 | |
| `KAFKA_BOOTSTRAP_SERVERS` | localhost:9092 | |
| `KAFKA_TOPIC_DOMAIN_EVENTS` | edtech.domain.events | |
| `KAFKA_OUTBOX_POLL_INTERVAL` / `KAFKA_OUTBOX_BATCH_SIZE` | 1.0 / 100 | |
| `CLICKHOUSE_HOST/PORT/USER/PASSWORD/DATABASE` | localhost / 9000 / default / "" / edtech_analytics | |
| `CLICKHOUSE_BATCH_INTERVAL` | 5.0 | пауза после неудачного insert |
| `SMTP_HOST/PORT/USER/PASSWORD/USE_TLS` | (yandex: smtp.yandex.com / 587 / … / true) | |
| `SMTP_SENDER_EMAIL` / `SMTP_SENDER_NAME` | / EdTech LMS | |
| `PUBLIC_BASE_URL` | http://localhost:8000 | база ссылок в письмах |
| `ONBOARDING_TOKEN_TTL_HOURS` | 72 | |
| `CSV_MAX_FILE_SIZE_BYTES` / `CSV_MAX_ROWS` / `CSV_AUTO_CREATE_DEPARTMENTS` | 5 МБ / 10000 / true | |
| `LESSON_IMAGE_MAX_FILE_SIZE_BYTES` / `LESSON_IMAGE_STORAGE_PATH` | 5 МБ / uploads/lesson-images | |
| `DEPARTMENTS_MAX_DEPTH` / `DEPARTMENTS_MAX_PER_ORG` | 10 / 500 | |
| `RATE_LIMIT_ATTEMPTS` | 10 | в минуту, auth-эндпоинты |
| `WORKER_POLL_INTERVAL` | 2.0 | |
| `EMAIL_MAX_RETRIES` / `EMAIL_RETRY_BACKOFF_SECONDS` | 3 / 30 | |
| `APP_VERSION` / `MIN_CLIENT_VERSION` | dev / "" | §3.4 |
| `STATIC_DIR` | "" | каталог собранного фронта |
| `HTTPS_REDIRECT` / `HSTS_MAX_AGE_SECONDS` | false / (1 год в prod) | |

---

## 11. Что не переносим

- Календарь: `/calendar/*`, модели/сервис календаря, события `calendar.*`, письма `calendar_invitation/updated/cancelled`.
- AI-ассистент: `/ai/*`, сессии/предложения/эскалации, RAG/Qdrant/эмбеддинги, события `ai.*`, письмо `ai_escalation`, AI-поля планов (`ai_model`, `ai_token_limit_daily`, `ai_cost_limit_daily_usd`), воркер `ai_index_worker_loop`, а также хук в `emit_event`, который ставит задачи индексации на события `lesson.*`/`assignment.*`.

## 12. Баги и расхождения текущей реализации (не повторять)

1. **Приглашение сотрудника:** при создании `password_hash = NULL`. Пароль задаёт сам сотрудник по одноразовому токену. `/auth/organization` проверяет токен и готовность аккаунта к первичной установке пароля.
2. `/auth/organization` не добавлен в исключения JWT — фактически требует токен. Должен быть публичным (он есть в rate limit).
3. Ссылка активации в письме ведёт на `POST /api/v1/auth/activate?token=…` (API, GET туда не работает). Нужно вести на страницу фронта (например, `{PUBLIC_BASE_URL}/activate?token=…`), которая вызывает `POST /auth/activate`.
4. **Workspace-приглашения:** нет эндпоинта принятия (ссылка на несуществующий `/workspaces/{id}/accept-invite`); не проверяется, что вызывающий владеет workspace; сырой `token` возвращается в ответе; в письме вместо названия — id. Реализовать принятие (`POST /workspaces/invitations/accept {token}` → членство) и проверку владельца.
5. **`/catalog`** не фильтрует по тенанту — отдаёт курсы с workspace всех организаций. Ограничить workspace'ами, видимыми текущей организации.
6. Статус назначения `expired` никто не выставляет, `due_at` ни на что не влияет — нужен периодический воркер (просроченные `assigned/in_progress` → `expired`), если это требуется продукту.
7. `plans.max_employees` нигде не проверяется (приглашение/CSV не упираются в лимит тарифа).
8. Payload событий не совпадает с правилами уведомлений: `user.role_assigned` и `user.department_changed` не содержат `employee_id` → уведомление не создаётся; `attempt.completed` без `lesson_id` → в тексте «неизвестный урок»; `csv_import.completed` шлёт `created/skipped/errors`, а шаблон ждёт `created_rows/skipped_rows/error_rows`. Привести payload к правилам.
9. `ensure_default_plans` сидирует только роли `admin` и `employee`, а `user_role_assignments.role_code` ссылается FK на `roles.code` — сидировать все 5 ролей.
10. У `methodist` нет базового права `lessons:publish` (публикация требует явного гранта), а версию урока с ключами ответов видит только `admin` — методист не видит правильные ответы в редакторе. Решить продуктово (логично: content managers видят ключи).
11. Rate limit на in-memory store → перевести на Redis (§4.6).
12. `request_id` генерируется заново, входящий `X-Request-ID` игнорируется (кроме выдачи ролей) и не возвращается в заголовке ответа. Лучше: принимать входящий, иначе генерировать, и отдавать `X-Request-ID`.
13. `GET /employees/{id}` для не-admin при сотруднике без департамента проверяет право без scope — уточнить (скорее всего должно быть `403/404`).
14. `require_permissions` в guards обращается к `department_id`/`workspace_id`, которые объявлены только внутри генератора, — для любого не-admin это `NameError` → `500` (т.е. `/notification-templates` по гранту `notification_templates:manage` сейчас не работает). Переписать через обычный `check_permission`.
15. Неиспользуемые настройки `KAFKA_TOPIC_NOTIFICATIONS`, `KAFKA_TOPIC_DLQ`, `CLICKHOUSE_BATCH_SIZE` — либо реализовать (DLQ для битых сообщений), либо убрать.
