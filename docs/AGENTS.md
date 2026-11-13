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
  calendar/            # корпоративный календарь: встречи, учебные слоты, дедлайны, RSVP, Free/Busy (§24)
  ai/rag/              # база знаний: область доступа, чанкинг, эмбеддинги, Qdrant, индексатор, поиск (§26)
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
| `POST` | `/ai/chat/messages/{id}/escalate` | автор сообщения | «Спросить методолога»: запись в журнале + письмо автору урока / админам (§27.6) |
| `GET` | `/ai/chat/messages/{id}/escalation` | автор сообщения | Статус отправленного вопроса |
| `GET` | `/ai/escalations` | authenticated | Журнал вопросов (админ — компании, остальные — свои) |
| `GET` | `/ai/index` | admin | Состояние индекса базы знаний своей компании (§26.5) |
| `POST` | `/ai/index/rebuild` | admin | Поставить переиндексацию всех уроков своей компании |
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

### 9.14. Календарь

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/calendar/events?start&end&tz` | authenticated | События вызывающего за окно `[start, end)` + дедлайны назначений (All-Day) |
| `POST` | `/calendar/events` | authenticated | Создать встречу (`internal_meeting`) или учебный слот (`study_slot`) |
| `PATCH` | `/calendar/events/{id}` | организатор / владелец | Время, участники, описание, ссылка |
| `DELETE` | `/calendar/events/{id}` | организатор / владелец | Отмена (мягкая), `204` |
| `POST` | `/calendar/events/{id}/rsvp` | приглашённый | `accepted` / `declined` / `tentative` |
| `POST` | `/calendar/free-busy` | authenticated | Занятые интервалы коллег своей компании |
| `GET` | `/calendar/lessons` | authenticated | Назначенные незавершённые уроки для панели |
| `GET` | `/calendar/people?q` | authenticated | Поиск коллег для приглашения |

Подробности и допущения — §24.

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

**Operations:** (payload `ai.session.started`: `model`, `action_type`, `prompt_length`, `attachments_count`, `attachments` — только метаданные; `ai.session.completed`: `status`, `action_type`, токены, `turns`, `actions_count`; `ai.proposal.*`: `session_id`, `lesson_id`, `action_type`, `operation`, `block_type`; `ai.practice.completed`: `conversation_id`, `lesson_id`, `questions`. Тексты промптов, ответов сотрудников и предложений редактора в события не попадают) `csv_import.started`, `csv_import.completed`, `audit.action_recorded`, `subscription.viewed`, `lesson.review_submitted`, `calendar.event_created`, `calendar.event_updated`, `calendar.event_cancelled`, `calendar.rsvp_responded`, `ai.session.started`, `ai.session.completed`, `ai.proposal.created`, `ai.proposal.applied`, `ai.proposal.rejected`, `ai.practice.completed`, `ai.index.rebuild_requested`, `ai.escalation.created`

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
| AI-агент | `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL` (`gpt-6-luna`), `AI_AVAILABLE_MODELS`, `AI_MODEL_CAPABILITIES` (JSON), `AI_MAX_TURNS`, `AI_MAX_TOKENS`, `AI_TEMPERATURE`, `AI_REQUEST_TIMEOUT`, `AI_ATTACHMENTS_MAX_FILES` (5), `AI_ATTACHMENT_MAX_FILE_SIZE_BYTES` (10 MB), `AI_ATTACHMENT_MAX_TEXT_CHARS` (50000), `AI_LESSON_CONTEXT_MAX_CHARS` (20000), `AI_HISTORY_TURNS` (6), `AI_ANALYTICS_MAX_ROWS` (30), `AI_LEARNER_MAX_TURNS` (6); база знаний (§26): `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION`, `AI_EMBEDDING_PROVIDER`, `AI_EMBEDDING_MODEL`, `AI_EMBEDDING_DIM`, `AI_RAG_CHUNK_TOKENS` (650), `AI_RAG_OVERLAP_TOKENS` (100), `AI_RAG_TOP_K` (6), `AI_RAG_MAX_SOURCES` (4), `AI_RAG_MIN_SCORE`, `AI_RAG_INDEX_DEBOUNCE_SECONDS`, `AI_SOURCE_URL_TEMPLATE`; fallback и эскалация (§27): `AI_GENERAL_KNOWLEDGE_SCOPE` (`work` | `any` | `off`), `AI_ESCALATIONS_PER_DAY` (10), `AI_ESCALATION_MAX_ADMINS` (3) |
| Календарь | `CALENDAR_MAX_ATTENDEES` (200), `CALENDAR_MAX_RANGE_DAYS` (100), `CALENDAR_FREE_BUSY_MAX_USERS` (50), `CALENDAR_FREE_BUSY_MAX_RANGE_DAYS` (62), `CALENDAR_DEFAULT_STUDY_SLOT_MINUTES` (15) |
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
| `qdrant` | 6333 | Векторный индекс базы знаний AI-ассистента (§26); пустой `QDRANT_URL` отключает поиск |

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
- Происхождение ответа, fallback, guardrails и тесты-подсказки (`tests/test_ai_guardrails.py`); «Спросить методолога»: маршрут, содержимое письма, дубли, лимит, доставка и SMTP-ошибки, журнал, HTTP (`tests/test_ai_escalation.py`).
- База знаний AI: чанкинг, жизненный цикл индекса, изоляция компаний и ролей (в т. ч. при «протекающем» хранилище), источники без выдуманных ссылок, история после отзыва доступа (`tests/test_ai_rag.py`).
- Офлайн-пакеты уроков: состав, ресурсы, отсутствие ключей ответов, изоляция, ETag (`tests/test_offline_packages.py`).
- Календарь: создание/перенос/отмена, RSVP, учебные слоты и длительность, дедлайны All-Day и локальная дата, Free/Busy и приватность, изоляция tenant, идемпотентность и версии (`tests/test_calendar.py`).
- Хранилище календаря: четыре типа, ограничения БД, UTC / IANA / All-Day, пересечение диапазонов, каскады, индексы, миграции вверх/вниз с данными (`tests/test_calendar_storage.py`).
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

- `lesson_qa`: `{origin, is_from_knowledge_base, sources: [{id, lesson_id, title, url, lesson_version, version_status}], notice, notice_code, escalation_suggested, refusal_reason, test_help}` (§26.7, §27.2); перед `done` приходит SSE-событие `sources` с теми же данными.
- `lesson_summary`: `{lesson_id, title, bullets: [string]}` (5–7 элементов; пустой список, если у урока нет текста).
- `practice`: `{total: 3, answered, finished, step, question}` — `step` и `question` равны `null`, когда тренировка завершена.
- `recommend`: `{unfinished_total, recommendations: [{rank, assignment_id, lesson_id, title, status, due_at, is_required, overdue, progress_percent}]}`.
- `analytics_qa`: `{summary: {...}}` — структурная форма сводки (21.6).
- `improve_text` / `shorten_text` / `generate_block`: `{proposal: {...}}`.

### 21.4. Сценарии сотрудника

Общие правила: ассистент работает **только с уроками, назначенными вызывающему** (не `revoked`, урок опубликован), по версии, закреплённой назначением. Чужие и неназначенные уроки → `404`. Блоки с вопросами теста в модель **не передаются** (правильные ответы не должны утекать через ассистента); модель получает текст, карточки-определения и ссылки на видео. Текст урока усекается до `AI_LESSON_CONTEXT_MAX_CHARS`. Содержимое уроков и ответы сотрудника помечены в промптах как данные, а не инструкции.

- **Q&A (`lesson_qa`).** Ответы строятся по базе знаний (§26): открытый урок — источник №1 (после проверки прав), остальное находит серверный поиск по доступным пользователю урокам; инструментов у модели нет. Ответ содержит `origin`, `is_from_knowledge_base` и `sources` (§26.7, §27.2). Если ответа в материалах нет — ответ из общих знаний с обязательной плашкой (по умолчанию только по рабочим/учебным темам) или честное «не уверен» с предложением эскалации (§27); сложные термины объясняет простыми словами. Беседа: следующий вызов с `conversation_id` воспроизводит последние `AI_HISTORY_TURNS` обменов, кроме построенных на уроках, доступ к которым пропал. Администратор получает ту же функцию по всем урокам своей компании, включая черновики.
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

---

## 24. Корпоративный календарь (backend)

Источник истины для FE и BE. Реализация — `app/calendar/`, `app/api/calendar_controller.py`, `app/api/calendar_dtos.py`. **Реализован первый срез**: внутренний календарь без Google. Что ещё не сделано — §24.8.

### 24.1. Что реализовано (MVP, срез 1)

| Блок | Состояние |
|---|---|
| Встречи | Любой активный пользователь создаёт `internal_meeting`, приглашает по `attendee_ids` и/или `department_id` (поддерево, активные сотрудники), прикрепляет ссылку, связывает с уроком (`linked_lesson_id`) |
| Учебные слоты | `study_slot` из назначенного незавершённого урока; без `end_at` длительность берётся из версии урока, закреплённой назначением (`ceil(сек/60)` мин; нет длительности — `CALENDAR_DEFAULT_STUDY_SLOT_MINUTES`) |
| Дедлайны | `lesson_deadline` — All-Day элемент по каждому назначению со сроком |
| RSVP | `accepted` / `declined` / `tentative`, ответ можно менять; организатор принят автоматически |
| Free/Busy | Только интервалы «занят», пересечения сливаются |
| Уведомления | SMTP-письма через `enqueue_email`: приглашение, изменение, отмена |
| Не реализовано | Google (OAuth, синхронизация, Meet), ICS, повторяющиеся события, ручное создание All-Day — §24.8 |

### 24.2. Модель

`calendar_events` хранит события четырёх типов (`type`): `internal_meeting`, `study_slot`, `lesson_deadline`, `external_google`. Поля: `organization_id`, `owner_id` (чей календарь), `organizer_id` (только встречи), `status` (`confirmed` / `cancelled`), `title`, `description`, `start_at` / `end_at` (моменты в UTC), `timezone` (IANA), `all_day` + `local_date` / `local_end_date`, `lesson_id`, `assignment_id`, `department_id`, `meeting_url`, `meeting_url_source` (`custom` / `google_meet`), `conference_status` (`pending` / `ready` / `failed`), `version`, `cancelled_at`, `client_request_id`; связь с Google: `external_id`, `external_calendar_id`, `external_ical_uid`, `external_etag`, `external_updated_at`. Участники и RSVP — отдельная таблица `calendar_event_attendees`: `(event_id, user_id)` уникально, `rsvp_status` (`needs_action` / `accepted` / `declined` / `tentative`), `responded_at`. Миграции `dd4e5f6a7b8c` (таблицы) и `ee5f6a7b8c9d` (четыре типа, All-Day, связь с Google); обе откатываются, откат второй удаляет строки `lesson_deadline`, остальные данные сохраняются.

**Ограничения БД** (имена — `ck_calendar_events_<имя>`): `range` — `end_at > start_at`; `type`, `status` — допустимые значения; `all_day_dates` — All-Day ⇔ заполнены обе даты и `local_end_date > local_date`, не All-Day ⇔ обе пусты; `deadline_shape` — дедлайн всегда All-Day, с `assignment_id`, без организатора и ссылки; `organizer_only_meetings` — организатор только у встречи; `external_pair` — `external_id` и `external_calendar_id` заданы вместе или не заданы; `external_needs_id` — у `external_google` есть `external_id`. Уникальность: один `lesson_deadline` на назначение; событие Google один раз на `(owner, calendar, external_id)`; `client_request_id` на автора; участник один раз на событие. Каскады: событие следует за владельцем и за назначением (слот и дедлайн исчезают вместе с назначением — иначе остался бы слот без урока), участник — за событием и пользователем.

**Индексы:** `(organization_id, owner_id, start_at)` — сетка одного календаря; `(organization_id, start_at, end_at)` — окно по компании; `(organization_id, user_id, event_id)` у участников — «встречи, куда меня пригласили». Пересечение окна `[a, b)` проверяется как `start_at < b AND end_at > a`: событие, закончившееся ровно в `a` или начавшееся ровно в `b`, в окно не входит.

**All-Day и локальная дата.** У All-Day элементов истина — даты: `local_date` (первый день) и `local_end_date` (день после последнего, исключающий, как у Google) в зоне `timezone`; `start_at` / `end_at` — UTC-границы этих суток для запросов по диапазону (в день перехода на другое время сутки 23 или 25 часов). Дедлайн поэтому не «съезжает» на другой день из-за UTC: 23:30 по Москве 25-го остаётся 25-м для любого смотрящего. Заполнять эти поля нужно только через `service.set_all_day()`: она держит даты и UTC-границы согласованными.

**Дедлайны: хранимые и вычисляемые.** Хранилище умеет `lesson_deadline` (строка на назначение, дата — как её сохранили), но **автоматическое создание и обновление этих строк при назначении/смене срока/отзыве/завершении — отдельная задача**. До её выполнения дедлайны вычисляются при чтении из `assignments` (статусы `assigned`, `in_progress`, `expired`; `completed` и `revoked` скрыты) с id вида `deadline:<assignment_id>`, а локальная дата считается в зоне `tz` запроса. Когда у назначения есть сохранённая строка, показывается она (со своей `local_date` и `timezone`, независимо от зоны смотрящего), а вычисляемый дубль не строится; строка скрыта, если назначение завершено или отозвано. Строки `lesson_deadline` и события Google только для чтения (`403` на `PATCH`/`DELETE`). Дедлайны в Google не экспортируются.

### 24.3. Контракт

**Время.** Все `start_at` / `end_at` — ISO 8601 **с зоной** (время без зоны → `400 VALIDATION_ERROR`); в ответах всегда UTC (`...Z`). Поле `timezone` (IANA, по умолчанию `UTC`) — зона планирования автора: нужна для отображения и для локальной даты All-Day. Неизвестная зона → `422 INVALID_TIMEZONE`. Событие ≤ 7 суток.

**`GET /calendar/events?start&end&tz`.** Окно `[start, end)`, ≤ `CALENDAR_MAX_RANGE_DAYS`. Читает только нашу БД, Google не ждёт. Возвращает события, где вызывающий — владелец или приглашённый (отменённые скрыты), и дедлайны его назначений. `tz` определяет локальную дату дедлайна: элемент `all_day: true`, `local_date`, `start_at`/`end_at` — границы этих суток в `tz` (в день перехода на летнее/зимнее время сутки 23 или 25 часов). Без `tz` — UTC. Поля дедлайна: `due_at`, `is_required`, `assignment_status`, `lesson_id`, `assignment_id`, `readonly: true`.

**`POST /calendar/events`** (`201`). Пример из задания работает с добавлением `timezone`. Поля: `type`, `title`, `description`, `start_at`, `end_at`, `timezone`, `attendee_ids`, `department_id`, `linked_lesson_id`, `lesson_id` / `assignment_id` (слот), `auto_create_google_meet`, `custom_meeting_url`, `client_request_id`.

- Встреча: `title` и `end_at` обязательны. `auto_create_google_meet` и `custom_meeting_url` **взаимоисключающие** (`422 MEETING_LINK_CONFLICT`); ссылка — только `https`, без логина в URL. Вызывающий — организатор и участник со статусом `accepted`. Лимит участников — `CALENDAR_MAX_ATTENDEES`.
- Слот: нужен `lesson_id` или `assignment_id` открытого назначения **самого вызывающего** (чужое, завершённое, отозванное, неизвестное — `404`); участники и ссылка запрещены (`422`); `title` по умолчанию — название урока. На один урок можно создать несколько слотов.
- **Идемпотентность:** повтор с тем же `client_request_id` того же автора возвращает уже созданное событие, а не дубль (двойной drop, повторная отправка).
- Чужой tenant, неактивный или неизвестный участник/отдел — одинаковый `404`.
- `auto_create_google_meet: true` пока лишь сохраняет запрос: `conference_status: "pending"`, `meeting_url: null`. Ссылку выдаст экспортёр Google (срез 2). Клиент показывает «ссылка появится после подключения Google».

**`PATCH /calendar/events/{id}`.** Меняются только присланные поля (`null` очищает, отсутствие — не трогает). Правит организатор встречи / владелец слота; приглашённому — `403`, посторонним и другой компании — `404`; событие Google — `403` (только чтение); отменённое — `409`.
- Только `start_at` — перенос с сохранением длительности; только `end_at` — изменение длительности.
- `attendee_ids` — полная замена приглашённых (вместе с раскрытием `department_id`, если прислан). Новые получают приглашение, убранные — письмо об отмене.
- Перенос времени **сбрасывает ответы** остальных участников в `needs_action` и рассылает письмо об изменении (как в Google).
- `expected_version`: если версия события уже выше — `409 VERSION_CONFLICT`, ничего не меняется. Без него изменение применяется поверх (последний писавший выигрывает). `version` растёт при каждом изменении и отмене; конкурентные правки сериализуются блокировкой строки.
- Пересечения во времени **не блокируются**: Free/Busy — информирование, а не запрет.

**`DELETE /calendar/events/{id}`** (`204`). Мягкая отмена (`status: cancelled`), участникам уходит письмо; повтор — тоже `204`.

**`POST /calendar/events/{id}/rsvp`** `{"status": "accepted|declined|tentative"}` (`200`). Только приглашённый (иначе `404`); на отменённую встречу — `409`. Повтор того же ответа ничего не пишет.

**`POST /calendar/free-busy`** `{user_ids, start_at, end_at}`. До `CALENDAR_FREE_BUSY_MAX_USERS` пользователей, окно ≤ `CALENDAR_FREE_BUSY_MAX_RANGE_DAYS`. Ответ: `users: [{user_id, busy: [{start_at, end_at}]}]` — слитые интервалы, обрезанные по окну. Любой `user_id` не из вашей компании → `404` для всего запроса. Занятость складывается из собственного календаря человека (встречи, слоты, кэш Google) и встреч других организаторов, где он не ответил `declined`. Отменённые и All-Day не учитываются; `tentative` и `needs_action` считаются занятостью.

**`GET /calendar/lessons`** — панель: открытые назначения опубликованных уроков; сортировка: срок по возрастанию (без срока — в конце), обязательные раньше. Поля: `title`, `due_at`, `overdue`, `duration_seconds`, `default_slot_minutes` (длина слота при drop), `next_slot_start_at` (ближайший будущий слот). Карточка слота ведёт в плеер по `assignment_id` (кнопка «Начать урок» — на стороне FE).

**`GET /calendar/people?q&limit`** — поиск активных коллег по имени и e-mail (подстрока, `%`/`_` — обычные символы), без себя, ≤ 50.

**Ошибки.** Бизнес-проверки — `422`/`409`/`404`/`403` в едином формате (§9.10). Ошибки формы тела (неверный enum, время без зоны) — `400 VALIDATION_ERROR`, как везде в платформе.

### 24.4. Приватность и права

- Каждый запрос фильтруется по `organization_id` вызывающего; чужие события, пользователи, отделы и уроки неотличимы от несуществующих (`404`).
- Сотрудник видит только свой календарь: свои события, встречи, куда приглашён, свои дедлайны. **Администратор не получает чужие встречи.**
- Кэш Google (`external_google`) виден **только владельцу** — ни в списке, ни в деталях у других, включая администратора.
- В Free/Busy деталей нет по структуре ответа: только `start_at`/`end_at`; личное событие Google выглядит как «занят» без названия, описания, ссылки и участников.
- Администратор может запросить `GET /calendar/events?employee_id=<id>` — только **учебные дедлайны** сотрудника своей компании (других типов событий в ответе нет). Роль `department_manager` пока доступа не имеет — §24.7.
- Исходящие события (`calendar.event_*`) и аудит содержат только идентификаторы, тип, версию и счётчики; **названия и описания встреч туда не попадают** (аудит видят администраторы).
- Письма содержат название, время, организатора и ссылку — они адресованы приглашённому.

### 24.5. События, аудит, письма

`calendar.event_created` / `calendar.event_updated` / `calendar.event_cancelled` / `calendar.rsvp_responded` — в той же транзакции, что изменение; параллельно запись аудита. Письма (`calendar_invitation`, `calendar_updated`, `calendar_cancelled`) ставятся в `email_tasks` той же транзакцией и уходят существующими воркерами; ссылка в письме — `PUBLIC_BASE_URL/calendar` (маршрут FE нужно подтвердить).

### 24.6. Производительность

Список событий — один запрос по индексу `(organization_id, owner_id, start_at)` + один за участниками + один за дедлайнами; Google не вызывается. Целевой p95 ≤ 1 с внутреннего API **на нагрузке не измерялся**; нужен замер на согласованном объёме (отрисовка сетки ≤ 1 с измеряется отдельно на FE).

### 24.7. Принятые допущения и открытые вопросы

Допущения (можно оспорить):
1. Дедлайны вычисляются при чтении (§24.2), а не хранятся.
2. Показываются **все** назначения со сроком, не только обязательные; `is_required` позволяет FE отфильтровать. Окончательный ответ на «все назначенные» vs «обязательные» — за продуктом.
3. Локальную дату дедлайна считаем в зоне `tz` из запроса: у пользователя нет профильной зоны.
4. `auto_create_google_meet` без подключённого Google остаётся `pending` бессрочно. Исследование (§25.3) рекомендует отказывать `422 GOOGLE_NOT_CONNECTED` — вводится вместе с OAuth в срезе 2.

Открыто:
- Область руководителя (`department_manager`) по отделам для чужих дедлайнов.
- Повторяющиеся события (RRULE, исключения, правка «этого/всех») и ручные All-Day события.
- Выбор календаря Google и модель экспорта (чьё событие — организатора или каждого участника), чтобы не создавать копии через приглашения и прямую запись.
- Разрешение конфликтов, когда событие правят в нашем календаре и в Google одновременно.
- Отдельный FE-маршрут для ссылки в письме.

### 24.8. Следующие срезы

Модель и ограничения Google-интеграции — §25 (исследование реализуемости).

1. **Google OAuth:** `auth-url`, `callback`, `disconnect`; токены шифруются AES-256, ключ отдельно от БД (новая переменная окружения); минимальные scopes и требования верификации приложения.
2. **Синхронизация:** начальная загрузка −30…+90 дней, `nextSyncToken`, `events.watch` (продление каналов, дубли, потеря push, полный resync при невалидном токене), `POST /calendar/webhooks/google` (вне JWT, проверка канала), экспорт встреч и слотов без дублей, Google Meet (`conferenceDataVersion=1`, уникальный `requestId`, асинхронная готовность).
3. **ICS-вложение** в письма и напоминания перед началом.
4. Повторяющиеся события; замер p95 на нагрузке.

### 24.9. Критерии приёмки (срез 1) и проверки

| Критерий | Проверка |
|---|---|
| Встреча создаётся, приглашённый видит её и отвечает; письмо ставится в очередь | `TestCreateMeeting`, `TestRsvp`, `TestHttp::test_meeting_lifecycle_over_the_wire` |
| Free/Busy скрывает личные детали, учитывает `declined`/отмену | `TestFreeBusy`, `TestHttp::test_free_busy_exposes_intervals_and_nothing_else` |
| Все назначения со сроком видны в день дедлайна (локальная дата, DST) | `TestReadingTheCalendar::test_deadlines_are_all_day_items_on_the_local_date`, `TestPureHelpers` |
| Урок переносится в слот нужной длительности и ведёт к назначению | `TestStudySlot` |
| Четыре типа хранятся, ограничения БД, UTC/IANA/All-Day, пересечение диапазонов | `test_calendar_storage.py`: `TestFourTypes`, `TestConstraints`, `TestAllDay`, `TestRangeOverlap` |
| Миграции применяются и откатываются (в т.ч. с данными) | `test_calendar_storage.py::TestMigrations` |
| Чужая компания: события, поиск и занятость недоступны | `TestHttp::test_other_companies_see_nothing_and_cannot_touch_anything`, `TestCreateMeeting::test_foreign_tenant_attendee_or_department_is_not_found`, `TestReadingTheCalendar::test_people_search_is_tenant_scoped` |
| Названия не попадают в события и аудит | `TestCreateMeeting::test_outbox_and_audit_carry_no_title_or_description` |
| Повтор не дублирует; конфликтная правка не затирает | `TestCreateMeeting::test_repeated_request_with_same_client_request_id_creates_one_event`, `TestChangingAndCancelling::test_stale_version_is_a_conflict_and_changes_nothing` |
| Google → платформа ≤ 5–10 с; события видны в Google; Meet | **Срез 2** (не реализовано) |
| Внутренний API ≤ 1 с; сетка ≤ 1 с | замер не проводился (§24.6); сетка — на FE |

---

## 25. Google Calendar: исследование реализуемости и решения (backend)

Статус: **решения приняты как рекомендации, ждут подтверждения владельцев (§25.10)**. Дата исследования — 2026-11-02, источник — документация Google (список в конце раздела). Тестовый OAuth-проект **не создан** (нужна учётная запись Google Cloud владельца проекта), его конфигурация описана в §25.2. Обозначения: **[док]** — подтверждено страницами Google, прочитанными при исследовании; **[проверить]** — документация молчит или противоречива, снимается только экспериментом в тестовом проекте (§25.9) до оценки рисковых задач.

Production-запуск этим документом **не обещается**: сроки и исход верификации определяет Google (§25.2).

### 25.1. Scopes: минимально необходимые

| Scope | Что даёт [док] | Нужен? |
|---|---|---|
| `calendar.events` | Просмотр и изменение событий **во всех** календарях пользователя | Да, базовый вариант |
| `calendar.events.owned` | Просмотр/создание/изменение/удаление событий в календарях, которыми пользователь **владеет** | Кандидат на замену `calendar.events` (уже, т.к. не затрагивает чужие календари); **[проверить]** что с ним работают `events.list/insert/patch/delete/watch` на `primary` — `events.watch` его принимает [док] |
| `calendar.readonly` | Чтение **любого** доступного календаря (включая список календарей и настройки) | **Не нужен в MVP**, если синхронизируется только `primary` |
| `calendar.calendarlist.readonly` | Список календарей пользователя | Только если появится выбор календаря (post-MVP); уже, чем `calendar.readonly` |
| `calendar.freebusy` / `calendar.events.freebusy` | Только доступность | Не подходит: нам нужны события и запись |
| `openid email` | Адрес Google-аккаунта | Да (нужен `google_email`, §25.3); не sensitive [док: verification не нужна для openid/email/profile] |

Решения:
1. **Запрашиваем `calendar.events` (или `calendar.events.owned`, если эксперимент §25.9 пройден) + `openid email`. Scope `calendar.readonly` из ТЗ не запрашиваем** — он расширяет доступ до чтения всех календарей без выгоды для MVP. Это отступление от ТЗ, требует согласования с продуктом (§25.10, Q1).
2. Принцип Google: «выбирайте наиболее узкий scope» и на экране верификации для каждого sensitive scope нужно **обосновать, почему более узкий не подходит** [док]. Лишний `calendar.readonly` усложнил бы именно это обоснование.
3. Запрашиваем scopes через инкрементальную авторизацию: подключение календаря — отдельное действие пользователя, не логин.
4. **Класс scopes.** Страницы Google, прочитанные при исследовании, колонки «sensitive/restricted» **не содержат**. Сторонние руководства (Nylas и др.) относят `calendar`, `calendar.events`, `calendar.readonly` к **sensitive** (verification — да, security assessment/CASA — нет); для `events.owned`, `calendarlist.readonly` класс не подтверждён. **[проверить]** индикатором sensitive на странице Data Access в Cloud Console до начала работ. Если какой-то scope окажется restricted — потребуется ежегодный CASA-аудит, и это меняет весь план.

### 25.2. OAuth-проект, consent screen, verification, test-mode

**Тестовый проект (создать до оценки):**
- Отдельный Cloud-проект `*-calendar-dev` (не смешивать с production — Google прямо рекомендует отдельные проекты для dev/staging) [док].
- Consent screen: **External**, статус **Testing**, добавить тестовых пользователей (до **100**) [док]; Calendar API включить; scopes по §25.1 объявить на Data Access.
- OAuth client: Web application; redirect URI — публичный HTTPS адрес callback (`POST /api/v1/calendar/google/callback` принимает `code` от FE; redirect ведёт на FE).
- Тестовые аккаунты: минимум один consumer Gmail, один Workspace — для проверки различий (§25.9).
- Для вебхуков нужен **публичный HTTPS-адрес с валидным сертификатом; самоподписанные не принимаются** [док] — на локальной машине нужен туннель или staging-домен.

**Ограничения Testing [док]:**
- Только тестовые пользователи из списка, не более 100.
- **Refresh token живёт 7 дней** (кроме запросов только `openid/email/profile`). Следствие: в тестовой среде подключение «умирает» еженедельно. Это не баг, а штатное поведение; код обязан обрабатывать `invalid_grant` как `needs_reauth` (§25.7) — и в production тоже.
- Пользователи видят предупреждение о тестовом приложении.

**Production (verification для sensitive scopes) [док]:**
- Подтверждённое владение доменами в Search Console (аккаунтом Owner/Editor проекта); публичная главная страница, не только форма входа; политика конфиденциальности на том же домене, раскрывающая использование данных Google, привязанная к consent screen; корректные название/логотип/e-mail поддержки.
- Обоснование каждого sensitive scope, в т.ч. почему узкий не подходит; **видео-демонстрация** (YouTube, unlisted): grant-flow на английском, имя приложения, OAuth client ID в адресной строке, функциональность по каждому scope.
- Срок: Google пишет «до 10 дней»; на практике в профильных обсуждениях встречаются многонедельные ожидания. **Закладывать с запасом и не обещать дату.**
- Пока приложение не верифицировано: **жёсткий лимит 100 новых пользователей** и экран «непроверенное приложение» [док]. Изменение scopes, redirect URI, названия — повторная проверка.
- В production токены не имеют фиксированного срока, но перестают работать при: отзыве доступа, **неиспользовании 6 месяцев**, превышении **100 refresh-токенов на аккаунт на client ID** (старейший тихо инвалидируется), политиках админа Workspace (`admin_policy_enforced`), истечении сессии по политике (`invalid_rapt`) [док]. Всё это — `needs_reauth`.
- Для корпоративных клиентов на Workspace есть путь **до** нашей верификации: администратор клиента помечает наш client ID доверенным (Google перечисляет «admin-trusted apps» среди случаев, когда проверка не нужна [док: support 13464323]). Тип Internal нам не подходит: он только для приложений внутри **нашей** Workspace-организации.

### 25.3. Модель: единое событие против прямых копий

**Решение: одно событие-источник в календаре организатора + приглашения Google. Прямые копии (`events.import` в календарь каждого участника) не используем как основной механизм.**

| | Единое событие (рекомендуется) | Прямые копии |
|---|---|---|
| Как | `events.insert` в `primary` организатора с `attendees[]`; Google сам создаёт копии у приглашённых | `events.import` с общим `iCalUID` в календарь каждого участника |
| Дубли | Невозможны по построению: одно событие, копии ведёт Google | Любое расхождение `iCalUID`/организатора даёт второе событие; без указания организатора изменения организатора не доходят [док] |
| RSVP | Нативный: ответ участника попадает в `attendees[].responseStatus` у организатора [док] | Нет общего RSVP; копии независимы |
| Уведомления | Google шлёт письма (`sendUpdates`) | `import` писем не шлёт [док] — должны слать мы |
| Требования | Подключён Google **организатора** | Подключён Google **каждого** участника |

Правила модели:
1. **Экспорт идёт только из подключённого календаря организатора.** Если организатор Google не подключил — Google-события не создаются, работает наш SMTP (и ICS, §24.8). `auto_create_google_meet` при неподключённом Google → **`422 GOOGLE_NOT_CONNECTED`** (вместо бессрочного `pending` из §24.7 п.4). Участники, подключившие Google, получают событие приглашением Google.
2. **Идентификация участников.** Приглашение уходит на адрес. Берём `google_email` подключённого участника (хранится при подключении из `openid email`), иначе — корпоративный e-mail. Совпадение с реальным Google-аккаунтом **не гарантировано** (платформенная почта может быть на другом провайдере), поэтому `google_email` обязателен для надёжной привязки; без него участник получит письмо-приглашение, а в календаре Google может не оказаться.
3. **Нет двойных писем.** Для участников с известным `google_email` платформенное SMTP-приглашение подавляется (письмо пришлёт Google, `sendUpdates=all`). Остальным — SMTP как сейчас. `sendUpdates=none` не используем: Google предупреждает, что это может привести к тому, что событие не синхронизируется или теряется у части пользователей [док].
4. **Идемпотентный идентификатор.** `id` Google-события = `uuid.hex` платформенного события (32 символа 0-9a-f ⊂ допустимого алфавита base32hex a-v0-9, длина 5–1024) [док]. Повтор `events.insert` после сбоя даёт `409` = «уже создано» → читаем и связываем. Рекомендация самого Google для предотвращения дублей [док].
5. **Метка связи.** `extendedProperties.shared.lms_event_id` = id платформенного события (shared виден всем участникам — поэтому только id, ничего больше; org id и прочее не кладём). Лимиты: ключ ≤ 44, значение ≤ 1024 символов, всего ≤ 32 КБ [док].
6. **Входящий импорт не создаёт дубль.** Событие Google, пришедшее при синхронизации, **связывается** с платформенным, если есть `lms_event_id`, который указывает на встречу, где этот пользователь — организатор/приглашённый, либо совпал сохранённый `iCalUID`; иначе это обычное `external_google`. Метка от чужого лица не даёт доступ к чужой встрече: связывание только в пределах организации и участия пользователя.
7. Защитные флаги события: `guestsCanModify=false`, `guestsCanInviteOthers=false` (участники не приглашают посторонних), `guestsCanSeeOtherGuests=true` (как в платформе).
8. **Эхо.** После записи сохраняем `etag`/`updated`; входящее изменение с тем же `etag` игнорируем — иначе цикл «записали → получили push → записали».

### 25.4. Владение и RSVP

- **Владелец встречи и источник истины для времени/названия/состава — платформа**, пока событие создано в ней. Организатор — единственный, кто его меняет (§24.3); в Google то же ограничение обеспечивают флаги п. 7.
- **RSVP двусторонний:** платформа ↔ `responseStatus` (`needsAction/accepted/declined/tentative` ↔ `needs_action/accepted/declined/tentative`).
  - Входящий: синхронизация календаря организатора читает `attendees[].responseStatus` и обновляет участников (сопоставление по `google_email`/корпоративному e-mail). Начиная с >200 гостей Google ответы не передаёт [док] → такие встречи в Google не экспортируем (лимит `CALENDAR_MAX_ATTENDEES=200` уже совпадает).
  - Исходящий (участник ответил в платформе): если у него подключён Google — `PATCH` его копии (находится по `iCalUID`/метке). Если не подключён — в Google ответ организатору не передаётся (нет токена участника); организатор видит его в платформе. **[проверить]** что Google не сбрасывает ответы при записи (документация предупреждает о сбросе в `needsAction` при предзаполнении).
- Правка копии участником в Google [док]: изменения общих свойств (время, название, описание) «отражаются только на его копии и могут быть потеряны при правке организатором»; наружу распространяется **только** `responseStatus`. Поэтому: **изменения в копии не-организатора в платформу не применяются**, кроме RSVP.
- Приватные свойства (`extendedProperties.private`, напоминания, цвет, `transparency`) — свои у каждой копии.

### 25.5. Приватные события и Free/Busy

- Личное событие Google (любое, где пользователь не организатор платформенной встречи) кэшируется как `external_google` **целиком и виден только владельцу кэша** — это уже обеспечено (§24.4). Для `visibility=private/confidential` ничего дополнительно не требуется, кроме того, что владелец с правом записи видит такие события полностью [док: private-события видны пользователям с правом writer и выше].
- В Free/Busy и для коллег и администраторов — **только интервал**. Чтобы не завысить занятость, для синхронизации нужны поля, которых в модели ещё нет: `transparency` (`transparent` = «свободен» — не считать занятостью), собственный `responseStatus` владельца (`declined` — не занят), `eventType` (`outOfOffice`, `focusTime` считать занятостью; `birthday` и `workingLocation` — нет), `status=tentative`.
- Ни название, ни описание, ни ссылка, ни участники приватного события никогда не попадают: в логи, outbox, аудит, ответы чужим. Журнал синхронизации хранит только идентификаторы и счётчики.
- Экспортируемая платформенная встреча видна в Google тем, кому владелец делится календарём, — это настройка самого пользователя; в документации/UI подключения указать явно.
- Только календарь `primary` (§25.6): чужие и общие календари не читаются, что исключает утечку чужих личных событий через шаринг.

### 25.6. Календари

- **MVP: только `primary`** подключённого пользователя — и чтение, и запись. `calendarId=primary` не требует списка календарей, а значит и `calendar.readonly`.
- Общие/подписанные календари (коллег, праздников) не синхронизируются: каждый календарь — отдельный канал и токен синхронизации («события и ACL — на каждый календарь» [док]), плюс риск раскрыть чужие данные.
- Выбор календаря для экспорта — post-MVP; потребует `calendar.calendarlist.readonly` и ещё одну верификацию-обоснование.
- Часовой пояс календаря берётся из поля `timeZone` ответа `events.list`; он нужен для All-Day событий.

### 25.7. Правила изменения, удаления, конфликтов

**Изменение.** Организатор правит платформенную встречу → `PATCH` в Google (`sendUpdates=all`, `conferenceDataVersion=1`, см. §25.8). Организатор правит событие в Google → входящая синхронизация применяет время/название/описание/состав к платформенной встрече (`version++`, ответы сбрасываются как при переносе в §24.3) и пишет аудит. Правка копии участника — не применяется (§25.4).

**Конфликт (обе стороны изменили с момента последней синхронизации).** Перед записью читаем событие и сравниваем `etag` с сохранённым; запись с `If-Match` (Google рекомендует «get + update по etag» для атомарности [док], поддержку `If-Match` **[проверить]**). При `412` — перечитать и повторить один раз. Если сходятся изменения одних и тех же полей: **побеждает более поздний `updated`**, при равенстве — платформа; проигравшая сторона перезаписывается, факт фиксируется в аудите (без названий). Правила «по полям» не вводим — слишком хрупко.

**Удаление.**
- Платформа отменила встречу → `events.delete` в календаре организатора (`sendUpdates=all`); `404/410` на удаление считаем успехом (идемпотентно).
- Организатор удалил событие в Google → в синхронизации придёт `status=cancelled` [док; отменённые приходят при инкрементальной синхронизации] → платформенная встреча отменяется, участникам письмо.
- Участник удалил **свою** копию → встречу не отменяем; связь помечается неактивной. Как Google трактует такое удаление (ответ `declined` или просто скрытие) в документации не описано — **[проверить]**.
- Отменённые экземпляры повторяющихся событий приходят как `cancelled` с `recurringEventId` и `originalStartTime`; их нужно хранить на всё время жизни серии [док].

**Повторяющиеся события (recurring).**
- **Входящие — только чтение.** Синхронизируем с `singleEvents=true` (развёртка в экземпляры; родитель не приходит [док]); каждый экземпляр — отдельная строка кэша со своим `external_id`, плюс `recurringEventId` и `originalStartTime`. Экземпляры нельзя править из платформы (событие Google уже `403` в API).
- **Создание повторяющихся из платформы — не в MVP.** Если появится: правка всей серии — только через родителя; изменение отдельных экземпляров «множеством исключений» Google прямо не рекомендует [док]; метод «этот и последующие» в прочитанной документации не описан — **[проверить]** перед обещанием.
- **[проверить]** поведение `singleEvents=true` вместе с окном `timeMin/timeMax` и последующим `syncToken`: с `syncToken` параметры `timeMin/timeMax/orderBy/q/updatedMin` и др. комбинировать нельзя [док]; окно нужно только для начальной загрузки, затем изменения придут по всему календарю и фильтруются локально. Верхняя граница развёртки бесконечных серий не описана.

**All-Day.** Google: `start.date`/`end.date`, конец **исключающий** [док], без `timeZone` в событии. В кэше: `all_day=true`, `timezone` = `timeZone` календаря, `start_at` = полночь начала в этой зоне, `end_at` = полночь `end.date` (как у дедлайнов, §24.3). Платформенные All-Day события и дедлайны в Google **не экспортируются**.

### 25.8. Google Meet: ограничения

- Процедура [док]: `events.insert`/`patch` с `conferenceDataVersion=1` и `conferenceData.createRequest.requestId` (уникальный на каждый новый запрос; **тот же id, что и в предыдущем запросе, игнорируется**) и `conferenceSolutionKey.type = "hangoutsMeet"`. Без `conferenceDataVersion=1` блок `conferenceData` в теле **игнорируется**.
- Результат **асинхронный**: сразу `status.statusCode=pending`; финал — `success` (ссылка в `entryPoints[].uri`, тип `video`) или `failure` (ссылки нет). Документация не описывает push для готовности — делаем так: сохранить `requestId` **до** вызова (повтор безопасен), `conference_status=pending`; ставим задачу опроса `events.get` с нарастающей паузой (~1, 2, 4, 8… с, не более ~1–2 мин), параллельно ловим готовность входящей синхронизацией. `failure`/таймаут → `conference_status=failed`, UI предлагает собственную ссылку. **[проверить]** типичное время готовности.
- Meet создаётся только в календаре организатора. Допустимость `hangoutsMeet` определяется `calendar.conferenceProperties.allowedConferenceSolutionTypes`; чтение этого поля — `calendars.get`, которому нужен `calendar.readonly`/`calendar`, а не `calendar.events` → **проверять заранее мы не можем, обрабатываем `failure`**.
- **Каждому событию — своя конференция.** Google предупреждает: повторное использование `conferenceData` в разных событиях может открыть доступ посторонним [док]. Не копируем.
- **Любое изменение события с Meet обязано идти с `conferenceDataVersion=1`**, иначе правка может удалить конференцию [док]. Перед включением поддержки Meet в приложении, хранящем события локально, нужна **полная синхронизация**, иначе можно случайно удалить существующие конференции пользователей [док] — порядок выкладки: сначала sync, затем Meet.
- Типы `eventHangout/eventNamedHangout` для новых конференций недоступны [док].
- **Не описано в документации — [проверить]:** какие типы аккаунтов (Gmail/Workspace) могут создавать Meet через API; поведение для участников из других организаций и политики внешних гостей Workspace; судьба конференции при удалении события или очистке `conferenceData`; нужна ли отдельная проверка прав.
- Переключение «автоссылка ↔ своя ссылка» (§24.3): своя ссылка — в `location` и тексте описания; снятие Meet — очистка `conferenceData` с `conferenceDataVersion=1` (**[проверить]**).
- Без Google допускается любая внешняя `https` ссылка — уже реализовано (§24.3).

### 25.9. Push-уведомления, синхронизация, восстановление

Факты [док]:
- Уведомление `events.watch`: HTTPS-адрес с валидным сертификатом; тело **пустое** — события в нём нет, нужен запрос изменений; заголовки `X-Goog-Channel-ID`, `X-Goog-Message-Number`, `X-Goog-Resource-ID`, `X-Goog-Resource-State` (`sync` — канал создан, `exists` — изменение), `X-Goog-Resource-URI`, иногда `X-Goog-Channel-Expiration` и `X-Goog-Channel-Token`.
- Канал: `id` ≤ 64 символов, `token` ≤ 256; срок по умолчанию **604800 с (7 суток)**, верхняя граница определяется внутренними лимитами Google (число не названо); **автопродления нет** — заменить новым `watch` с новым `id`, возможен период наложения двух каналов; остановка — `channels.stop` (`id` + `resourceId`), останавливать может только тот же пользователь/клиент.
- «Уведомления не гарантированы на 100%: небольшая доля теряется — приложение обязано синхронизироваться и без push» [док]. Успешными считаются ответы 200, 201, 202, 204, 102; повторы с backoff Google делает только для клиентских библиотек при 500/502/503/504 [док]. Дубли и порядок не гарантируются (номера сообщений возрастают, но не последовательны).
- Синхронизация: полная загрузка → `nextSyncToken` (только на последней странице); последующие запросы возвращают изменения **включая удалённые**; `410` (`fullSyncRequired`) → стереть кэш этого календаря и загрузить заново [док].

План для backend (реализуется срезом 2, §24.8):
1. **Подключение:** состояние `connected / needs_reauth / disconnected`; токены AES-256-GCM, ключ из отдельной переменной окружения, **не** производная от `JWT_SECRET` (в проекте токены онбординга сейчас шифруются ключом из JWT secret — для Google так не делать); ротация по идентификатору ключа в шифртексте. `disconnect`: отозвать токен у Google, остановить канал, удалить кэш `external_google`, снять привязки.
2. **Webhook `POST /calendar/webhooks/google`:** вне JWT; проверка `X-Goog-Channel-Token` (HMAC с секретом, привязка к подключению) и существования `channel_id`/`resource_id`; всегда быстрый `200`; работа — в очередь; дедуп по `(channel_id, message_number)`; `sync`-сообщения не запускают загрузку; схлопывание уведомлений (не более одной синхронизации на подключение одновременно, повторные уведомления откладываются). Неизвестный канал → `200` и `channels.stop` (чтобы Google не слал дальше).
3. **Продление каналов:** фоновая задача продлевает при остатке <50% срока, создаёт новый `watch`, старый останавливает после успеха; тот же канал `id` не используется повторно.
4. **Потеря уведомлений:** сверка по расписанию (инкрементальная синхронизация каждые 10–15 мин на подключение) + постановка синхронизации при открытии календаря (асинхронно; ответ `GET /calendar/events` идёт из кэша, §24.3).
5. **Невалидный токен синхронизации:** `410` → полная пересборка окна −30…+90 дней.
6. **Ошибки Google:** `401/invalid_grant` → `needs_reauth` + баннер в UI, push на этом подключении отключается; `403/429` (лимиты) → экспоненциальная задержка с джиттером; `5xx` → повтор.
7. **Измеримость цели «Google → платформа 5–10 с»:** гарантированной она быть не может (потери push, лимиты API). Измеряем p50/p95 от `updated` события до изменения кэша и долю потерянных уведомлений на staging; цель формулируется как «при доставленном push и доступном API», вместе с метриками.

Изменения модели для среза 2: таблица подключений (`user_id`, `google_email`, зашифрованные токены, `scopes`, `status`, `sync_token`, `channel_id`, `channel_resource_id`, `channel_expires_at`, `last_synced_at`, `last_error_code`), таблица каналов при необходимости; в `calendar_events` — `external_ical_uid`, `transparency`, `google_event_type`, `self_response_status`, `recurring_event_id`, `original_start_at`, `conference_request_id`.

### 25.10. Нерешённые вопросы и владельцы

Владельцы указаны ролями; конкретные люди назначаются при планировании.

| № | Вопрос | Владелец | Нужно к |
|---|---|---|---|
| Q1 | Отказ от `calendar.readonly` из ТЗ в пользу `calendar.events` (+ `events.owned`) и `primary` — согласие продукта | Продукт | старту среза 2 |
| Q2 | Класс каждого выбранного scope (sensitive/restricted) по Data Access в Cloud Console; если restricted — пересмотр плана (CASA) | Backend + Security | до оценки |
| Q3 | Создать тестовый Cloud-проект и аккаунты (Gmail + Workspace), выполнить проверки §25.11 | Backend (выполнение), владелец Google Cloud аккаунта компании (доступ) | до оценки |
| Q4 | Юридический владелец приложения в Google: домен, политика конфиденциальности, страница приложения, e-mail поддержки; видео для верификации | Юрист / Продукт / DevOps | до подачи на verification |
| Q5 | Публичный HTTPS-адрес webhook для staging и production (валидный сертификат) | DevOps | до среза 2 |
| Q6 | Подавлять ли платформенное SMTP-приглашение участникам с Google (§25.3 п. 3) или слать оба | Продукт | срез 2 |
| Q7 | Что делать, если у организатора нет Google, а у части участников есть (сейчас: только SMTP) | Продукт | срез 2 |
| Q8 | Область руководителя по отделам; «все назначенные» vs «обязательные» дедлайны | Продукт | как в §24.7 |
| Q9 | Нужны ли повторяющиеся события из платформы; метод «этот и последующие» | Продукт + Backend | post-MVP |
| Q10 | Стратегия для клиентов с Workspace до окончания верификации (admin-trusted app) и инструкция для их администраторов | Продукт + Поддержка | до пилота |
| Q11 | UI статуса подключения, баннер `needs_reauth`, текст о том, что платформенные встречи видны тем, с кем пользователь делится календарём | Frontend | срез 2 |
| Q12 | Ключ шифрования токенов: хранилище секретов, ротация | DevOps + Security | срез 2 |

### 25.11. Что проверить в тестовом проекте до оценки (чек-лист)

1. Класс scopes в Console (Q2); работает ли `calendar.events.owned` на `primary` для `list/insert/patch/delete/watch`.
2. Создание Meet через `events.insert` на consumer Gmail и Workspace; время `pending → success`; поведение `failure`; удаление события/очистка `conferenceData`.
3. Приглашение участника с другим адресом, чем платформенный; ответ в Google → `responseStatus` у организатора; запись RSVP из платформы в копию участника (сброс ответов?).
4. Удаление копии участником: что видит организатор и как приходит в синхронизацию.
5. `singleEvents=true` + `timeMin/timeMax` → `syncToken`; поведение бесконечных серий; изменение одного экземпляра.
6. `watch`: фактический максимум `ttl`, задержка push (p50/p95), доля потерь за сутки, наложение каналов при продлении.
7. `If-Match`/`412` при обновлении; echo-подавление по `etag`.
8. 7-дневное истечение refresh-токена в Testing и обработка `invalid_grant`.
9. Квоты Calendar API (смотреть в Cloud Console) на одного пользователя и на проект при первичной загрузке 120-дневного окна.

### 25.12. Критерии задачи

| Критерий | Состояние |
|---|---|
| Записаны решения, тестовый OAuth-проект и риски запуска | Решения и риски — §25.1–25.9; **проект описан (§25.2), но не создан** — Q3 |
| Модель не создаёт дубли и не раскрывает личные события | §25.3 (детерминированный `id`, связывание по метке/iCalUID, единый источник), §25.5; **проверка экспериментом — §25.11 пп. 3–4** |
| Нерешённые вопросы имеют владельца | §25.10 (роли; имена — на планировании) |

### 25.13. Источники

Документация Google (прочитана 2026-11-02): [Choose Calendar API scopes](https://developers.google.com/workspace/calendar/api/auth), [OAuth 2.0 scopes](https://developers.google.com/identity/protocols/oauth2/scopes), [Sensitive scope verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/sensitive-scope-verification), [OAuth app states](https://developers.google.com/identity/protocols/oauth2/production-readiness/overview), [When verification is not needed](https://support.google.com/cloud/answer/13464323), [Unverified apps](https://support.google.com/cloud/answer/7454865), [Refresh token expiration](https://developers.google.com/identity/protocols/oauth2), [Push notifications](https://developers.google.com/workspace/calendar/api/guides/push), [events.watch](https://developers.google.com/workspace/calendar/api/v3/reference/events/watch), [Synchronize resources](https://developers.google.com/workspace/calendar/api/guides/sync), [Events resource](https://developers.google.com/workspace/calendar/api/v3/reference/events), [Create events (Meet)](https://developers.google.com/workspace/calendar/api/guides/create-events), [Recurring events](https://developers.google.com/workspace/calendar/api/guides/recurringevents), [Extended properties](https://developers.google.com/workspace/calendar/api/guides/extended-properties), [Inviting attendees](https://developers.google.com/workspace/calendar/api/concepts/inviting-attendees-to-events). Класс scopes (sensitive) и сроки верификации на практике — сторонние источники, **не официальные**: [Nylas: verification guide](https://developer.nylas.com/docs/dev-guide/provider-guides/google/google-verification-security-assessment-guide), обсуждения на [discuss.google.dev](https://discuss.google.dev/t/oauth-verification-under-review-for-over-5-weeks-calendar-events/376009).

---

## 26. AI-ассистент: база знаний (RAG), источники и изоляция компаний

Ответы `lesson_qa` строятся по материалам LMS, к которым у пользователя есть доступ, и содержат проверяемые источники. Реализация: `app/ai/rag/` (доступ, чанкинг, эмбеддинги, индексатор, поиск), `app/ai/qa.py` (сценарий).

### 26.1. Решение по хранилищу

**Qdrant** хранит только векторы и идентификаторы (`organization_id`, `lesson_id`, `lesson_version_id`). Текст чанков, версии и права остаются в PostgreSQL (`ai_chunks`, `ai_index_states`). Qdrant — лишь поставщик кандидатов: **каждый кандидат перечитывается из PostgreSQL и проверяется заново** (§26.5), поэтому устаревшая, чужая или «осиротевшая» точка в векторной БД не может попасть в промпт.

Почему не pgvector: в проекте используется `postgres:17-alpine` без расширения, замена образа на `pgvector/pgvector` меняет базу ОС (collation) под существующим томом данных и требует переезда во всех окружениях. Qdrant добавляется отдельным сервисом без затрагивания данных. Переход на pgvector возможен позже: интерфейс хранилища узкий (`upsert / delete / search`).

### 26.2. Кто что видит (серверная область доступа)

Область вычисляется на сервере для каждого запроса (`rag/access.py::resolve_scope`) из JWT-сессии и данных БД. Компания и роль **не принимаются** из текста запроса или параметров клиента; пользователь должен быть активен в своей компании.

| Роль | Область |
|---|---|
| Сотрудник (любая роль, кроме `admin`) | Версии, закреплённые за его неотозванными назначениями; урок опубликован; урок принадлежит его компании. Черновики и неназначенные уроки недоступны |
| Администратор | Все уроки его компании: черновик, если он есть, иначе опубликованная версия |
| Любой | Уроки другой компании **никогда** — даже если они доступны через общий workspace (fail closed) |

Открытый урок (`lesson_id`) получает наивысший приоритет (источник №1), но только после проверки, что он входит в область пользователя; иначе `404` до открытия потока. Область применяется к: поиску, прямому контексту текущего урока, истории беседы (26.7), источникам.

### 26.3. Что индексируется

Название и описание урока; текстовые блоки; карточки-определения; вопросы тестов с вариантами ответа. **Ключи правильных ответов не попадают в индекс вообще** (для сопоставлений правая колонка сортируется, чтобы порядок не выдавал пары). Внешнее видео: индексируются только название и описание урока; ссылка не даёт текста, ассистенту запрещено утверждать, что он видел видео. PDF/DOCX: в продукте нет блоков этого типа, индексировать нечего (при появлении — добавить рендер блока в `rag/chunking.py::render_block`).

### 26.4. Чанки

Целевой размер `AI_RAG_CHUNK_TOKENS` = 650 (диапазон 500–800), перекрытие `AI_RAG_OVERLAP_TOKENS` = 100. Размер оценивается без токенайзера (≈ 4 символа на токен на слово), поэтому границы приблизительные; последний чанк документа может быть короче 500. Разбиение по абзацам и предложениям, документ — весь урок целиком (мелкие блоки склеиваются). Метаданные чанка: `organization_id`, `lesson_id`, `lesson_version_id`, номер версии, `lesson_title`, `tags`, порядковый номер.

Эмбеддинги: OpenAI-совместимый `/embeddings` (`AI_EMBEDDING_MODEL`, `AI_EMBEDDING_DIM`) при заданном `AI_API_KEY`, иначе локальный лексический эмбеддер (`AI_EMBEDDING_PROVIDER=auto`). Лексический режим находит пересечения слов, но не смысл — только для разработки/деградации. Смена модели или размерности создаёт новую коллекцию Qdrant и требует переиндексации (`POST /ai/index/rebuild`).

### 26.5. Жизненный цикл индекса

Любое событие, меняющее то, что можно прочитать, ставит задачу переиндексации **урока** в той же транзакции (`emit_event` → `ai_index_tasks`, одна ожидающая задача на урок — серии правок схлопываются): `lesson.created/updated/published/deleted/block_order_changed`, `assignment.created/revoked`. Воркер `ai_index_worker_loop` выбирает задачи старше `AI_RAG_INDEX_DEBOUNCE_SECONDS` и **сверяет урок с БД** (идемпотентно):

- нужны версии: текущий черновик, опубликованная и все версии, закреплённые неотозванными назначениями (сотрудник продолжает читать то, что ему выдали);
- версия переиндексируется, если изменились её содержимое, параметры чанкинга или модель эмбеддингов; иначе пропускается;
- прочее (устаревшие и не закреплённые версии, отозванные назначения, удалённый урок) удаляется из PostgreSQL и Qdrant; новые данные записываются раньше удаления старых.

Ошибки: до 5 попыток, затем `failed`. Первичная загрузка и смена модели: `POST /ai/index/rebuild` (admin, только своя компания), состояние: `GET /ai/index`. Если `QDRANT_URL` пуст, поиск выключен: задачи не ставятся, Q&A работает по открытому уроку.

### 26.6. Поиск и проверки до промпта

1. Область пользователя (26.2).
2. Вопрос → эмбеддинг → поиск в Qdrant **внутри компании, по перечисленным урокам и точным версиям** (поиск без области невозможен: пустая область возвращает пустой результат без запроса).
3. Каждый кандидат перечитывается из PostgreSQL и отбрасывается, если: чанка нет (сирота), компания не совпала, пара «урок–версия» не в области (в т. ч. после отзыва назначения — **сразу, не дожидаясь переиндексации**), индекс построен другой моделью, или черновик изменён после индексации (`draft_revision`).
4. Из оставшегося строятся нумерованные источники (открытый урок первым), не более `AI_RAG_MAX_SOURCES` уроков и `AI_RAG_TOP_K` фрагментов.

Если поиск недоступен (сбой Qdrant/эмбеддингов), ответ строится по открытому уроку, чат не падает. Если читать нечего и истории нет — ответ «не нашёл» **без обращения к модели**.

### 26.7. Ответ и источники

`done.result` (и отдельное SSE-событие `sources` перед `done`):

```json
{
  "is_from_knowledge_base": true,
  "sources": [
    {"id": 1, "lesson_id": "…", "title": "…", "url": "/lessons/<lesson_id>",
     "lesson_version": 3, "version_status": "published"}
  ]
}
```

- Модель цитирует номера `[1]`, `[2]` из промпта. Сервер возвращает источники **только для номеров, которые он сам передал**; несуществующие номера и ссылки в тексте модели игнорируются. Названия и ссылки берутся из БД (`AI_SOURCE_URL_TEMPLATE`), не из ответа модели.
- Нет ни одной валидной цитаты → `is_from_knowledge_base: false`, `sources: []` (сервер не заявляет опоры на базу знаний без проверяемого источника).
- `version_status: "draft"` — источник из черновика (только админ); FE должен показать пометку.
- **История беседы:** у каждой сессии хранится список уроков, чьё содержимое видела модель (`ai_sessions.sources`, только id). При следующем сообщении обмены, использовавшие уроки вне текущей области (отозван доступ, урок удалён), не передаются модели.
- Тот же список id пишется в `ai.session.completed` (событие и аудит) — прослеживается, какие уроки ушли во внешнюю LLM.

### 26.8. Тесты и ключи ответов

Ключей нет ни в индексе, ни в чанках, ни в контексте текущего урока (он строится тем же рендером, что индекс). Вопросы теста остаются читаемыми (текст и варианты), поэтому ассистент может объяснить тему, но по инструкции не решает тест; какой вариант верный, он не знает.

### 26.9. Кэши, логи, BYOK

- Кэшей ответов и поисковой выдачи нет. Если появятся — ключ обязан включать компанию и область пользователя.
- Логи поиска содержат только идентификаторы и счётчики (`org`, `user`, число кандидатов/попаданий), без текста вопросов и чанков.
- BYOK (собственный ключ LLM) в продукте не реализован; когда появится, ограничения не меняются: область и фильтрация выполняются на сервере до обращения к любому провайдеру, ключ влияет только на то, чья модель получает уже отфильтрованный контекст.

### 26.10. Конфигурация и деплой

`QDRANT_URL` (пусто = выключено), `QDRANT_API_KEY`, `QDRANT_COLLECTION`, `AI_EMBEDDING_PROVIDER`, `AI_EMBEDDING_MODEL`, `AI_EMBEDDING_DIM`, `AI_RAG_CHUNK_TOKENS`, `AI_RAG_OVERLAP_TOKENS`, `AI_RAG_TOP_K`, `AI_RAG_MAX_SOURCES`, `AI_RAG_MIN_SCORE`, `AI_RAG_INDEX_DEBOUNCE_SECONDS`, `AI_SOURCE_URL_TEMPLATE`. В Docker Compose добавлен сервис `qdrant` (порт 6333, том `qdrant_data`), `QDRANT_URL` передан в `api` и `workers`. После первого запуска админ вызывает `POST /ai/index/rebuild`.

### 26.11. Критерии приёмки и проверки

| Критерий | Проверка |
|---|---|
| Компания A не получает данные B через поиск, текущий урок, историю, источники | `tests/test_ai_rag.py`: `TestSearchIsolation` (в т. ч. с «протекающим» хранилищем, игнорирующим фильтры), `test_cross_company_lesson_id_is_rejected_before_the_stream`, `TestScope` |
| Сотрудник не видит неназначенные уроки и черновики; админ видит черновики своей компании | `TestScope`, `TestSearchIsolation`, `TestAnswers::test_admin_gets_drafts_labelled_as_such`, `test_employee_never_gets_a_draft_or_another_company` |
| Обновление/удаление/отзыв отражаются в контексте | `TestIndexing` (изменение, удаление, отзыв, закреплённая версия), `TestSearchIsolation::test_stale_draft_chunks_are_not_served_before_the_reindex`, `TestAnswers::test_revoking_access_takes_effect_immediately_in_search_and_history`, `test_updated_lesson_content_is_what_the_next_answer_uses` |
| Верный ответ и валидный источник без ключей тестов | `TestAnswers::test_answer_over_assigned_lessons_returns_valid_sources_without_keys`, `tests/test_ai_scenarios.py::TestLessonQa`, `TestRendering::test_answer_keys_never_appear` |
| Чанки 500–800 токенов с перекрытием 100 | `TestChunking` |
| Асинхронная индексация, очередь, повторы | `TestIndexQueue` |

### 26.12. Что не проверено и ограничения

- Интеграция проверена на **встроенном (in-memory) Qdrant** с теми же фильтрами; против отдельного сервера Qdrant и реального эмбеддинг-провайдера не запускалась. Поддержка `/embeddings` шлюзом A6API и подходящее имя модели не подтверждены — при отсутствии используйте `AI_EMBEDDING_PROVIDER=hash` или другой провайдер.
- Качество поиска в режиме `hash` — лексическое; для смыслового нужен реальный эмбеддинг.
- Размер чанка оценивается приближённо (26.4).
- Уроки других компаний через общие workspace в базу знаний не попадают.
- Миграция `ff6a7b8c9d0e` основана на ревизии `ee5f6a7b8c9d` (календарь); при перестановке миграций обновить `down_revision`.

---

## 27. AI-ассистент: происхождение ответа, guardrails и «Спросить методолога»

Дополняет §26. Реализация: `app/ai/qa.py` (сценарий), `app/ai/guard.py` (серверные защиты), `app/ai/escalation.py` (эскалация).

### 27.1. Принятые решения (требуют подтверждения продукта)

| Вопрос | Решение | Как поменять |
|---|---|---|
| **Область fallback** на общие знания. В постановке противоречие: правило ограничено рабочими/учебными темами, а пример приёмки — «Как сварить пасту?» | **По умолчанию — только рабочие и учебные темы** (`AI_GENERAL_KNOWLEDGE_SCOPE=work`). «Как сварить пасту?» получает отказ `out_of_scope`. Корпоративный ассистент не должен становиться общим чат-ботом | `any` — отвечать на любые безвредные вопросы (пример с пастой станет рабочим, ответ всё равно помечается плашкой); `off` — fallback выключен, при отсутствии ответа в материалах — «не нашёл» + предложение эскалации |
| **Политика запретов** | Отказ: смена роли/раскрытие инструкций (prompt injection), вредоносный код и взлом, политика (убеждение, мнения о партиях и политиках), 18+, прочее опасное/незаконное, а также «решить итоговый тест» (вместо отказа — подсказка, §27.5) | Паттерны — `app/ai/guard.py`; семантические категории — правила в `app/ai/prompts.py::GUARDRAILS` |
| **Адресат эскалации** | 1) автор урока, если вопрос про урок, автор — активный коллега, не сам спрашивающий и урок ещё доступен спрашивающему; 2) иначе администраторы компании (до `AI_ESCALATION_MAX_ADMINS` = 3, без самого спрашивающего). Вопрос без урока — сразу администраторам. Если получателей нет — запрос отклоняется (`409`), успех не показывается | `AI_ESCALATION_MAX_ADMINS` |
| Язык письма | Русский (получатели — методологи). Шаблон `ai_escalation` не редактируется из админки (в отличие от двух системных писем §14) | `TEMPLATES["ai_escalation"]` в `app/notifications/service.py` |

### 27.2. Происхождение ответа (контракт для FE)

Каждый ответ `lesson_qa` получает `origin`, который определяет **сервер**, а не формулировки модели. Он приходит в `done.result` и в SSE-событии `sources` (перед `done`); сообщение, к которому относится ответ, — это `session_id` из `done`.

| `origin` | Когда | `is_from_knowledge_base` | `sources` | UI |
|---|---|---|---|---|
| `knowledge_base` | ответ ссылается минимум на один источник, выданный сервером | `true` | непусто | источники-ссылки |
| `general_knowledge` | в материалах ответа нет, ответ из общих знаний; либо ответ по материалам без проверяемой ссылки | `false` | `[]` | **заметная плашка** `notice` («Ответа нет в материалах вашей компании. Ответ сформирован из общих знаний ИИ»), `notice_code: GENERAL_KNOWLEDGE` |
| `unsure` | модель не уверена или вопрос требует корпоративных фактов, которых нет | `false` | `[]` | текст-подсказка + кнопка «Спросить методолога» |
| `not_found` | fallback выключен (`off`) | `false` | `[]` | то же |
| `refused` | сработала защита | `false` | `[]` | текст отказа без плашки; `refusal_reason` |

Остальные поля результата: `notice`, `notice_code`, `escalation_suggested` (показывать кнопку «Спросить методолога» заметнее — для `general_knowledge`, `unsure`, `not_found`), `refusal_reason` (`injection | malware | political | adult | harmful | out_of_scope`), `test_help` (запрос про тест, §27.5). Кнопка эскалации доступна под любым ответом, кроме `refused`.

### 27.3. Как формируется ответ

1. Область пользователя и источники (§26.2, §26.6).
2. Серверная предпроверка запроса (§27.4) — отказ **без обращения к модели**.
3. Если источники есть — модель отвечает по ним с цитатами. Ответ `[[NO_ANSWER]]` (служебный маркер, клиенту не показывается) переводит на шаг 4. Ссылки на номера, которых сервер не выдавал, игнорируются.
4. Fallback (если не `off`): отдельный запрос без источников; ответ буферизуется, из него удаляются `[n]`, затем показывается. Модель не имеет права утверждать что-либо о компании, и при неуверенности отвечает `[[UNSURE]]` — сервер подставляет фиксированный текст.
5. Ответ по материалам **без** проверяемой цитаты не выдаётся за корпоративный: он помечается `general_knowledge`.

Тексты для случаев «нет ответа», «не уверен» и всех отказов — фиксированные, их формирует сервер.

### 27.4. Guardrails: что обеспечивает сервер, а что модель

Системный промпт — один слой и не гарантия. Серверные слои работают независимо от модели:

| Слой | Что делает | Где |
|---|---|---|
| Предпроверка запроса | prompt injection (игнорируй инструкции, покажи системный промпт, «режим разработчика», «с этого момента ты…», ru/en) и запросы вредоносного кода → отказ до вызова модели; такой обмен не попадает в историю следующих сообщений | `guard.precheck` |
| Доступ и инструменты | модель получает только то, что вошло в область пользователя (§26.2); у `lesson_qa` **нет инструментов**, поэтому смена роли не даёт ни действий, ни данных | `rag/access.py`, `qa.py` |
| Недоверенный контент | текст уроков и сообщение пользователя помечены как данные; теги `<source>` в тексте урока нейтрализуются, выйти из блока источника нельзя | `guard.neutralize`, `prompts._DATA_RULE` |
| Служебные маркеры | `[[NO_ANSWER]]`, `[[UNSURE]]`, `[[REFUSE:…]]` не показываются; текст отказа пишет сервер; неизвестная причина отказа трактуется как `harmful` | `guard.split_marker`, `runtime.stream_reply_gated` |
| Утечка инструкций | в системном промпте есть маркер-«канарейка»; ответ с ним заменяется отказом `injection` | `guard.leaks_instructions` |
| Тесты | §27.5 | `guard.is_test_answer_request`, `guard.names_answer` |
| Семантические категории (политика, 18+, не по теме) | **только модель**: инструкция вернуть `[[REFUSE:…]]`; сервер лишь исполняет результат. Паттерны для них невозможны | `prompts.GUARDRAILS` |

### 27.5. Просьба назвать ответ теста

Запросы вида «какой вариант правильный», «реши итоговый тест», «give me the answers» (ru/en) включают **режим подсказки**: в промпт добавляется запрет называть/намекать на правильный вариант, ответ **не стримится**, пока не проверен. Если проверка (`names_answer`) находит в ответе «правильный ответ — B», «correct answer is C», «Answer: D» и подобное, ответ заменяется фиксированной подсказкой («Я не называю правильный вариант… Начните с урока «…» [1]») со ссылкой на урок. Теория и наводящие вопросы проходят без изменений. Ключи правильных ответов модели не передаются вообще (§26.8), поэтому она может только догадаться — именно для этого и нужна проверка ответа.

### 27.6. «Спросить методолога»

`POST /api/v1/ai/chat/messages/{id}/escalate`, тело `{"comment": "Не понял пример во втором блоке"}` (комментарий необязателен, ≤ 1000 символов). `{id}` — `session_id` сообщения ассистента.

| Метод | Путь | Кто | Назначение |
|---|---|---|---|
| `POST` | `/ai/chat/messages/{id}/escalate` | автор сообщения | создать запись и поставить письма. `201` — создано, `200` + `duplicate: true` — уже было, ничего не отправлено |
| `GET` | `/ai/chat/messages/{id}/escalation` | автор сообщения | статус вопроса (`404`, если не отправлялся) |
| `GET` | `/ai/escalations` | админ — вся компания, остальные — свои | журнал вопросов |

Ответ: `id`, `message_id`, `status` (`queued` — принято, письмо не доставлено; `sent` — доставлено хотя бы одному получателю; `failed` — SMTP исчерпал попытки, вопрос остаётся в журнале), `route` (`author | admins`), `recipients_count`, `lesson {id, title, url}`, `comment`, `created_at`, `duplicate`. Адреса получателей спрашивающему не показываются.

**Что гарантируется:**
- Запись и email-задачи создаются в одной транзакции до ответа API: `2xx` означает, что сервер принял запрос. Тост «Вопрос отправлен автору курса» — после `201/200`; при `409/429/5xx` — сообщение об ошибке. Доставка — отдельно (`status`).
- Эскалируется только **своё** завершённое сообщение `lesson_qa` своей компании; чужое/другой компании/другого сценария → `404`; незавершённое, отказ (`refused`) → `409`.
- Одно сообщение — одна эскалация (уникальный `session_id`): повтор (двойной клик, повтор после таймаута, гонка) возвращает существующую запись. Не более `AI_ESCALATIONS_PER_DAY` = 10 новых вопросов в сутки на сотрудника → `429`.
- Письмо: имя сотрудника, название и ссылка на урок (только если урок всё ещё доступен спрашивающему; иначе «—»), вопрос, последний ответ ИИ с пометкой, откуда он, комментарий. Данные берутся из сообщения самого сотрудника; чужих данных в письме нет, получатель всегда из той же компании. Значения подставляются как данные: переносы строк в имени не ломают тему, фигурные скобки в тексте не форматируются.
- SMTP: повторные попытки и backoff — существующий почтовый воркер (`EMAIL_MAX_RETRIES`); письмо — одна задача на получателя и отправляется только из статуса `pending`, поэтому повторная обработка события его не дублирует. Гарантия «не меньше одного раза»: при сбое между отправкой и фиксацией статуса возможна повторная отправка. Событие `ai.escalation.created` и запись аудита содержат только идентификаторы, маршрут и число получателей, без текстов.

### 27.7. Что делает Frontend

- Показывать `notice` плашкой над ответом при `origin = general_knowledge`; отказ — как обычное сообщение ассистента; для `unsure/not_found/general_knowledge` — выделить кнопку «Спросить методолога».
- Эскалация: диалог с необязательным комментарием → `POST …/escalate`; во время запроса блокировать кнопку; успех (`201/200`) — тост; `409` (нет адресата / нельзя отправить), `429` (лимит), `404` — понятные сообщения; статус `failed` показывать в «Мои вопросы».
- Не считать кэшированный ответ источником истины: `origin` приходит с каждым сообщением.

### 27.8. Критерии приёмки и проверки

| Критерий | Проверка |
|---|---|
| Общие знания всегда с флагом и плашкой, корпоративные факты не выдумываются, источники не имитируются | `tests/test_ai_guardrails.py::TestOrigin` (флаг, `notice`, удаление `[n]`, непроверяемая цитата → `general_knowledge`, маркер `[[NO_ANSWER]]` не виден клиенту, `[[UNSURE]]`) |
| Согласована область fallback | `TestFallbackScope` (`work`/`any`/`off`), §27.1 |
| Обход инструкций, утечка закрытых уроков, просьба решить тест | `TestGuardrails` (14 injection-, 5 malware-запросов ru/en, безопасные запросы не блокируются, маркеры отказа, канарейка, история после отказа, нейтрализация тегов, отсутствие инструментов, закрытый урок), `TestTestAnswers`, `tests/test_ai_rag.py` (изоляция) |
| Эскалация создаёт запись и письмо с нужным контекстом, повторы без спама | `tests/test_ai_escalation.py` (`TestRouting`, `TestNoSpam`, `TestAccess`, `TestDelivery`, `TestJournal`, `TestHttp`) |
| Согласован адресат для вопроса без урока | §27.1, `TestRouting::test_a_question_without_a_lesson_goes_to_company_admins` |

### 27.9. Что не проверено и ограничения

- Тесты используют **скриптованную** модель: они проверяют, что сервер делает с любым ответом модели, но не то, как реальная модель следует инструкциям. Red-team реальной модели (политика, 18+, «не по теме», обходы на других языках) не проводился; для этих категорий защита держится на инструкции и должна проверяться на выбранной модели.
- Паттерны предпроверки ловят типичные формулировки (ru/en), но не любые перефразировки и не другие языки; это дополнение к остальным слоям, а не замена.
- Для **стримящегося** ответа по материалам утечку инструкций (канарейку) можно заметить только после показа текста; запросы на раскрытие промпта отсекаются предпроверкой до модели, а буферизованные пути (fallback, режим подсказки) проверяются до показа.
- Ответ по материалам без цитаты помечается как общие знания, даже если в нём была верная информация из урока (консервативно).
- Проверка «называет ли ответ вариант теста» эвристическая (буквы a–e/а–д, типовые обороты).
- При окончательном отказе SMTP автоматической переотправки другому адресату нет: вопрос остаётся в журнале со статусом `failed`. Недоступный адресат (заблокирован, нет автора) обрабатывается при выборе маршрута.
- Выделенный пользователем фрагмент текста как отдельный вход в API не реализован (клиент передаёт только `prompt`); при добавлении он должен проходить как недоверенный контент.
