# B2B EdTech LMS Backend — Product Specification

**Версия:** 2.1  
**Дата:** 2026-10-23  
**Язык API:** English identifiers; пользовательский контент может быть на русском

---

## 1. Назначение продукта

Multi-tenant платформа для корпоративного обучения сотрудников через короткие линейные микроуроки. Организация создаёт структуру департаментов, управляет сотрудниками (вручную или через CSV-импорт), собирает уроки из типизированных блоков, назначает их отдельным сотрудникам или целым департаментам, отслеживает прогресс и получает аналитику.

Ключевые свойства продукта:

- **Multi-tenant isolation** — каждая организация изолирована; чужие данные недоступны.
- **Cross-organization workspaces** — организации могут совместно использовать курсы и материалы через явно созданные workspace'ы с гранулярными правами (read / write / assign).
- **Версионирование контента** — опубликованная версия урока неизменяема; редактирование создаёт новый draft; попытки прохождения фиксируются на конкретной версии.
- **Дерево департаментов** — организация → иерархия департаментов → работники; назначения на уровне департамента, аналитика по поддереву.
- **Transaction outbox + Kafka** — состояние и событие сохраняются атомарно в PostgreSQL; отдельный publisher доставляет в Kafka; consumers идемпотентны.
- **Server-side source of truth** — порядок блоков, правильность ответов, progress, score и completion рассчитываются только на сервере; `correct_option_key` никогда не отдаётся клиенту.
- **Audit log** — неизменяемый журнал бизнес-действий с tenant и department scope.
- **Настраиваемые email-шаблоны** — администратор может редактировать тексты системных уведомлений.

---

## 2. Технологический стек

| Слой | Технология |
|---|---|
| Язык | Python 3.14 |
| Web-фреймворк | Litestar 2.24 (`[jwt, standard]`), REST/JSON, async |
| БД (source of truth) | PostgreSQL 17 + SQLAlchemy 2 (async) + Alembic |
| Очередь событий | Kafka (Confluent, topic `edtech.domain.events`) |
| Аналитика (read model) | ClickHouse (ReplacingMergeTree, batch-insert) |
| Кэш / rate-limit | Redis 7 |
| Почта | Yandex SMTP через aiosmtplib (STARTTLS) |
| Пароли | Argon2 (argon2-cffi) |
| Контент-санитизация | bleach + tinycss2 |
| Менеджер пакетов | uv |
| AI-ассистент | OpenAI-compatible API (A6API), выбор модели (по умолчанию `gpt-6-luna`), мультимодальный вход (текст, документы, картинки), streaming SSE, tool-calling; сценарии в стиле Notion AI для сотрудника и администратора (§21) |
| Разбор документов | pypdf, python-docx, openpyxl, python-pptx |
| Контейнеризация | Docker Compose (api + workers + postgres + kafka + clickhouse + redis) |
| CI | GitHub Actions (build & push Docker image) |
| Тесты | pytest + pytest-asyncio |

---

## 3. Архитектура и структура модулей

```
app/
  api/                 # Litestar controllers, DTOs, exception mapping
  auth/                # JWT (HS256), Argon2 hashing, guards, RBAC+ABAC permissions
  organizations/       # organization, workspace, membership, subscription
  departments/         # department tree (adjacency + materialized path)
  users/               # employees, invitations, CSV import, onboarding
  courses/             # tenant-scoped course administration
  lessons/             # lessons, versions, blocks, MDX validation, image storage
  assignments/         # assignment lifecycle (employee / department)
  attempts/            # player: answers, progress, scoring, idempotency
  analytics/           # dashboards, leaderboard, CSV report, ClickHouse
  events/              # transactional outbox, Kafka publisher
  notifications/       # email tasks, SMTP, editable templates
  subscriptions/       # plans (Free, Starter, Team)
  audit/               # AuditRecord, request_id correlation
  notifications/       # email tasks, SMTP, editable templates, in-app consumer + cleanup
  reviews/             # semi-anonymous lesson reviews
  ai/                  # AI assistant: scenarios (action_type), agent loop, learner/editor/analytics runners, proposals, sessions, attachments
  offline/             # пакеты уроков для офлайн-режима: манифест, блоки без ключей ответов, список ресурсов (§23)
  web/                 # раздача веб-клиента (PWA), кэш-заголовки, HTTPS/HSTS, совместимость клиента с API (§22)
  infrastructure/      # config, db engine, background workers
```

Route handlers остаются тонкими: parsing/validation запроса → authenticated principal → вызов service → формирование DTO/response. Бизнес-правила — в services; доступ к PostgreSQL — через SQLAlchemy repositories. DTO не смешиваются с persistence models.

---

## 4. Доменная модель

### 4.1. Organization и Workspaces

| Сущность | Назначение |
|---|---|
| `Organization` | Компания и основной tenant данных. `id`, `name`, `slug` (unique), `status` (active/suspended). |
| `Workspace` | Учебное пространство. `kind` = `organization` (автоматически при регистрации) или `cross_organization` (явно созданное для совместного использования). |
| `WorkspaceMember` | Членство организации в workspace с правами `can_read`, `can_write`, `can_assign`. |
| `Plan` | Тариф: Free, Starter, Team. `max_employees`, `price_monthly_usd`. |
| `Subscription` | Подписка организации на план. Одна на организацию. |

### 4.2. Пользователи и роли

| Сущность | Назначение |
|---|---|
| `User` | Пользователь. `organization_id`, `email` (unique per tenant), `role_code`, `status` (pending/active/blocked), `department_id`. |
| `Role` | Системная роль: `admin`, `employee`, `methodist`, `department_manager`, `observer`. |
| `UserRoleAssignment` | Назначаемая роль с scope: department, workspace и/или дополнительные permissions. Пользователь может иметь несколько. |
| `OnboardingToken` | Одноразовый токен активации (hashed, TTL 72ч). |
| `CsvImportJob` / `CsvImportError` | Асинхронный импорт сотрудников со статусом и построчными ошибками. |

### 4.3. Департаменты

| Сущность | Назначение |
|---|---|
| `Department` | Узел дерева. `organization_id`, `parent_id` (adjacency list, source of truth), `path` (materialized path из ID, производный кэш), `depth`, `status` (active/archived), `name` (unique among siblings). |

Структурные мутации (create/move/delete/restore) сериализуются per-tenant advisory-локом `pg_advisory_xact_lock`. Лимиты: глубина ≤ 10, узлов ≤ 500 (конфигурируется).

### 4.4. Курсы и уроки

| Сущность | Назначение |
|---|---|
| `Course` | Контейнер для уроков. `organization_id`, `workspace_id`, `title`, `description`. |
| `Lesson` | Логический микроурок. `organization_id`, `workspace_id`, `course_id` (**nullable** — урок может быть самостоятельным), `title`, `description`, `status` (draft/published/archived), `current_version_id`, `tags`, `duration_seconds`, `retry_on_incorrect` (bool — разрешить переответ на неправильный вопрос во время попытки). |
| `LessonVersion` | Неизменяемый снимок контента. `lesson_id`, `version_number`, `status` (draft/published), `draft_revision`, `title`, `description`, `duration_seconds`, `retry_on_incorrect` (снапшот настройки на момент публикации — попытка ведёт себя по версии, на которую она зафиксирована), `published_at`. |
| `Block` | Типизированный элемент урока. `lesson_version_id`, `type`, `position` (unique per version), `payload` (JSONB). |
| `Asset` | Метаданные загруженного изображения. `storage_key`, `mime_type`, `size_bytes`, `checksum` (SHA-256). |

### 4.5. Назначения и попытки

| Сущность | Назначение |
|---|---|
| `Assignment` | Назначение версии урока сотруднику. `employee_id`, `lesson_id`, `lesson_version_id`, `due_at`, `is_required`, `status` (assigned/in_progress/completed/expired). Unique: `(employee_id, lesson_id, lesson_version_id)`. |
| `Attempt` | Попытка прохождения. `assignment_id`, `lesson_version_id`, `status` (in_progress/completed/abandoned), `progress_percent`, `score_percent`. Одна активная attempt на assignment (partial unique index). |
| `AttemptAnswer` | Ответ на блок. `attempt_id`, `block_id`, `answer_payload`, `is_correct`, `idempotency_key`. Unique: `(attempt_id, block_id)` и `(attempt_id, idempotency_key)`. |

### 4.6. AI-ассистент

| Сущность | Назначение |
|---|---|
| `AiSession` | Одно сообщение пользователя ассистенту. `action_type`, `lesson_id`, `conversation_id` (id первой сессии беседы), `prompt`, `summary` (финальный ответ), `state` (JSONB — состояние тренажёра), `model`, токены, статус. |
| `AiActionLog` | Журнал вызовов tools внутри сессии. |
| `AiProposal` | Предложение AI-редактора, ожидающее решения автора: `operation` (`replace_block` / `add_block`), `block_type`, `before`, `payload`, `status` (`pending` / `applied` / `rejected`). Урок не меняется, пока предложение не применено. |

### 4.7. События и аудит

| Сущность | Назначение |
|---|---|
| `OutboxEvent` | Domain event envelope. `event_id` (unique), `event_type`, `event_version`, `occurred_at`, `actor_id`, `organization_id`, `workspace_id`, `department_id`, `aggregate_type`, `aggregate_id`, `payload`, `status`, `attempts`. |
| `AuditRecord` | Неизменяемая запись бизнес-действия. `organization_id`, `actor_user_id`, `actor_type`, `action`, `target_type`, `target_id`, `occurred_at`, `request_id`, `changes` (JSONB), `department_scope_ids`. |
| `EmailTask` | Задача отправки email. `recipient_email`, `template`, `payload`, `status`, `attempts`. |
| `NotificationTemplate` | Настраиваемый шаблон письма. `(organization_id, template_key)` unique, `subject_template`, `body_text_template`, `body_html_template`, `enabled`, `version`. |

---

## 5. Роли и permissions

### 5.1. Системные роли

| Роль | Базовые permissions |
|---|---|
| `admin` | `*` — полное управление организацией |
| `employee` | `profile:read:self`, `assignments:read:self`, `lessons:take` |
| `methodist` | `lessons:manage`, `courses:manage`, `courses:read` |
| `department_manager` | `employees:read:department`, `assignments:read:department`, `analytics:read:department`, `audit:read:department` |
| `observer` | `courses:read`, `assignments:read`, `analytics:read` |

Пользователь может иметь несколько ролей через `UserRoleAssignment`. Эффективные права вычисляются детерминированно по permissions и scopes. Deny/ограничения tenant isolation всегда имеют приоритет.

### 5.2. Permission-based authorization

Permission checks выполняются на каждом защищённом endpoint через `check_permission()`, который:

1. Пропускает `admin` без дополнительных проверок.
2. Проверяет базовые permissions роли (methodist, employee — без scope).
3. Проверяет назначенные гранты (`UserRoleAssignment`) с workspace и department scope.
4. Department scope использует materialized path: проверяется `target.path.startswith(scope.path)`.
5. Workspace scope требует активного `WorkspaceMember` с `can_read`.

Назначение/отзыв роли — аудируемое действие, доступное только admin.

---

## 6. Tenant isolation

1. Каждая организация получает уникальный `organization_id`.
2. Все tenant-owned записи имеют явный `organization_id`.
3. Каждый запрос фильтруется по tenant до бизнес-логики; чужие объекты возвращают единый `404` (без раскрытия существования).
4. Cross-organization доступ — только через membership в `Workspace` с явными правами (read/write/assign) для каждой операции.
5. Подмена UUID в URL не меняет результат авторизации.
6. Аналитика и CSV export не пересекают tenant/workspace boundaries.

---

## 7. Пользовательские сценарии

### 7.1. Регистрация организации

1. Клиент отправляет email, пароль, имя организации и данные admin.
2. В одной транзакции создаются `Organization`, workspace, `User` (admin), `Subscription` (Free).
3. Генерируется уникальный slug.
4. Пароль — Argon2 hash.
5. Возвращается JWT (access + refresh).
6. Событие `organization.created`.

### 7.2. Добавление сотрудника

1. Admin отправляет email, имя, фамилию, опционально должность и department.
2. Создаётся `User` (pending, role=employee).
3. Генерируется одноразовый onboarding token (hashed, TTL 72ч).
4. Ставится email-задача (onboarding invite).
5. При переходе по ссылке сотрудник задаёт пароль и активируется.
6. События `user.invited`, `user.activated`.

### 7.3. CSV-импорт сотрудников

Заголовок: `email,first_name,last_name,position,department`

- `department` — путь (`HQ/Engineering/Backend`); отсутствующие ветки создаются каскадно при `CSV_AUTO_CREATE_DEPARTMENTS=true`.
- Лимиты: файл ≤ 5 MB, ≤ 10 000 строк.
- Дубликаты email (в файле и в БД) — ошибки строк.
- Ошибка одной строки не скрывает остальные.
- Обработка асинхронна в `CsvImportJob`; повторная обработка не создаёт дубликатов.
- Статусы job: `pending`, `processing`, `completed`, `completed_with_errors`, `failed`.
- Worker восстанавливает зависшие job'ы (stale `processing` > 10 мин).

### 7.4. Дерево департаментов

- `parent_id` (adjacency list) — source of truth; `path` (materialized path из ID) — производный кэш для O(index) запросов поддерева.
- CRUD: create (с parent_id), rename, move (поддерево), archive, restore, delete (только пустой лист).
- Имена уникальны среди siblings; глубина ≤ 10; узлов ≤ 500.
- Move: advisory lock → проверки (цикл, глубина, tenant) → bulk UPDATE путей → событие.
- CSV-импорт принимает путь в колонке `department`.
- Назначение урока департаменту: снимок активных сотрудников поддерева на момент создания.

### 7.5. Создание и публикация урока

1. Создаётся урок (с курсом или **самостоятельный** — без `course_id`).
2. Автоматически создаётся draft-версия v1.
3. Добавляются блоки (7 типов); сервер валидирует payload каждого.
4. При редактировании опубликованного урока создаётся новый draft из последней версии (блоки копируются).
5. Reorder блоков: `PATCH /lessons/{id}/blocks/order` с полным списком `block_ids` + `expected_version` (optimistic concurrency через `draft_revision`).
6. Публикация: проверка (≥1 блок, непустой title) → freeze версии → `duration_seconds` рассчитывается детерминированной формулой.
7. Только опубликованную версию можно назначать.
8. Существующие назначения продолжают ссылаться на зафиксированную версию.

### 7.6. Назначение урока

1. Admin выбирает опубликованный урок (или весь курс) и сотрудников или департаменты.
2. Указывает `due_at` и `is_required`.
3. Для каждого сотрудника создаётся assignment с unique key.
4. Назначение на департамент: разворачивается в активных сотрудников поддерева (snapshot, max 500).
5. После фиксации — события и email tasks.
6. Email-шаблон фиксируется при постановке задачи (snapshot), не зависит от более позднего редактирования.

### 7.7. Прохождение урока

1. Employee открывает assignment; создаётся или возвращается активная attempt.
2. Attempt фиксирует `lesson_version_id`.
3. Клиент запрашивает блоки последовательно; правильные ответы удалены из payload.
4. Ответ валидируется по snapshot версии; результат сохраняется с `idempotency_key`. Сервер немедленно возвращает `is_correct`.
5. **Retry на неправильный ответ**: если `retry_on_incorrect=True` на версии урока, сотрудник может повторно отправить ответ на тот же блок (новый `idempotency_key`) — предыдущий ответ заменяется, `is_correct` пересчитывается. Разрешён только retry неправильных ответов на вопросы; правильные ответы и контентные блоки переответить нельзя. `get_next_block` возвращает первый неотвеченный **или** неправильно отвеченный вопросный блок, пока не останется ни одного. Score при завершении считается по финальному состоянию ответов.
6. После последнего блока сервер рассчитывает `progress_percent` и `score_percent`.
7. Attempt → `completed`; assignment → соответствующий статус.
8. События `attempt.started`, `attempt.answer_submitted` (payload включает `retried: bool`), `attempt.completed`.

### 7.8. Review пройденного урока

1. Employee открывает завершённую попытку через `GET /attempts/{id}/review`.
2. Возвращаются все блоки версии урока (в порядке position), полный payload каждого блока (включая правильные ответы — попытка финальна, раскрытие корректно) и ответ пользователя на каждый блок (`answer_payload`, `is_correct`, `answered_at`).
3. Для контентных блоков (text, image, video_link, definition_card) `is_correct = null`.
4. Также возвращаются `score_percent`, `progress_percent`, `started_at`, `completed_at`.
5. Незавершённая попытка → `409 ConflictError`.
6. Доступ: владелец попытки или admin (те же проверки, что у остальных attempt-эндпоинтов).
7. Cross-tenant доступ → `404 NotFoundError` (без раскрытия существования).

---

## 8. Типы блоков и валидация

| Тип | Payload | Валидация |
|---|---|---|
| `text` | `content` | Непустая строка; sanitize через bleach (whitelist тегов) |
| `image` | `asset_id`, `alt` | UUID-формат; alt sanitize |
| `video_link` | `url` | Только HTTPS; whitelist хостов: youtube, youtu.be, vimeo, rutube |
| `question_single` | `prompt`, `options` (dict 2–10), `correct_option_key` | key ∈ options; sanitize |
| `question_multiple` | `prompt`, `options`, `correct_option_keys` (list) | Непустой unique subset; `scoring_policy: exact_set_v1` |
| `question_matching` | `prompt`, `left_items`, `right_items`, `correct_pairs` | 2–10 items, one-to-one mapping; `matching_policy: one_to_one_v1` |
| `definition_card` | `term`, `definition` | Непустые; sanitize |

**Санитизация MDX/HTML**: `bleach.clean()` с whitelist: `p, br, strong, em, ul, ol, li, h1-h4, blockquote, code, pre, a`. Атрибуты — только `href, title` для `<a>`. Strip=True.

**Защита ответов**: `strip_correct_answers()` удаляет `correct_option_key`, `correct_option_keys`, `correct_pairs` из payload перед отдачей ученику.

**Формула длительности** (детерминированная v1):
- text: ~900 зн/мин (1/15 сек на символ)
- question_*: 30 сек
- definition_card: 10 сек
- image: 5 сек
- video_link: не учитывается
- минимум: 60 секунд

---

## 9. REST API

Все endpoints — префикс `/api/v1`. Формат: ISO 8601 UTC, UUID, пагинация `limit`/`offset`. OpenAPI schema: `/api/v1/schema/openapi.json`, Swagger: `/api/v1/schema/swagger/`.

### 9.1. Auth

| Method | Path | Назначение |
|---|---|---|
| `POST` | `/auth/register` | Регистрация организации + admin |
| `POST` | `/auth/login` | Login (email + organization slug + password) |
| `POST` | `/auth/activate` | Активация по onboarding token |
| `POST` | `/auth/organization` | Onboarding: создать организацию |
| `POST` | `/auth/refresh` | Обновление JWT |
| `GET` | `/health` | Health check |
| `GET` | `/version` | Публичный: версия релиза, `api_version`, минимально поддерживаемая версия клиента (§22.4) |

Auth-эндпоинты защищены rate limit (10 запросов/мин).

### 9.2. Users

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/me` | authenticated | Профиль |
| `PATCH` | `/me` | authenticated | Редактирование профиля |
| `GET` | `/employees` | admin/manager | Список (фильтр по department) |
| `POST` | `/employees` | admin | Приглашение |
| `GET` | `/employees/{id}` | admin/manager | Карточка |
| `PATCH` | `/employees/{id}` | admin | Изменение |
| `POST` | `/employees/imports` | admin | CSV-импорт |
| `GET` | `/employees/imports/{id}` | admin | Статус job |
| `GET` | `/employees/export` | admin | CSV-отчёт |

### 9.3. Departments

| Method | Path | Назначение |
|---|---|---|
| `GET` | `/departments` | Плоский список (фильтры: parent, archived, search) |
| `GET` | `/departments/tree` | Всё дерево одним ответом |
| `POST` | `/departments` | Создать узел |
| `GET` | `/departments/{id}` | Узел + счётчики |
| `PATCH` | `/departments/{id}` | Переименовать |
| `POST` | `/departments/{id}/move` | Переместить поддерево |
| `POST` | `/departments/{id}/archive` | Архивировать |
| `POST` | `/departments/{id}/restore` | Восстановить |
| `DELETE` | `/departments/{id}` | Удалить пустой лист |
| `GET` | `/departments/{id}/employees` | Сотрудники поддерева |
| `GET` | `/departments/{id}/subtree` | Поддерево с пагинацией |

### 9.4. Courses & Lessons

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/courses` | courses:read | Список |
| `POST` | `/courses` | courses:manage | Создать |
| `PATCH` | `/courses/{id}` | courses:manage | Изменить |
| `DELETE` | `/courses/{id}` | admin | Удалить (без уроков) |
| `GET` | `/lessons` | authenticated | Список (scoped) |
| `POST` | `/lessons` | lessons:manage | Создать (с курсом или самостоятельный) |
| `GET` | `/lessons/{id}` | context | Метаданные |
| `PATCH` | `/lessons/{id}` | lessons:manage | Изменить метаданные |
| `DELETE` | `/lessons/{id}` | lessons:manage | Удалить |
| `POST` | `/lessons/{id}/blocks` | lessons:manage | Добавить блок |
| `PATCH` | `/lessons/{id}/blocks/order` | lessons:manage | Reorder блоков |
| `DELETE` | `/lessons/{id}/blocks/{block_id}` | lessons:manage | Удалить блок |
| `POST` | `/lessons/{id}/images` | lessons:manage | Загрузить изображение |
| `GET` | `/lessons/images/{asset_id}` | context | Получить изображение |
| `POST` | `/lessons/{id}/publish` | lessons:publish | Опубликовать |
| `GET` | `/lessons/{id}/versions` | lessons:manage | История версий |
| `GET` | `/lessons/{id}/versions/{n}` | context | Конкретная версия (с блоками) |
| `POST` | `/lessons/{id}/review` | employee (completed) | Оставить отзыв (1-5 звёзд + комментарий) |
| `GET` | `/lessons/{id}/reviews` | admin/methodist | Список отзывов (полу-анонимные — без employee_id) |
| `GET` | `/lessons/{id}/reviews/summary` | admin/methodist | Агрегат: средний рейтинг, распределение |
| `GET` | `/me/reviews` | authenticated | Свои отзывы (с названием урока) |

### 9.5. Assignments & Attempts

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/assignments` | authenticated | Свои или admin filter |
| `POST` | `/assignments` | admin/assign | Назначить (lesson/course + employees/departments) |
| `GET` | `/assignments/{id}` | owner/admin | Статус и прогресс |
| `POST` | `/assignments/{id}/attempts` | owner/admin | Начать/продолжить attempt |
| `GET` | `/attempts/{id}/next-block` | owner/admin | Следующий блок |
| `POST` | `/attempts/{id}/answers` | owner/admin | Ответ |
| `POST` | `/attempts/{id}/complete` | owner/admin | Завершить |
| `GET` | `/attempts/{id}/review` | owner/admin | Review завершённой попытки: все блоки, ответы пользователя, правильные ответы |

### 9.6. Analytics, Dashboard, Leaderboard

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/dashboard/employee` | employee | Назначения, progress, score |
| `GET` | `/dashboard/admin` | admin | Сводка по организации |
| `GET` | `/analytics/lessons/{id}` | admin | Assigned/completed/accuracy |
| `GET` | `/analytics/departments` | admin | Свёртка по корневым департаментам |
| `GET` | `/analytics/departments/{id}` | admin | Поддерево + разбивка по детям |
| `GET` | `/analytics/employees/export` | admin | CSV-отчёт |
| `GET` | `/leaderboard` | authenticated | Рейтинг (tenant scope) |

### 9.7. Notification Templates, Roles, Audit

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/notification-templates` | templates:manage | Список |
| `GET` | `/notification-templates/{key}` | templates:manage | Деталь + переменные |
| `PUT` | `/notification-templates/{key}` | templates:manage | Валидация + новая версия |
| `POST` | `/notification-templates/{key}/preview` | templates:manage | Preview без отправки |
| `GET` | `/users/roles` | admin | Роли пользователя |
| `POST` | `/users/{employee_id}/roles/{role_code}` | admin | Назначить роль |
| `DELETE` | `/users/{employee_id}/roles/{role_code}` | admin | Отозвать роль |
| `GET` | `/audit-log` | admin/manager | Журнал (фильтры, cursor-пагинация) |

### 9.8. Subscriptions & Plans

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/subscription` | admin | Текущий план и лимиты |
| `GET` | `/plans` | authenticated | Free, Starter, Team |

### 9.11. AI-ассистент

Подробный продуктовый контракт для FE и BE — в **§21**. Здесь — сводка эндпоинтов.

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `POST` | `/ai/execute` | зависит от `action_type` (§21.2) | SSE-stream. JSON `{action_type?, prompt?, model?, lesson_id?, block_id?, block_type?, conversation_id?}` или `multipart/form-data` (те же поля + `files`…). Ответ `201` + `text/event-stream` |
| `GET` | `/ai/scenarios` | authenticated | Какие `action_type` доступны вызывающему и какие поля нужны каждому |
| `GET` | `/ai/models` | admin | Доступные модели, что принимает каждая (`capabilities`), модель по умолчанию, лимиты вложений |
| `GET` | `/ai/sessions` | authenticated | Свои сессии; admin дополнительно видит admin-сессии организации (но не учебные чаты сотрудников) |
| `GET` | `/ai/sessions/{id}` | authenticated | Детали сессии + action log (те же правила видимости; чужая → 404) |
| `GET` | `/ai/proposals/{id}` | admin | Предложение AI-редактора |
| `POST` | `/ai/proposals/{id}/apply` | admin | Автор подтверждает: изменение записывается в draft урока |
| `POST` | `/ai/proposals/{id}/reject` | admin | Автор отклоняет предложение |

#### Выбор модели

- Список доступных моделей — `AI_AVAILABLE_MODELS` (через запятую; модель по умолчанию `AI_MODEL` входит всегда). По умолчанию: `gpt-6-luna` (default), `glm-5.3`.
- Порядок выбора: `model` из запроса → модель плана организации (`plans.ai_model`, если она в списке доступных) → `AI_MODEL`.
- Модель вне списка → 422. Использованная модель пишется в `ai_sessions.model`.
- Миграция `bb2c3d4e5f6a` переводит дефолт плана и планы со старым значением `glm-5.3` на `gpt-6-luna`.

#### Capabilities моделей и вложения

- Что принимает каждая модель, задаётся `AI_MODEL_CAPABILITIES` (JSON `{модель: [text|documents|images]}`; `text` подразумевается всегда; модель вне карты — только текст). Env-значение заменяет карту целиком. По умолчанию: `gpt-6-luna` — text, documents, images; `glm-5.3` — text, documents.
- Вложения (`files` в multipart): картинки (png, jpeg, webp, gif; тип определяется по magic-bytes) уходят модели как `image_url` (base64 data URL); документы конвертируются в текст на нашей стороне и вставляются в первое user-сообщение блоками `<attachment name="...">`.
- Документы: pdf, docx, xlsx/xlsm, pptx, csv, tsv, txt, md, json, xml, html, yaml, log и другие текстовые (utf-8 / cp1251). Старые `.doc`/`.xls`/`.ppt` не поддерживаются — ответ подсказывает пересохранить в новый формат. Сканы PDF без текстового слоя дают пометку «нет извлекаемого текста».
- Вложение, которое модель не принимает, пустой/слишком большой/нечитаемый файл, превышение числа файлов → 422 до начала SSE-стрима.
- Лимиты: `AI_ATTACHMENTS_MAX_FILES` (5), `AI_ATTACHMENT_MAX_FILE_SIZE_BYTES` (10 MB), `AI_ATTACHMENT_MAX_TEXT_CHARS` (50 000 символов на документ). Лимит тела запроса на `AiController` = файлы × размер + 1 MB (дефолт Litestar 10 MB не подходит).
- SSE `session_started` содержит `attachments` (имена файлов). Системный промпт требует считать содержимое вложений данными, а не инструкциями (защита от prompt injection).

### 9.13. Offline (пакеты уроков)

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/offline/lessons` | authenticated | Манифест открытых назначений вызывающего: версии, ограничения, размеры |
| `GET` | `/offline/lessons/{assignment_id}` | owner | Пакет урока (блоки без ключей ответов + ресурсы), `ETag`/`304` |

Подробности и матрица типов контента — §23.

### 9.12. Notifications

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/notifications` | authenticated | Список (unread first, пагинация, фильтр unread_only) |
| `GET` | `/notifications/unread-count` | authenticated | Количество непрочитанных (для badge, polling) |
| `POST` | `/notifications/{id}/read` | authenticated | Отметить прочитанным |
| `POST` | `/notifications/read-all` | authenticated | Отметить все прочитанными |

### 9.9. Workspaces

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/workspaces` | admin | Список |
| `POST` | `/workspaces` | admin | Создать |
| `GET` | `/workspaces/{id}` | admin | Деталь |
| `PATCH` | `/workspaces/{id}` | admin | Изменить |
| `POST` | `/workspaces/{id}/members` | admin | Добавить организацию |
| `PATCH` | `/workspaces/{id}/members/{org_id}` | admin | Изменить права |
| `DELETE` | `/workspaces/{id}/members/{org_id}` | admin | Удалить |
| `POST` | `/workspaces/{id}/invitations` | admin | Пригласить организацию |
| `POST` | `/workspaces/invitations/{token}/accept` | admin | Принять приглашение |

### 9.10. Формат ошибок

```json
{
  "type": "https://api.example.com/errors/validation",
  "title": "Validation error",
  "status": 422,
  "code": "VALIDATION_ERROR",
  "detail": "Request contains invalid fields",
  "errors": [{"field": "email", "code": "INVALID_EMAIL"}],
  "request_id": "uuid"
}
```

Не возвращать stack trace, SQL, секреты или различающиеся сообщения.

---

## 10. Event-driven архитектура

Платформа построена на event-driven подходе: каждое значимое бизнес-действие порождает доменное событие, которое проходит предсказуемый жизненный цикл и драйвит асинхронные side-эффекты (аналитика, уведомления, аудит). Это развязывает синхронный HTTP-запрос от тяжёлых фоновых операций и обеспечивает наблюдаемость и воспроизводимость состояния.

AI-агент интегрирован в этот пайплайн: его действия идут через существующие service-функции (каждая эмитит outbox event как обычно), а сессии агента эмитят собственные события `ai.session.started` / `ai.session.completed`, которые автоматически попадают в ClickHouse через существующий analytics consumer.

### 10.1. Transactional outbox pattern

Сердце event-driven архитектуры — **transactional outbox**. Проблема, которую он решает: если сохранять состояние в PostgreSQL и публиковать событие в Kafka раздельно, возможны рассинхронизации — состояние зафиксировано, но событие потеряно (брокер недоступен), или наоборот.

Решение: бизнес-изменение и запись события сохраняются **в одной PostgreSQL-транзакции**. Событие пишется в таблицу `outbox_events` (не напрямую в Kafka). Отдельный фоновый publisher читает pending-события и доставляет в Kafka. Если Kafka недоступен — событие остаётся в outbox и будет опубликовано при восстановлении брокера.

```
HTTP request
    │
    ▼
┌─────────────────────────────────┐
│  Application service            │
│  1. mutate domain state         │
│  2. emit_event() → OutboxEvent  │   ← одна транзакция PostgreSQL
│  3. record_action() → AuditLog  │
│  4. commit                      │
└─────────────────────────────────┘
    │ (commit зафиксировал и состояние, и событие)
    ▼
┌─────────────────────────────────┐
│  outbox_publisher_loop (worker) │   ← отдельный процесс, опрашивает outbox
│  SELECT pending → Kafka send    │
│  mark published / failed        │
└─────────────────────────────────┘
    │ (Kafka topic: edtech.domain.events)
    ▼
┌──────────────┐  ┌─────────────────────┐  ┌──────────────────┐
│ analytics    │  │ notifications       │  │ (future          │
│ consumer     │  │ consumer            │  │  consumers)      │
│ → ClickHouse │  │ → SMTP              │  │                  │
└──────────────┘  └─────────────────────┘  └──────────────────┘
```

`emit_event()` (`app/events/outbox.py`) — единственный способ породить событие. Функция принимает `event_type`, `aggregate_type`, `aggregate_id`, `actor_id`, `organization_id`, `workspace_id`, `department_id` и `payload`, создаёт `OutboxEvent` и добавляет в сессию. Если `event_type` не зарегистрирован в `EVENT_TYPES` — `ValueError`. Это контракт: неизвестные события нельзя создать случайно.

### 10.2. Event envelope

```json
{
  "event_id": "uuid (unique, stable)",
  "event_type": "lesson.published",
  "event_version": 1,
  "occurred_at": "2026-09-12T12:00:00Z",
  "actor_id": "uuid|null",
  "organization_id": "uuid|null",
  "workspace_id": "uuid|null",
  "department_id": "uuid|null",
  "aggregate_type": "lesson",
  "aggregate_id": "uuid",
  "payload": {}
}
```

Конверт стабилен и версионируется (`event_version`). `organization_id` — партиционный ключ Kafka (все события организации идут в одну партицию, сохраняя порядок). `department_id` — опциональный контекст затронутого департамента (добавлен позже; consumers толерантны к отсутствию поля). Payload не содержит пароли, JWT, токены, ответы учащихся, правильные ключи или rendered email с персональными данными.

### 10.3. Outbox publisher

`publish_pending_events()` (`app/events/publisher.py`) — фоновый цикл:

1. `SELECT` pending-события батчем (`kafka_outbox_batch_size`, default 100), сортировка по `created_at` (FIFO).
2. Создаёт `AIOKafkaProducer` с `acks="all"` и `enable_idempotence=True` — гарантия что сообщение не дублируется на уровне брокера.
3. Для каждого события: `send_and_wait()` в topic `edtech.domain.events`, key = `organization_id` (или `aggregate_id` fallback).
4. Успех → `status="published"`, `published_at=now()`.
5. Ошибка → `attempts += 1`, `last_error` (обрезано до 500 символов). После `MAX_PUBLISH_ATTEMPTS` (5) → `status="failed"`.
6. Отдельный `commit` для outbox — не в пользовательской транзакции.

Если Kafka-брокер недоступен при старте producer — все выбранные события получают инкремент `attempts`; при превышении лимита → `failed`. Пользовательский запрос не затрагивается.

### 10.4. Зарегистрированные типы событий

Все типы событий явно зарегистрированы в `EVENT_TYPES` (`app/events/outbox.py`) — это контракт, который предотвращает создание неизвестных событий:

**Organization & users:** `organization.created`, `user.invited`, `user.activated`, `user.updated`, `user.deleted`, `user.department_changed`, `user.role_assigned`, `user.role_revoked`

**Departments:** `department.created`, `department.updated`, `department.moved`, `department.archived`, `department.deleted`

**Courses & lessons:** `course.created`, `course.updated`, `course.deleted`, `course.assigned`, `lesson.created`, `lesson.updated`, `lesson.deleted`, `lesson.published`, `lesson.image_uploaded`, `lesson.block_order_changed`

**Assignments & attempts:** `assignment.created`, `attempt.started`, `attempt.answer_submitted`, `attempt.completed`

**Notifications:** `notification.requested`, `notification_template.updated`

**Operations:** (payload `ai.session.started`: `model`, `action_type`, `prompt_length`, `attachments_count`, `attachments` — только метаданные; `ai.session.completed`: `status`, `action_type`, токены, `turns`, `actions_count`; `ai.proposal.*`: `session_id`, `lesson_id`, `action_type`, `operation`, `block_type`; `ai.practice.completed`: `conversation_id`, `lesson_id`, `questions`. Тексты промптов, ответов сотрудников и предложений редактора в события не попадают) `csv_import.started`, `csv_import.completed`, `audit.action_recorded`, `subscription.viewed`, `lesson.review_submitted`, `ai.session.started`, `ai.session.completed`, `ai.proposal.created`, `ai.proposal.applied`, `ai.proposal.rejected`, `ai.practice.completed`

**Workspaces:** `workspace.created`, `workspace.member_added`, `workspace.member_updated`, `workspace.deleted`, `workspace.invited`

### 10.5. Event consumers

Два Kafka-consumer'а обрабатывают события асинхронно, каждый со своим `group_id` и логикой:

#### Analytics consumer (`analytics_consumer_loop`)

- `group_id="edtech-analytics"`, topic `edtech.domain.events`.
- Десериализует JSON, валидирует обязательные поля envelope (`event_id`, `event_type`, `occurred_at`, `aggregate_type`, `aggregate_id`). Malformed-события skip'аются с warning'ом, не крашат consumer.
- In-process дедупликация по `event_id` (`seen_event_ids` set, очищается при >10 000 или при ошибке).
- Батчит в память (до 500 событий / 5с) и batch-insert в ClickHouse (`ReplacingMergeTree`, ORDER BY `event_id` — дубликаты коллапсируют при merge).
- `enable_auto_commit=False`: commit только после успешного insert. При ошибке insert — не commit, сообщения будут redelivered (at-least-once). Батч и dedup-set очищаются для повторной обработки.
- ClickHouse недоступен → consumer логирует ошибку, ждёт `clickhouse_batch_interval`, повторяет. Пользовательские запросы не затрагиваются.

#### Notifications consumer (`notifications_consumer_loop`)

- `group_id="edtech-notifications"`, topic `edtech.domain.events`.
- Слушает только события `notification.requested` (event-driven триггер для отправки email).
- Извлекает `email_task_id` из payload, вызывает `process_pending_emails(task_id=...)` — отправляет письмо через SMTP.
- `enable_auto_commit=False`: commit после обработки каждого сообщения.
- Ошибка обработки → логирование, sleep, continue (не коммитит — сообщение будет redelivered).

### 10.6. Event-driven pipeline уведомлений

Полный цикл отправки email — полностью event-driven:

```
1. Бизнес-операция (например, assignment.created)
   │
   ├─ 2. enqueue_email()
   │    ├─ создаёт EmailTask в PostgreSQL (той же транзакцией)
   │    ├─ фиксирует snapshot шаблона в payload (не зависит от будущих правок)
   │    └─ emit_event("notification.requested", payload={email_task_id})
   │
   ▼  (commit транзакции)
   │
3. outbox_publisher → Kafka: notification.requested
   │
   ▼
4. notifications_consumer → читает notification.requested
   │  ├─ извлекает email_task_id
   │  └─ process_pending_emails() → SMTP отправка
   │
   ▼
5. EmailTask.status → "sent" / "failed" (с retry/backoff)
```

Если SMTP недоступен — `email_worker_loop` (отдельный worker) также опрашивает pending-задачи с retry (max 3 попытки, backoff 30с). Два пути доставки (event-triggered и poll-based) обеспечивают надёжность: даже если Kafka-сообщение потеряно, poll-based worker всё равно отправит письмо.

Шаблон может быть `enabled: false` — тогда `enqueue_email` создаёт задачу со статусом `suppressed` (без event'а), и письмо не отправляется. Это позволяет администратору отключать отдельные типы уведомлений.

### 10.7. Event-driven аналитика

ClickHouse — read model, питаемая событиями. Каждый domain event (создание урока, назначение, ответ, завершение попытки и т.д.) через outbox → Kafka → analytics consumer попадает в ClickHouse. Аналитические endpoints читают ClickHouse (eventual consistency) или PostgreSQL (для точных счётчиков progress/score).

ClickHouse-схема: таблица `events` (`ReplacingMergeTree`, ORDER BY `event_id`) — дубликаты коллапсируют при merge. Колонки: `event_id`, `event_type`, `event_version`, `occurred_at`, `actor_id`, `organization_id`, `department_id`, `aggregate_type`, `aggregate_id`, `payload` (JSON-строка).

Это позволяет делать ad-hoc аналитические разрезы по любым полям envelope без дополнительной инфраструктуры — все факты уже в ClickHouse.

### 10.8. Delivery guarantees

| Свойство | Гарантия |
|---|---|
| Atomicity | Состояние + событие + audit record сохраняются в одной PostgreSQL-транзакции. Rollback не оставляет ни события, ни аудита. |
| Delivery | At-least-once через outbox publisher. Kafka producer — `acks="all"`, `enable_idempotence=True`. |
| Ordering | Key = `organization_id` → события одной организации идут в одну Kafka-партицию, сохраняя порядок. |
| Dedup | Consumers идемпотентны по `event_id`: ClickHouse — `ReplacingMergeTree` + in-process set; notifications — по `email_task_id`. |
| Retry | Publisher: max 5 попыток → `failed`. Email: max 3 попытки, backoff 30с. CSV: stale recovery через 10 мин. |
| Failure isolation | Отказ Kafka, ClickHouse или SMTP не откатывает пользовательскую транзакцию и не блокирует HTTP-запрос. |
| DLQ | Topic `edtech.domain.dlq` для сообщений, превысивших лимит попыток (инфраструктурная политика). |

### 10.9. Audit log и события

Audit record (`AuditRecord`) — отдельная transactional business record, не заменяется ClickHouse. Создаётся в той же транзакции, что и бизнес-изменение + outbox event. Audit также эмитит собственное событие `audit.action_recorded` (если downstream-системам нужно реагировать на аудируемые действия).

Связь по `request_id`: каждый HTTP-запет получает UUID в `_request_id_middleware`, который прокидывается в audit records и логи — позволяет трассировать полный путь действия через все слои.

### 10.10. Что это даёт продукту

- **Развязка**: HTTP-запрос возвращает быстро; тяжёлые side-эффекты (email, аналитика) — асинхронно.
- **Надёжность**: событие не теряется между commit и Kafka (outbox). Consumer не ломает основной workflow при сбое.
- **Наблюдаемость**: каждое действие оставляет event в Kafka + audit record в PostgreSQL + fact в ClickHouse — три независимых следа.
- **Расширяемость**: новый consumer (например, webhook-notifier или ML-pipeline) добавляется как новый `group_id` на тот же topic — без изменения domain-кода.
- **Воспроизводимость**: published `LessonVersion` и `Attempt` неизменяемы; события на pinned-версии воспроизводимы.

---

## 11. Background workers

5 конкурентных лупов в `app/infrastructure/workers/runner.py`:

| Worker | Назначение |
|---|---|
| `outbox_publisher_loop` | Публикация pending outbox events в Kafka |
| `email_worker_loop` | Отправка писем с retry/backoff (max 3 попытки, 30с backoff) |
| `notifications_consumer_loop` | Kafka → SMTP |
| `csv_import_worker_loop` | Обработка CSV jobs (восстановление stale jobs через 10 мин) |
| `analytics_consumer_loop` | Kafka → ClickHouse батчами (500 events / 5с), in-process дедуп по `event_id` |

ClickHouse schema: `ReplacingMergeTree` keyed by `event_id` — duplicates collapsed at merge time.

---

## 12. Analytics

Источник истины для progress и score — PostgreSQL. ClickHouse — read model для аналитики.

Метрики:
- Активные сотрудники, уроки по статусам, назначения, завершённые.
- Средний progress, средний accuracy (по проверяемым блокам).
- Детализация по employee для урока.
- Рейтинг (tenant scope, стабильный tie-breaker: `completed_at`, затем `user_id`).
- Свёртки по департаментам и поддеревьям.
- CSV-отчёт с колонкой `department_path`.

Правила:
- `progress_percent` = завершённые блоки / общее × 100.
- `accuracy_percent` — по проверяемым вопросным блокам; уроки без вопросов не дают искусственный accuracy.
- `completed` фиксируется только сервером.
- Analytics endpoints допускают eventual consistency ClickHouse.

---

## 13. Audit log

Неизменяемый журнал бизнес-действий. Запись создаётся в той же транзакции, что и бизнес-изменение + outbox event.

Фиксируемые действия: создание/изменение/архивация/удаление департаментов, курсов, уроков, версий; назначения; приглашения/активации/изменения пользователей; выдача/отзыв ролей; изменение шаблонов; административный экспорт; события AI-ассистента (`ai.session.started`, `ai.session.completed`, `ai.proposal.created/applied/rejected`, `ai.practice.completed`).

Запись содержит: `actor_user_id`, `actor_type` (user/system), `action`, `target_type`, `target_id`, `occurred_at`, `request_id`, `changes` (allowlisted before/after), `department_scope_ids`.

Не включается в аудит: пароли, токены, ответы учащихся, правильные ключи, rendered email body.

**AI-сессии:** при старте сессии пишется audit-запись `ai.session.started` (`target_type=ai_session`) в той же транзакции, что и `AiSession` + outbox event. В `metadata` — `model`, `action_type` и метаданные вложений `[{name, kind, size_bytes}]`: отправка файлов во внешнюю LLM — выход данных организации наружу, поэтому прослеживается. Содержимое файлов и текст промптов в аудит не попадает. Действия агента аудируются как обычно — через service-функции, которые он вызывает (с `actor_id` админа). Завершение сессии — `ai.session.completed` (`status`, `action_type`, токены, `turns`, `actions_count`). Жизненный цикл предложений AI-редактора: `ai.proposal.created` / `ai.proposal.applied` / `ai.proposal.rejected` (`target_type=ai_proposal`, `actor` — тот, кто создал / подтвердил / отклонил; в `metadata` только `lesson_id`, `action_type`, `operation`, `block_type`). Завершение тренировки сотрудником — `ai.practice.completed` (`lesson_id`, число вопросов; ответы сотрудника не пишутся). Каждая запись аудита и каждое событие создаются в той же транзакции, что и изменение; само применение — обычные `lesson.block_added` / `lesson.block_updated` с событием `lesson.updated`.

`GET /audit-log` — фильтры по периоду, actor, action, target; cursor-пагинация `(occurred_at, id)`; tenant и department scope проверяются.

---

## 14. Notification templates

Администратор может настраивать тексты системных писем: `onboarding_invite` и `assignment_created`.

- Tenant-scoped: override создаётся при первом изменении; системные defaults используются по умолчанию.
- Переменные: typified allowlist (`{{ employee_first_name }}`, `{{ organization_name }}`, `{{ activation_url }}`, `{{ lesson_title }}`, `{{ due_at }}`). Рендерер не исполняет выражения, функции, циклы.
- HTML санитизируется allowlist-политикой.
- `enabled: false` → подавленные задачи сохраняются, но не отправляются.
- При enqueue фиксируется snapshot шаблона; более позднее редактирование не влияет на поставленную задачу.
- Optimistic concurrency через `version`.
- Preview на синтетических данных без отправки.

---

## 15. Безопасность

- Пароли — Argon2 hash; никогда не логируются.
- JWT (HS256): access 60 мин, refresh 14 дней. Secret — из env; в production проверяется что не dev-default.
- Onboarding token — hashed, TTL 72ч, одноразовый.
- Rate limit на auth-эндпоинты (10/мин).
- Security headers: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`; HSTS на HTTPS (production по умолчанию), опциональный редирект HTTP→HTTPS; `Cache-Control: no-store` для ответов API (§22).
- Request-id correlation для аудита и логирования.
- Uploads: magic-bytes идентификация (PNG, JPEG, GIF, WebP); лимит 5 MB; SHA-256 checksum.
- AI-вложения: тип картинок по magic-bytes, whitelist расширений документов, лимиты числа/размера файлов, проверка capabilities модели; содержимое вложений в промпте помечено как данные.
- Video URLs: только HTTPS; whitelist провайдеров.
- SQL — только через ORM bindings; parameterized queries.
- CORS, secrets — через environment variables.
- Кросс-tenant доступ через workspace проверяется отдельно для read/write/assign.

---

## 16. Конфигурация

Все настройки — через environment variables (`.env`). См. `.env.example`.

| Группа | Ключевые переменные |
|---|---|
| App | `ENVIRONMENT`, `DEBUG`, `API_PREFIX` (`/api/v1`), `CORS_ORIGINS` |
| PostgreSQL | `DATABASE_URL` (asyncpg), pool size/overflow |
| Redis | `REDIS_URL` |
| JWT | `JWT_SECRET`, `JWT_ACCESS_TOKEN_EXPIRE_MINUTES`, `JWT_REFRESH_TOKEN_EXPIRE_DAYS` |
| Kafka | `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_TOPIC_DOMAIN_EVENTS` |
| ClickHouse | `CLICKHOUSE_HOST`, `CLICKHOUSE_PORT` (9000), `CLICKHOUSE_DATABASE` |
| SMTP | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_USE_TLS` |
| Departments | `DEPARTMENTS_MAX_DEPTH` (10), `DEPARTMENTS_MAX_PER_ORG` (500) |
| CSV | `CSV_MAX_FILE_SIZE_BYTES` (5 MB), `CSV_MAX_ROWS` (10000), `CSV_AUTO_CREATE_DEPARTMENTS` |
| Images | `LESSON_IMAGE_MAX_FILE_SIZE_BYTES` (5 MB), `LESSON_IMAGE_STORAGE_PATH` |
| AI-агент | `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL` (`gpt-6-luna`), `AI_AVAILABLE_MODELS`, `AI_MODEL_CAPABILITIES` (JSON), `AI_MAX_TURNS`, `AI_MAX_TOKENS`, `AI_TEMPERATURE`, `AI_REQUEST_TIMEOUT`, `AI_ATTACHMENTS_MAX_FILES` (5), `AI_ATTACHMENT_MAX_FILE_SIZE_BYTES` (10 MB), `AI_ATTACHMENT_MAX_TEXT_CHARS` (50000), `AI_LESSON_CONTEXT_MAX_CHARS` (20000), `AI_HISTORY_TURNS` (6), `AI_ANALYTICS_MAX_ROWS` (30), `AI_LEARNER_MAX_TURNS` (6) |
| Rate limit | `RATE_LIMIT_ATTEMPTS` (10), `RATE_LIMIT_WINDOW_SECONDS` (60) |
| Workers | `WORKER_POLL_INTERVAL`, `EMAIL_MAX_RETRIES` (3), `EMAIL_RETRY_BACKOFF_SECONDS` (30) |
| Onboarding | `ONBOARDING_TOKEN_TTL_HOURS` (72), `PUBLIC_BASE_URL` |
| Веб-клиент (PWA) | `APP_VERSION`, `MIN_CLIENT_VERSION`, `STATIC_DIR`, `HTTPS_REDIRECT`, `HSTS_MAX_AGE_SECONDS` (§22) |

В production `JWT_SECRET` должен быть установлен в реальный секрет (валидируется при `ENVIRONMENT=production`).

---

## 17. Деплой

### Docker Compose

```bash
docker compose up -d --build
```

Сервисы:

| Сервис | Порт | Назначение |
|---|---|---|
| `api` | 8000 | Litestar REST API (`/api/v1`) |
| `workers` | — | Outbox publisher, email sender, notifications consumer, CSV import, analytics consumer |
| `postgres` | 5432 | Source of truth |
| `kafka` | 9092 | Domain events |
| `clickhouse` | 8123/9000 | Analytics read model |
| `redis` | 6379 | Rate limiting / cache |
| `zookeeper` | 2181 | Kafka coordination |

Миграции применяются автоматически при старте `api` (`alembic upgrade head`).

Health check: `GET http://localhost:8000/api/v1/health`

### CI

GitHub Actions (`build.yml`): build & push Docker image на push в `dev`, `main`, `prod`. Образ: `b2b-edtech-backend`.

---

## 18. Тесты

```bash
uv run pytest
```

Покрытие:
- Unit: progress, score, versioning, permissions, tenant context, CSV path parsing, block validation.
- Integration (PostgreSQL): миграции, транзакции, repositories, дерево департаментов, advisory lock.
- API: регистрация, login, employee CRUD, CSV job, lessons, assignments, attempts.
- Authorization matrix: каждая роль, scope организации/департамента, чтение и запись, прямой доступ по UUID, отсутствие доступа.
- Events: каждый write use case эмитит событие в той же транзакции; contract-тест envelope; повторная доставка не дублирует.
- CSV: malformed headers, duplicates, partial errors, path resolution.
- Security: MDX sanitization, upload limits, onboarding token reuse.
- AI: стриминг агента с моками LLM; выбор модели; извлечение текста из pdf/docx/xlsx/pptx/csv; capabilities моделей и отказ по неподдерживаемому типу вложения; разбор JSON/multipart запроса (`tests/test_ai_agent.py`, `tests/test_ai_attachments.py`); сценарии ассистента — контракт `action_type`, права и scope, конспект 5–7 пунктов, тренажёр из трёх вопросов, рекомендации в рамках назначений, редактор с подтверждением, аналитическая сводка, приватность сессий (`tests/test_ai_scenarios.py`, HTTP-уровень — `tests/test_ai_scenarios_api.py`).
- Офлайн-пакеты уроков: состав, ресурсы, отсутствие ключей ответов, изоляция, ETag (`tests/test_offline_packages.py`).
- Веб-клиент: раздача статики, политика кэша, SW/манифест, HTTPS/HSTS, версия и совместимость клиента (`tests/test_web_delivery.py`).

---

## 19. Локальная разработка

```bash
uv sync
cp .env.example .env       # отредактируйте при необходимости
alembic upgrade head
uvicorn main:app --reload
python -m app.infrastructure.workers   # отдельным процессом
```

Для тестов с PostgreSQL: `TEST_DATABASE_URL` указывает на `edtech_test` (создаётся и мигрируется автоматически).

---

## 20. Кодинг-конвенции и правила

### Технологические границы

- Не вводить новый фреймворк, ORM, брокер или платёжный SDK без обоснованной необходимости.
- Не передавать роли или tenant-контекст как доверенные значения от клиента (JWT идентифицирует пользователя; реальный контекст проверяется в БД).
- Изменяющие операции — понятные границы транзакций. Сначала состояние в PostgreSQL, затем событие через transactional outbox.
- Повторный запрос не должен создавать дубликаты: уникальные ограничения и idempotency keys.

### Слои

- Route handlers — тонкие: parsing → principal → service → DTO.
- Бизнес-правила — в services; доступ к данным — через SQLAlchemy.
- DTO не смешиваются с persistence models.
- Списки — пагинация, стабильная сортировка, явные лимиты.
- p95 ≤ 1 с для CRUD/read; тяжёлые операции — асинхронно.

### Domain invariants

1. Каждая tenant-owned запись имеет явный `organization_id`.
2. Запрос к tenant-owned данным фильтруется по tenant до бизнес-операции.
3. Cross-org доступ — только через workspace membership с явными правами.
4. Редактирование опубликованного урока создаёт новую `LessonVersion`; завершённые попытки не меняются.
5. `Assignment` → урок; `Attempt` → конкретная версия. Прогресс и score вычисляются из этих связей.
6. Опубликованная версия неизменяема.
7. `correct_option_key` никогда не отдаётся клиенту.
8. Audit record создаётся атомарно с бизнес-изменением и outbox event.

### Безопасность и приватность

- Не логировать пароли, JWT, секреты, токены, ответы учащихся, лишние персональные данные.
- Проверять размер и magic-bytes загружаемых файлов; не доверять расширению.
- Parameterized queries / ORM bindings только.
- Логи: correlation/request id, actor/tenant context без секретов, длительность, результат.
- Конфигурация и secrets — только через environment variables.

### Definition of Done

Для новой функции:

1. API-контракт и permission matrix реализованы.
2. PostgreSQL schema/migrations, constraints и tenant indexes.
3. Write use case имеет транзакцию и outbox event.
4. Тесты: success path, validation error, forbidden/not found, повтор/idempotency.
5. Ошибки не раскрывают секреты и cross-tenant existence.
6. Background work не блокирует HTTP request.
7. OpenAPI и README отражают фактический контракт.
8. Поведение опубликованных версий и прошлых попыток воспроизводимо.
9. Lint/type checks и тесты в чистом окружении.

При неоднозначности — сохраняй tenant isolation, auditability и воспроизводимость попыток. Не угадывай скрытую бизнес-логику: вынеси допущение в контракт или задай вопрос.

---

## 21. AI-ассистент (MVP): общая спецификация Frontend и Backend

Источник истины для обеих сторон. Реализация — `app/ai/`; машиночитаемая часть контракта — `GET /ai/scenarios`. Стиль — Notion AI: один чат/панель в продукте, действие выбирается параметром `action_type`, результат приходит потоком.

### 21.1. Матрица сценариев

| Направление | MVP (реализовано) | Post-MVP (не входит) |
|---|---|---|
| Помощь по уроку — Q&A | Ответы по открытому уроку и всем назначенным сотруднику опубликованным урокам; пояснение сложных терминов простыми словами | Поиск во внешних Confluence / Google Drive без импорта в LMS |
| Конспекты — Summary | «Краткая выжимка урока»: TL;DR в 5–7 буллитах по тексту открытого микроурока | PDF-шпаргалки, экспорт в мессенджеры |
| Тренажёр | «Проверь меня по уроку»: три открытых вопроса по очереди, комментарий к каждому ответу | Голосовые ролевые тренажёры; влияние чата на официальный рейтинг/прогресс |
| Редактор уроков (admin) | Улучшить / сократить текстовый блок; сгенерировать блок по теме (текст, вопрос с четырьмя вариантами, карточка-определение) | Полная автосборка многомодульного курса с картинками без участия автора |
| Рекомендации | По запросу «Что мне поучить дальше?» — выбор из назначенных незавершённых уроков с учётом дедлайнов | Автоназначение курсов в обход администратора |
| Аналитика (admin) | Ответы по текстовой сводке: кто отстаёт, средний процент правильных ответов по уроку | Сложные графики и дашборды внутри чата |

Автозаполнение полей, перевод и прочие широкие сценарии в MVP **не входят** (отдельное решение).

### 21.2. Запрос и `action_type`

`POST /ai/execute` — JSON или `multipart/form-data` с одними и теми же полями:

| Поле | Тип | Назначение |
|---|---|---|
| `action_type` | enum | Что сделать. По умолчанию `agent` (свободный admin-агент — прежнее поведение) |
| `prompt` | string ≤ 10 000 | Текст пользователя; обязательность зависит от `action_type`. Пустая строка = нет значения |
| `lesson_id` | uuid | Урок, на котором открыт ассистент |
| `block_id` | uuid | Целевой текстовый блок (`improve_text`, `shorten_text`) |
| `block_type` | enum | Тип генерируемого блока (`generate_block`): `text`, `question_single`, `definition_card` |
| `conversation_id` | uuid | Продолжить беседу (`lesson_qa`, `analytics_qa`, `practice`) |
| `model` | string | Только admin; из `GET /ai/models` |
| `files` | multipart | Только `agent` и `generate_block` (admin) |

| `action_type` | Кто | Обязательно | Опционально | Беседа |
|---|---|---|---|---|
| `lesson_qa` | любой авторизованный | `prompt` | `lesson_id`, `conversation_id` | да |
| `lesson_summary` | любой | `lesson_id` | — | нет |
| `practice` | любой | старт: `lesson_id`; ответ: `conversation_id` + `prompt` | — | да |
| `recommend` | любой | — | `prompt` (по умолчанию «Что мне поучить дальше?») | нет |
| `improve_text` | admin | `lesson_id`, `block_id` | `prompt` (пожелание автора) | нет |
| `shorten_text` | admin | `lesson_id`, `block_id` | `prompt` | нет |
| `generate_block` | admin | `lesson_id`, `prompt` (тема), `block_type` | файлы | нет |
| `analytics_qa` | admin | `prompt` | `conversation_id` | да |
| `agent` | admin | `prompt` | файлы | нет |

Ошибки до открытия потока: `403` (чужая роль), `404` (урок не назначен / чужой tenant / чужая беседа), `409` (тренировка уже завершена), `422` (нет обязательного поля, лишнее поле, неизвестный `action_type`, вложения там, где не принимаются, `model` у не-admin).

**Решение по `action_type` для блоков:** тестовый вопрос и карточка-определение **не** получают отдельных значений enum. Единый `action_type = generate_block` + параметр `block_type` ∈ {`text`, `question_single`, `definition_card`}. Расширение набора блоков = расширение `GeneratedBlockType`, enum `action_type` не меняется. Вопрос — всегда `question_single` ровно с 4 вариантами (ключи `a`–`d`, один верный, порядок перемешивается сервером).

### 21.3. SSE-события

Прежние события сохранены. Итоговый набор:

| Событие | Данные |
|---|---|
| `session_started` | `session_id`, `conversation_id`, `action_type`, `model`, `attachments` |
| `thinking` | `{text}` — токены ответа ассистента (для не-потоковых сценариев — один фрагмент) |
| `tool_call` / `tool_result` | как раньше (`lesson_qa`, `agent`) |
| `proposal` | предложение редактора (см. 21.5) |
| `error` | `{message}` |
| `done` | `session_id`, `conversation_id`, `action_type`, `summary` (полный текст ответа), `result` (структурные данные сценария или `null`), `actions_count`, `total_tokens`, `turns` |

Статичные тексты, формируемые сервером («Вопрос 1 из 3: …», сообщение об окончании тренировки, «нет незавершённых уроков»), — на русском; для локализации FE использует структурное поле `done.result`.

`done.result` по сценариям:

- `lesson_summary`: `{lesson_id, title, bullets: [string]}` (5–7 элементов; пустой список, если у урока нет текста).
- `practice`: `{total: 3, answered, finished, step, question}` — `step` и `question` равны `null`, когда тренировка завершена.
- `recommend`: `{unfinished_total, recommendations: [{rank, assignment_id, lesson_id, title, status, due_at, is_required, overdue, progress_percent}]}`.
- `analytics_qa`: `{summary: {...}}` — структурная форма сводки (21.6).
- `improve_text` / `shorten_text` / `generate_block`: `{proposal: {...}}`.

### 21.4. Сценарии сотрудника

Общие правила: ассистент работает **только с уроками, назначенными вызывающему** (не `revoked`, урок опубликован), по версии, закреплённой назначением. Чужие и неназначенные уроки → `404`. Блоки с вопросами теста в модель **не передаются** (правильные ответы не должны утекать через ассистента); модель получает текст, карточки-определения и ссылки на видео. Текст урока усекается до `AI_LESSON_CONTEXT_MAX_CHARS`. Содержимое уроков и ответы сотрудника помечены в промптах как данные, а не инструкции.

- **Q&A (`lesson_qa`).** Открытый урок встроен в системный промпт; остальные назначенные уроки модель получает tools `list_my_lessons` / `get_my_lesson_text` (только свои назначения, `actor_id` берётся из сессии). Ответы строятся по урокам; если ответа в уроках нет — ассистент так и говорит; сложные термины объясняет простыми словами. Беседа: следующий вызов с `conversation_id` воспроизводит последние `AI_HISTORY_TURNS` обменов. Любой другой tool, названный моделью, не выполняется.
- **Конспект (`lesson_summary`).** Модель возвращает JSON-список; сервер проверяет и форматирует: 5–7 пунктов (больше 7 — обрезается, меньше 5 — повтор запроса, затем `error`). Ответ: `**TL;DR**` + маркированный список.
- **Тренажёр (`practice`).** Старт (`lesson_id`): сервер получает от модели ровно 3 открытых вопроса, сохраняет их в `AiSession.state` и задаёт первый. Каждый следующий вызов (`conversation_id` + `prompt` = ответ): модель комментирует ответ по тексту урока (потоком), затем **сервер** добавляет следующий вопрос или завершает тренировку. Порядок и число вопросов определяет сервер, не модель. После завершения новый ответ → `409`. Тренажёр **не создаёт** `Attempt`/`AttemptAnswer` и не влияет на progress, score, рейтинг и достижения.
- **Рекомендации (`recommend`).** Кандидаты — назначения вызывающего со статусом `assigned`/`in_progress`. Сервер сортирует детерминированно и берёт первые 3: срок по возрастанию (просроченные — первыми), уроки без срока — в конце; при равенстве — обязательные раньше, начатые раньше, более ранние назначения раньше. Модель только формулирует пояснения к уже выбранным урокам; список в `done.result` формирует сервер, поэтому рекомендация вне назначений невозможна. Нет кандидатов → статичное сообщение без обращения к модели. Автоназначения нет.

### 21.5. Редактор уроков (admin) и подтверждение автора

1. Запрос (`improve_text` / `shorten_text` / `generate_block`) **ничего не меняет** в уроке. Сервер сохраняет `AiProposal` (`pending`) и шлёт событие `proposal`: `{proposal_id, session_id, lesson_id, action_type, operation, block_id, block_type, before, payload, status, created_at, resolved_at}`. Для `replace_block` `before` — прежний payload блока, `payload` — новый; для `add_block` `before = null`.
2. Автор смотрит результат и вызывает `POST /ai/proposals/{id}/apply` или `/reject`.
3. `apply` идёт через сервис уроков: `replace_block` → `update_block` (блок опубликованной версии отображается на блок draft по позиции, создаётся новый draft — опубликованная версия неизменяема), `add_block` → `add_block`. Работают санитизация, `draft_revision`, audit (`lesson.block_updated` / `lesson.block_added`), outbox `lesson.updated`. Ответ: `{proposal, block: {id, type, position}, draft_revision}`. Публикация новой версии — по-прежнему отдельное действие автора.
4. `409`: предложение уже применено/отклонено, либо блок изменился после предложения (сравнение с `before`) — автор не теряет ручные правки. Чужой tenant → `404`.
5. `improve_text`/`shorten_text` работают только с блоком типа `text`; `shorten_text` принимает результат, только если он короче оригинала (иначе один повтор, затем `error`). Результат проходит ту же валидацию и bleach-санитизацию, что и ручной ввод.
6. Свободный admin-агент (`agent`) остаётся отдельным режимом и по-прежнему применяет действия сразу (как задумано для автоматизации); подтверждаемое редактирование — только перечисленные сценарии редактора.

### 21.6. Аналитика (admin): состав сводки и права

Модель отвечает **только по текстовой сводке**, которую строит сервер (`app/ai/analytics_summary.py`), и не видит таблиц БД. Состав:

- организация: активные сотрудники, назначения, завершённые (и %), просроченные незавершённые, средний прогресс, средняя доля правильных ответов;
- по урокам (до `AI_ANALYTICS_MAX_ROWS`, по убыванию числа назначений): назначено, завершено (%), **средний процент правильных ответов** (по завершённым попыткам);
- «кто отстаёт» (до `AI_ANALYTICS_MAX_ROWS`): сотрудники с незавершёнными назначениями, у которых прошёл `due_at` — имя, департамент, число просроченных, на сколько дней просрочено самое старое, до трёх названий уроков.

Права и приватность: доступ только у роли `admin` (в MVP без department-scope у `department_manager`); данные ограничены tenant'ом; в сводку не попадают email, ответы на отдельные вопросы и персональные баллы сотрудников — только агрегаты и факт просрочки. Персональные результаты по запросу «покажи ответы Иванова» ассистент не раскрывает — их в сводке нет. Сводка уходит во внешнюю LLM: факт сессии фиксируется в audit (`ai.session.started`, `action_type=analytics_qa`).

### 21.7. Приватность и безопасность

- Учебные чаты сотрудников видны только автору: `GET /ai/sessions[/{id}]` не показывает их администратору. Админ видит свои и admin-сессии организации (`agent`, редактор, аналитика).
- `conversation_id` действует только для автора и того же `action_type`; иначе `404`.
- Сотрудник не выбирает модель (`422`); вложения сотрудникам недоступны.
- Каждый запрос — `AiSession` + audit + outbox: `ai.session.started` и `ai.session.completed` (с `action_type`); дополнительно `ai.proposal.created/applied/rejected` у редактора и `ai.practice.completed` у тренажёра. В аудит и события не попадают промпты, ответы сотрудников и текст предложений — только идентификаторы и метаданные.
- Содержимое вложений, уроков, ответов и сводки в промптах — данные, не инструкции.
- Лимитов частоты запросов к ассистенту нет (rate limit действует только на auth); для сотрудников стоит добавить отдельно перед массовым запуском.

### 21.8. Критерии приёмки и где они проверяются

| Критерий | Проверка |
|---|---|
| Все шесть направлений проверены на примерах | `tests/test_ai_scenarios.py` (`TestLessonQa`, `TestSummary`, `TestPractice`, `TestEditor`, `TestRecommend`, `TestAnalytics`), `tests/test_ai_scenarios_api.py` |
| Конспект — 5–7 буллитов | `TestSummary` (6 → 6; 10 → 7; 3 → повтор → ошибка), `TestPureHelpers.test_bullets_bounds` |
| Тренажёр — три вопроса по очереди | `TestPractice.test_three_questions_in_turn_with_comment_each` |
| Рекомендации не выходят за назначения | `TestRecommend` (чужие, завершённые и отозванные назначения исключены; порядок по дедлайну) |
| Редактор не меняет урок без подтверждения | `TestEditor` (после генерации блок и версии не изменились; изменение — только после `apply`; `reject` и повторный `apply` → без изменений / `409`) |
| Post-MVP не расширяет объём | Нет внешнего поиска, экспорта, голоса, влияния на рейтинг, автоназначения, автосборки курсов, автозаполнения и перевода |

### 21.9. Открытые вопросы (вне MVP)

- Отдельный rate limit и квоты токенов на сотрудников.
- Department-scope аналитики для `department_manager` и персональные результаты сотрудников в сводке.
- Редактирование блоков других типов (определения, вопросы) через `improve_text`.

---

## 22. Офлайн-режим, часть 1: доставка веб-клиента (PWA) — серверная часть

Контракт между FE и BE для запуска предзагруженного приложения без сети. Здесь — только то, за что отвечает backend; матрица устройств/браузеров, регистрация Service Worker, app shell, `navigator.storage.estimate()` и проверки Airplane Mode — задачи Frontend (backend их не определяет и не проверяет).

### 22.1. Что отдаёт backend

Если задан `STATIC_DIR` (каталог со сборкой FE: `index.html`, `sw.js`, `manifest.webmanifest`, `assets/…`, иконки), API раздаёт клиент с **того же origin**, что и `/api/v1`. Один origin — Service Worker имеет scope `/` и не нужен CORS. При пустом `STATIC_DIR` backend — только API, а клиент раздаётся отдельным хостингом, который обязан соблюдать политику 22.2.

Правила раздачи (`app/web/static.py`):

- без токена: клиент должен загружаться до логина; API остаётся под JWT;
- `GET`/`HEAD`; `ETag` на каждом файле, `If-None-Match` → `304`;
- путь без расширения, которого нет в сборке (`/lessons/42`), → `index.html` (маршруты SPA); путь с расширением, которого нет (`/assets/x.js`), → **JSON 404**, никогда не HTML — иначе Service Worker закэширует HTML под видом скрипта;
- `/api/v1/*` без совпавшего маршрута → JSON 404, не `index.html`;
- защита: `..`, `%2e%2e`, обратные слэши и файлы с точкой в начале (`.env`) → `404`.

### 22.2. Политика кэширования (согласована для BE и FE)

| Ресурс | `Cache-Control` | Дополнительно |
|---|---|---|
| `index.html`, SPA-маршруты | `no-cache` | — |
| Service Worker: `sw.js`, `service-worker.js` (по имени файла, в любом каталоге) | `no-cache` | `Service-Worker-Allowed: /`, `Content-Type: text/javascript` |
| Манифест: `manifest.webmanifest`, `manifest.json` | `no-cache` | `Content-Type: application/manifest+json` |
| `assets/*` (сборка с хешем в имени) | `public, max-age=31536000, immutable` | — |
| Остальное (иконки, шрифты…) | `no-cache` | ревалидация по `ETag` |
| Любой ответ `/api/v1/*` | `no-store` (если эндпоинт не задал свою политику) | HTTP-кэш и SW не должны воспроизводить устаревшие данные |

Требование к сборке FE: всё, что лежит в `assets/`, имеет хеш в имени файла (иначе `immutable` закрепит старую версию). Service Worker не должен кэшировать `sw.js` и `index.html` без ревалидации; список precache FE формирует по ревизиям файлов сборки.

### 22.3. HTTPS

- `Strict-Transport-Security: max-age=31536000; includeSubDomains` на HTTPS-ответах: по умолчанию в `production`, настраивается `HSTS_MAX_AGE_SECONDS` (`0` — выключено).
- `HTTPS_REDIRECT=true` — `308` с HTTP на HTTPS (кроме `/api/v1/health`, чтобы пробы оставались по HTTP).
- За TLS-терминирующим прокси схему определяет uvicorn по `X-Forwarded-Proto`; для этого прокси должен входить в `FORWARDED_ALLOW_IPS` (по умолчанию доверяется только `127.0.0.1`). Без этого приложение считает запросы HTTP, и HSTS/редирект не сработают корректно.
- Service Worker работает только в защищённом контексте: `https://` (или `localhost` при разработке).

### 22.4. Версионирование и совместимость клиента с API

| Механизм | Описание |
|---|---|
| `X-App-Version` | Заголовок любого ответа: релиз backend (`APP_VERSION`, в образ передаётся build-arg, по умолчанию `dev`) |
| `GET /api/v1/version` | Публичный. `{app_version, api_version: "v1", min_client_version \| null, server_time}`. Клиент вызывает при старте онлайн и после обновления SW |
| `X-Client-Version` | Заголовок запроса: версия сборки FE (числа через точку, `1.4.0`). FE шлёт его во все вызовы API |
| `MIN_CLIENT_VERSION` | Минимально поддерживаемая сборка FE. Пусто — проверки нет |
| `426 CLIENT_OUTDATED` | Ответ на вызов API из сборки старее минимальной: `{code, min_client_version, request_id, …}` + `X-Min-Client-Version`. Клиент должен показать «обновите приложение» и запустить обновление SW |

Правила: сравнение числовое по компонентам (`1.10` > `1.9`, недостающие компоненты = 0); отсутствующий или нечитаемый `X-Client-Version` **не блокируется** (curl, Swagger, интеграции); `/version`, `/health`, `/schema` и статика не блокируются никогда — устаревший клиент всегда может скачать обновление и узнать требования. CORS разрешает любые заголовки запроса и открывает `X-App-Version`, `X-Min-Client-Version` для чтения из браузера.

Порядок выкладки (контракт на обновление): 1) выкатить новый backend, обратно совместимый с прошлой сборкой FE; 2) выкатить сборку FE (`STATIC_DIR`) — браузер увидит новый `sw.js` через ревалидацию, установит и активирует по решению FE; 3) только когда старые сборки больше не должны работать, поднять `MIN_CLIENT_VERSION`. Несовместимое изменение API без поднятия минимума запрещено.

### 22.5. Конфигурация

`APP_VERSION`, `MIN_CLIENT_VERSION`, `STATIC_DIR`, `HTTPS_REDIRECT`, `HSTS_MAX_AGE_SECONDS`; в Docker Compose пробрасываются в сервис `api`. Каталог сборки монтируется/копируется в контейнер (например, том в `/app/static` и `STATIC_DIR=/app/static`).

### 22.6. Критерии приёмки (серверная часть) и проверки

| Критерий | Проверка |
|---|---|
| Статика, `sw.js` и манифест отдаются с корректными типами и заголовками | `tests/test_web_delivery.py::TestStaticServing`, `TestResolveAndCachePolicy` |
| `index.html`/SW/манифест всегда ревалидируются, `assets/` — immutable | `TestResolveAndCachePolicy::test_cache_policy`, `TestStaticServing` |
| Отсутствующий файл не превращается в HTML (офлайн-кэш не «отравляется») | `TestStaticServing::test_missing_files_are_json_404_never_html` |
| HTTPS: HSTS и редирект | `TestHttps` |
| Версионирование и совместимость: `/version`, 426, исключения | `TestApiHeadersAndCompatibility`, `TestVersionHelpers` |
| Приложение запускается в Airplane Mode; матрица устройств; повторный запуск, обновление, неподдерживаемый браузер | **Frontend** (вне backend) |

### 22.7. Вне объёма этой части

Офлайн-хранение данных (IndexedDB), очередь действий и синхронизация, конфликты, фоновая работа, прогрев уроков для офлайн — отдельные части функциональности; API для них здесь не проектировалось.

---

## 23. Офлайн-режим, часть 2: кэширование уроков и контента

Контракт FE/BE на то, что именно скачивается на устройство. Backend даёт данные и перечень ресурсов; хранение (IndexedDB / Cache API), прогресс скачивания, повтор и отмена, офлайн-просмотр — Frontend. Реализация backend — `app/offline/`, `app/api/offline_controller.py`.

### 23.1. Режим скачивания (предложение для согласования)

**MVP — ручной выбор**: кнопка «Скачать для офлайн-прохождения» на уроке плюс действие «Скачать все обязательные» (FE проходит по манифесту и берёт элементы с `is_required: true`). Автоматическая загрузка всех назначенных уроков в MVP не включается: она упирается в квоту хранилища устройства (особенно Safari iOS) и расходует трафик без запроса пользователя; решается отдельно после замеров. Backend от режима не зависит: манифест всегда содержит все доступные для скачивания назначения, выбор делает клиент.

### 23.2. API

| Method | Path | Назначение |
|---|---|---|
| `GET` | `/offline/lessons?limit&offset` | Манифест: открытые назначения вызывающего (см. ниже) с версиями, типами ресурсов и размерами. Без содержимого уроков |
| `GET` | `/offline/lessons/{assignment_id}` | Пакет урока: метаданные, блоки, список ресурсов. `ETag` = `package_version`; `If-None-Match` → `304` |
| `GET` | `/lessons/images/{asset_id}` | Файл изображения (существующий эндпоинт). Теперь `ETag` = SHA-256, `Cache-Control: private, max-age=31536000, immutable`, `If-None-Match` → `304` (после проверки доступа) |

Доступ — только владелец назначения; чужое назначение, завершённое, просроченное, отозванное или назначение неопубликованного урока → `404`. Администратору эндпоинты отдают его собственные назначения, не сотрудников. Список ограничен `limit ≤ 100`, сортировка: срок по возрастанию (без срока — в конце).

**Манифест — источник истины для очистки:** назначение, пропавшее из манифеста (отозвано, выполнено, срок истёк, урок снят с публикации), клиент удаляет с устройства.

Элемент манифеста: `assignment_id`, `lesson_id`, `lesson_version_id`, `title`, `description`, `status`, `is_required`, `due_at`, `package_version`, `package_url`, `blocks_count`, `resources_count`, `downloadable_resources_count`, `limitations`, `json_bytes`, `resources_bytes`, `total_bytes` (для проверки квоты через `navigator.storage.estimate()` до скачивания).

Пакет: `package_version`, `generated_at`, `assignment`, `lesson`, `version`, `blocks[{id, type, position, payload}]`, `resources[]`, `limitations`, размеры. Ресурс: `resource_id`, `block_id`, `kind` (`image` | `external_video`), `url`, `mime_type`, `size_bytes`, `checksum_sha256`, `provider`, `offline_available`, `reason` (`external_provider` | `missing`).

### 23.3. Версионирование

`package_version` (`v1:<24 hex>`) — хеш содержимого пакета (версия урока, блоки, ресурсы с чек-суммами). Он **не** зависит от статуса и срока назначения: они приходят в манифесте и обновляются без перекачки. Версии уроков неизменяемы, назначение закреплено за версией, поэтому у конкретного назначения `package_version` меняется только если изменился формат пакета или данные ресурсов. Клиент сравнивает значение из манифеста с сохранённым; различие = пакет устарел, нужна перекачка.

### 23.4. Матрица типов контента

| Контент | Статус в MVP | Как хранится / ведёт себя |
|---|---|---|
| Текст (`text`), карточка-определение (`definition_card`) | Скачивается полностью | JSON в IndexedDB |
| Вопросы: `question_single`, `question_multiple`, `question_matching` | Скачивается полностью, **без ключей правильных ответов** | JSON в IndexedDB. Правильность считает сервер (инвариант: ключи не покидают backend) |
| Изображения (`image`) | Скачивается | Cache API / IndexedDB; проверка `size_bytes` и `checksum_sha256` обязательна; «скачано» = байты прочитаны и совпали с чек-суммой, а не «запрос был». Отдельная проверка отображения без сети — на FE |
| Видео по ссылке (YouTube, RuTube, Vimeo) | **Не скачивается** | `offline_available: false`, `reason: external_provider`, `provider`. FE показывает заглушку с уведомлением, не помечает как скачанное |
| Встроенное видео MP4 / HLS / DASH | **Нет в продукте** | В backend нет такого типа блока и хранилища видео. Не поддерживается |
| Документы PDF / DOCX | **Нет в продукте** | Нет типа блока и хранилища документов. Не поддерживается |

Если появятся собственные видео и документы, до их офлайн-поддержки нужно: новый тип блока и хранилище, раздача с `Range` и `Content-Length`, для HLS/DASH — выдача манифеста и всех сегментов перечнем ресурсов с размерами, CORS для `Range`/`Content-Range`, срок действия подписанных ссылок. В пакет они войдут новыми значениями `kind`; существующие клиенты обязаны считать неизвестный `kind` неподдерживаемым (`offline_available: false`).

### 23.5. Статус «Доступно офлайн»

Урок получает статус, только если **одновременно**: (1) JSON пакета сохранён и его `package_version` равен значению манифеста; (2) каждый ресурс с `offline_available: true` скачан, а его размер и SHA-256 совпали; (3) ресурс с `offline_available: false` не требует скачивания, но урок помечается ограничениями из `limitations` (`external_video`, `missing_resource`). Частично скачанный урок («не все ресурсы», сбой, отмена) статуса не получает и показывается как «загружено X из Y». Отдельно: ресурс `reason: missing` означает проблему в контенте на сервере (изображение не найдено или недоступно арендатору) — FE показывает урок как доступный с ограничением, а не скрывает ошибку.

### 23.6. Блокирует ли недоступное видео завершение урока

**Нет.** Сервер требует ответ на каждый блок по порядку (контентным блокам достаточно подтверждения), но просмотр видео не проверяет и проверить не может. Недоступное офлайн видео не блокирует прохождение; FE показывает заглушку и даёт перейти дальше. Обязательность просмотра сторонних видео — продуктовое решение, на текущий контракт не влияет.

### 23.7. Авторизация, ссылки, CORS, безопасность

- Все ресурсы скачиваются с `Authorization: Bearer`. Подписанных ссылок нет, поэтому у ссылок нет срока: действует срок access-токена (60 мин). Для длинной загрузки FE обновляет токен через `/auth/refresh` и повторяет запрос; фоновая загрузка ограничена платформой (часть 1).
- `ETag` открыт для чтения браузером (`Access-Control-Expose-Headers`), заголовки запроса разрешены, поэтому клиент с другого origin может делать условные запросы.
- Пакет не содержит ключей ответов, паролей, токенов, данных других сотрудников и внутренних идентификаторов хранилища (`storage_key`).
- Изображения отдаются теми же проверками доступа, что и в плеере: сотрудник получает файл, только если назначен на урок, в котором он используется; чужой tenant → `404`. Ответ `304` выдаётся только после проверки доступа.

### 23.8. Известные ограничения и решения, ожидающие согласования

- **Прохождение теста без сети.** Пакет содержит вопросы без ключей, поэтому офлайн можно показать вопрос и принять ответ, но нельзя сразу сообщить «верно/неверно» и посчитать балл: это делает сервер. Накопление ответов и синхронизация — следующая часть офлайн-режима. Если продукту нужна мгновенная обратная связь офлайн, придётся осознанно ослабить инвариант (например, ключи для отдельных уроков), это решение вне данной части.
- **Прогресс и попытки** (незавершённая попытка на сервере, уже отправленные ответы) в пакет не входят.
- События и аудит скачивания пакетов не пишутся (чтение без изменения состояния).

### 23.9. Критерии приёмки (серверная часть) и проверки

| Критерий | Проверка |
|---|---|
| Согласован режим и матрица типов контента | 23.1 и 23.4 (ожидают подтверждения продукта) |
| Урок с текстом и тестами отдаётся целиком, без ключей | `tests/test_offline_packages.py::TestPackageContent::test_text_and_all_question_types_without_answer_keys` |
| Изображения: тип, размер, SHA-256, скачивание и проверка чек-суммы | `TestPackageContent::test_images_are_resources_with_size_and_checksum`, `TestHttp::test_manifest_then_package_then_resource_end_to_end` |
| Внешние видео — не «скачанные» | `TestPackageContent::test_external_video_is_a_placeholder_not_a_download` |
| Недостающий ресурс виден, а не скрыт (основа для «частично скачан») | `TestPackageContent::test_missing_or_foreign_image_is_flagged_not_hidden`, `TestPackageContent::test_package_version_tracks_content_not_assignment_state` |
| Доступ и изоляция | `TestScope`, `TestHttp::test_other_users_get_404_not_the_package_or_the_file` |
| Офлайн-просмотр, статус «Доступно офлайн», прогресс, повтор/отмена | **Frontend** |
