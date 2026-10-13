
# B2B EdTech LMS Backend — Product Specification

**Версия:** 2.0
**Дата:** 2026-10-13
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

| Слой                              | Технология                                                   |
| ------------------------------------- | ---------------------------------------------------------------------- |
| Язык                              | Python 3.14                                                            |
| Web-фреймворк                | Litestar 2.24 (`[jwt, standard]`), REST/JSON, async                  |
| БД (source of truth)                | PostgreSQL 17 + SQLAlchemy 2 (async) + Alembic                         |
| Очередь событий         | Kafka (Confluent, topic`edtech.domain.events`)                       |
| Аналитика (read model)       | ClickHouse (ReplacingMergeTree, batch-insert)                          |
| Кэш / rate-limit                   | Redis 7                                                                |
| Почта                            | Yandex SMTP через aiosmtplib (STARTTLS)                           |
| Пароли                          | Argon2 (argon2-cffi)                                                   |
| Контент-санитизация | bleach + tinycss2                                                      |
| Менеджер пакетов       | uv                                                                     |
| Контейнеризация        | Docker Compose (api + workers + postgres + kafka + clickhouse + redis) |
| CI                                    | GitHub Actions (build & push Docker image)                             |
| Тесты                            | pytest + pytest-asyncio                                                |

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
  infrastructure/      # config, db engine, background workers
```

Route handlers остаются тонкими: parsing/validation запроса → authenticated principal → вызов service → формирование DTO/response. Бизнес-правила — в services; доступ к PostgreSQL — через SQLAlchemy repositories. DTO не смешиваются с persistence models.

---

## 4. Доменная модель

### 4.1. Organization и Workspaces

| Сущность    | Назначение                                                                                                                                                                                                                                 |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Organization`    | Компания и основной tenant данных.`id`, `name`, `slug` (unique), `status` (active/suspended).                                                                                                                         |
| `Workspace`       | Учебное пространство.`kind` = `organization` (автоматически при регистрации) или `cross_organization` (явно созданное для совместного использования). |
| `WorkspaceMember` | Членство организации в workspace с правами`can_read`, `can_write`, `can_assign`.                                                                                                                                   |
| `Plan`            | Тариф: Free, Starter, Team.`max_employees`, `price_monthly_usd`.                                                                                                                                                                            |
| `Subscription`    | Подписка организации на план. Одна на организацию.                                                                                                                                                         |

### 4.2. Пользователи и роли

| Сущность                      | Назначение                                                                                                                                                                   |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `User`                              | Пользователь.`organization_id`, `email` (unique per tenant), `role_code`, `status` (pending/active/blocked), `department_id`.                                    |
| `Role`                              | Системная роль:`admin`, `employee`, `methodist`, `department_manager`, `observer`.                                                                              |
| `UserRoleAssignment`                | Назначаемая роль с scope: department, workspace и/или дополнительные permissions. Пользователь может иметь несколько. |
| `OnboardingToken`                   | Одноразовый токен активации (hashed, TTL 72ч).                                                                                                               |
| `CsvImportJob` / `CsvImportError` | Асинхронный импорт сотрудников со статусом и построчными ошибками.                                                           |

### 4.3. Департаменты

| Сущность | Назначение                                                                                                                                                                                                                        |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Department`   | Узел дерева.`organization_id`, `parent_id` (adjacency list, source of truth), `path` (materialized path из ID, производный кэш), `depth`, `status` (active/archived), `name` (unique among siblings). |

Структурные мутации (create/move/delete/restore) сериализуются per-tenant advisory-локом `pg_advisory_xact_lock`. Лимиты: глубина ≤ 10, узлов ≤ 500 (конфигурируется).

### 4.4. Курсы и уроки

| Сущность  | Назначение                                                                                                                                                                                                                                                                                         |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `Course`        | Контейнер для уроков.`organization_id`, `workspace_id`, `title`, `description`.                                                                                                                                                                                                    |
| `Lesson`        | Логический микроурок.`organization_id`, `workspace_id`, `course_id` (**nullable** — урок может быть самостоятельным), `title`, `description`, `status` (draft/published/archived), `current_version_id`, `tags`, `duration_seconds`. |
| `LessonVersion` | Неизменяемый снимок контента.`lesson_id`, `version_number`, `status` (draft/published), `draft_revision`, `title`, `description`, `duration_seconds`, `published_at`.                                                                                              |
| `Block`         | Типизированный элемент урока.`lesson_version_id`, `type`, `position` (unique per version), `payload` (JSONB).                                                                                                                                                              |
| `Asset`         | Метаданные загруженного изображения.`storage_key`, `mime_type`, `size_bytes`, `checksum` (SHA-256).                                                                                                                                                                 |

### 4.5. Назначения и попытки

| Сущность  | Назначение                                                                                                                                                                                                                                                |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Assignment`    | Назначение версии урока сотруднику.`employee_id`, `lesson_id`, `lesson_version_id`, `due_at`, `is_required`, `status` (assigned/in_progress/completed/expired). Unique: `(employee_id, lesson_id, lesson_version_id)`. |
| `Attempt`       | Попытка прохождения.`assignment_id`, `lesson_version_id`, `status` (in_progress/completed/abandoned), `progress_percent`, `score_percent`. Одна активная attempt на assignment (partial unique index).                    |
| `AttemptAnswer` | Ответ на блок.`attempt_id`, `block_id`, `answer_payload`, `is_correct`, `idempotency_key`. Unique: `(attempt_id, block_id)` и `(attempt_id, idempotency_key)`.                                                                            |

### 4.6. События и аудит

| Сущность         | Назначение                                                                                                                                                                                                                                    |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `OutboxEvent`          | Domain event envelope.`event_id` (unique), `event_type`, `event_version`, `occurred_at`, `actor_id`, `organization_id`, `workspace_id`, `department_id`, `aggregate_type`, `aggregate_id`, `payload`, `status`, `attempts`.   |
| `AuditRecord`          | Неизменяемая запись бизнес-действия.`organization_id`, `actor_user_id`, `actor_type`, `action`, `target_type`, `target_id`, `occurred_at`, `request_id`, `changes` (JSONB), `department_scope_ids`. |
| `EmailTask`            | Задача отправки email.`recipient_email`, `template`, `payload`, `status`, `attempts`.                                                                                                                                           |
| `NotificationTemplate` | Настраиваемый шаблон письма.`(organization_id, template_key)` unique, `subject_template`, `body_text_template`, `body_html_template`, `enabled`, `version`.                                                        |

---

## 5. Роли и permissions

### 5.1. Системные роли

| Роль               | Базовые permissions                                                                                               |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `admin`              | `*` — полное управление организацией                                                      |
| `employee`           | `profile:read:self`, `assignments:read:self`, `lessons:take`                                                       |
| `methodist`          | `lessons:manage`, `courses:manage`, `courses:read`                                                                 |
| `department_manager` | `employees:read:department`, `assignments:read:department`, `analytics:read:department`, `audit:read:department` |
| `observer`           | `courses:read`, `assignments:read`, `analytics:read`                                                               |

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
4. Ответ валидируется по snapshot версии; результат сохраняется с `idempotency_key`.
5. После последнего блока сервер рассчитывает `progress_percent` и `score_percent`.
6. Attempt → `completed`; assignment → соответствующий статус.
7. События `attempt.started`, `attempt.answer_submitted`, `attempt.completed`.

---

## 8. Типы блоков и валидация

| Тип                | Payload                                                        | Валидация                                                               |
| --------------------- | -------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| `text`              | `content`                                                    | Непустая строка; sanitize через bleach (whitelist тегов) |
| `image`             | `asset_id`, `alt`                                          | UUID-формат; alt sanitize                                                  |
| `video_link`        | `url`                                                        | Только HTTPS; whitelist хостов: youtube, youtu.be, vimeo, rutube     |
| `question_single`   | `prompt`, `options` (dict 2–10), `correct_option_key`   | key ∈ options; sanitize                                                         |
| `question_multiple` | `prompt`, `options`, `correct_option_keys` (list)        | Непустой unique subset;`scoring_policy: exact_set_v1`                  |
| `question_matching` | `prompt`, `left_items`, `right_items`, `correct_pairs` | 2–10 items, one-to-one mapping;`matching_policy: one_to_one_v1`               |
| `definition_card`   | `term`, `definition`                                       | Непустые; sanitize                                                       |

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

| Method   | Path                   | Назначение                                  |
| -------- | ---------------------- | ----------------------------------------------------- |
| `POST` | `/auth/register`     | Регистрация организации + admin |
| `POST` | `/auth/login`        | Login (email + organization slug + password)          |
| `POST` | `/auth/activate`     | Активация по onboarding token              |
| `POST` | `/auth/organization` | Onboarding: создать организацию     |
| `POST` | `/auth/refresh`      | Обновление JWT                              |
| `GET`  | `/health`            | Health check                                          |

Auth-эндпоинты защищены rate limit (10 запросов/мин).

### 9.2. Users

| Method    | Path                        | Permission    | Назначение                        |
| --------- | --------------------------- | ------------- | ------------------------------------------- |
| `GET`   | `/me`                     | authenticated | Профиль                              |
| `PATCH` | `/me`                     | authenticated | Редактирование профиля |
| `GET`   | `/employees`              | admin/manager | Список (фильтр по department) |
| `POST`  | `/employees`              | admin         | Приглашение                      |
| `GET`   | `/employees/{id}`         | admin/manager | Карточка                            |
| `PATCH` | `/employees/{id}`         | admin         | Изменение                          |
| `POST`  | `/employees/imports`      | admin         | CSV-импорт                            |
| `GET`   | `/employees/imports/{id}` | admin         | Статус job                            |
| `GET`   | `/employees/export`       | admin         | CSV-отчёт                              |

### 9.3. Departments

| Method     | Path                            | Назначение                                                   |
| ---------- | ------------------------------- | ---------------------------------------------------------------------- |
| `GET`    | `/departments`                | Плоский список (фильтры: parent, archived, search) |
| `GET`    | `/departments/tree`           | Всё дерево одним ответом                          |
| `POST`   | `/departments`                | Создать узел                                                |
| `GET`    | `/departments/{id}`           | Узел + счётчики                                            |
| `PATCH`  | `/departments/{id}`           | Переименовать                                             |
| `POST`   | `/departments/{id}/move`      | Переместить поддерево                              |
| `POST`   | `/departments/{id}/archive`   | Архивировать                                               |
| `POST`   | `/departments/{id}/restore`   | Восстановить                                               |
| `DELETE` | `/departments/{id}`           | Удалить пустой лист                                   |
| `GET`    | `/departments/{id}/employees` | Сотрудники поддерева                                |
| `GET`    | `/departments/{id}/subtree`   | Поддерево с пагинацией                             |

### 9.4. Courses & Lessons

| Method     | Path                                | Permission      | Назначение                                                   |
| ---------- | ----------------------------------- | --------------- | ---------------------------------------------------------------------- |
| `GET`    | `/courses`                        | courses:read    | Список                                                           |
| `POST`   | `/courses`                        | courses:manage  | Создать                                                         |
| `PATCH`  | `/courses/{id}`                   | courses:manage  | Изменить                                                       |
| `DELETE` | `/courses/{id}`                   | admin           | Удалить (без уроков)                                   |
| `GET`    | `/lessons`                        | authenticated   | Список (scoped)                                                  |
| `POST`   | `/lessons`                        | lessons:manage  | Создать (с курсом или самостоятельный) |
| `GET`    | `/lessons/{id}`                   | context         | Метаданные                                                   |
| `PATCH`  | `/lessons/{id}`                   | lessons:manage  | Изменить метаданные                                  |
| `DELETE` | `/lessons/{id}`                   | lessons:manage  | Удалить                                                         |
| `POST`   | `/lessons/{id}/blocks`            | lessons:manage  | Добавить блок                                              |
| `PATCH`  | `/lessons/{id}/blocks/order`      | lessons:manage  | Reorder блоков                                                   |
| `DELETE` | `/lessons/{id}/blocks/{block_id}` | lessons:manage  | Удалить блок                                                |
| `POST`   | `/lessons/{id}/images`            | lessons:manage  | Загрузить изображение                              |
| `GET`    | `/lessons/images/{asset_id}`      | context         | Получить изображение                                |
| `POST`   | `/lessons/{id}/publish`           | lessons:publish | Опубликовать                                               |
| `GET`    | `/lessons/{id}/versions`          | lessons:manage  | История версий                                            |
| `GET`    | `/lessons/{id}/versions/{n}`      | context         | Конкретная версия (с блоками)                  |

### 9.5. Assignments & Attempts

| Method   | Path                           | Permission    | Назначение                                       |
| -------- | ------------------------------ | ------------- | ---------------------------------------------------------- |
| `GET`  | `/assignments`               | authenticated | Свои или admin filter                               |
| `POST` | `/assignments`               | admin/assign  | Назначить (lesson/course + employees/departments) |
| `GET`  | `/assignments/{id}`          | owner/admin   | Статус и прогресс                           |
| `POST` | `/assignments/{id}/attempts` | owner/admin   | Начать/продолжить attempt                  |
| `GET`  | `/attempts/{id}/next-block`  | owner/admin   | Следующий блок                                |
| `POST` | `/attempts/{id}/answers`     | owner/admin   | Ответ                                                 |
| `POST` | `/attempts/{id}/complete`    | owner/admin   | Завершить                                         |

### 9.6. Analytics, Dashboard, Leaderboard

| Method  | Path                            | Permission    | Назначение                                            |
| ------- | ------------------------------- | ------------- | --------------------------------------------------------------- |
| `GET` | `/dashboard/employee`         | employee      | Назначения, progress, score                           |
| `GET` | `/dashboard/admin`            | admin         | Сводка по организации                        |
| `GET` | `/analytics/lessons/{id}`     | admin         | Assigned/completed/accuracy                                     |
| `GET` | `/analytics/departments`      | admin         | Свёртка по корневым департаментам |
| `GET` | `/analytics/departments/{id}` | admin         | Поддерево + разбивка по детям           |
| `GET` | `/analytics/employees/export` | admin         | CSV-отчёт                                                  |
| `GET` | `/leaderboard`                | authenticated | Рейтинг (tenant scope)                                   |

### 9.7. Notification Templates, Roles, Audit

| Method     | Path                                       | Permission       | Назначение                                     |
| ---------- | ------------------------------------------ | ---------------- | -------------------------------------------------------- |
| `GET`    | `/notification-templates`                | templates:manage | Список                                             |
| `GET`    | `/notification-templates/{key}`          | templates:manage | Деталь + переменные                      |
| `PUT`    | `/notification-templates/{key}`          | templates:manage | Валидация + новая версия             |
| `POST`   | `/notification-templates/{key}/preview`  | templates:manage | Preview без отправки                          |
| `GET`    | `/users/roles`                           | admin            | Роли пользователя                        |
| `POST`   | `/users/{employee_id}/roles/{role_code}` | admin            | Назначить роль                              |
| `DELETE` | `/users/{employee_id}/roles/{role_code}` | admin            | Отозвать роль                                |
| `GET`    | `/audit-log`                             | admin/manager    | Журнал (фильтры, cursor-пагинация) |

### 9.8. Subscriptions & Plans

| Method  | Path              | Permission    | Назначение                    |
| ------- | ----------------- | ------------- | --------------------------------------- |
| `GET` | `/subscription` | admin         | Текущий план и лимиты |
| `GET` | `/plans`        | authenticated | Free, Starter, Team                     |

### 9.9. Workspaces

| Method     | Path                                       | Permission | Назначение                        |
| ---------- | ------------------------------------------ | ---------- | ------------------------------------------- |
| `GET`    | `/workspaces`                            | admin      | Список                                |
| `POST`   | `/workspaces`                            | admin      | Создать                              |
| `GET`    | `/workspaces/{id}`                       | admin      | Деталь                                |
| `PATCH`  | `/workspaces/{id}`                       | admin      | Изменить                            |
| `POST`   | `/workspaces/{id}/members`               | admin      | Добавить организацию     |
| `PATCH`  | `/workspaces/{id}/members/{org_id}`      | admin      | Изменить права                 |
| `DELETE` | `/workspaces/{id}/members/{org_id}`      | admin      | Удалить                              |
| `POST`   | `/workspaces/{id}/invitations`           | admin      | Пригласить организацию |
| `POST`   | `/workspaces/invitations/{token}/accept` | admin      | Принять приглашение       |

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

**Operations:** `csv_import.started`, `csv_import.completed`, `audit.action_recorded`, `subscription.viewed`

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

| Свойство  | Гарантия                                                                                                                                                                                  |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Atomicity         | Состояние + событие + audit record сохраняются в одной PostgreSQL-транзакции. Rollback не оставляет ни события, ни аудита. |
| Delivery          | At-least-once через outbox publisher. Kafka producer —`acks="all"`, `enable_idempotence=True`.                                                                                          |
| Ordering          | Key =`organization_id` → события одной организации идут в одну Kafka-партицию, сохраняя порядок.                                        |
| Dedup             | Consumers идемпотентны по`event_id`: ClickHouse — `ReplacingMergeTree` + in-process set; notifications — по `email_task_id`.                                              |
| Retry             | Publisher: max 5 попыток →`failed`. Email: max 3 попытки, backoff 30с. CSV: stale recovery через 10 мин.                                                                |
| Failure isolation | Отказ Kafka, ClickHouse или SMTP не откатывает пользовательскую транзакцию и не блокирует HTTP-запрос.                            |
| DLQ               | Topic`edtech.domain.dlq` для сообщений, превысивших лимит попыток (инфраструктурная политика).                                       |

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

| Worker                          | Назначение                                                                          |
| ------------------------------- | --------------------------------------------------------------------------------------------- |
| `outbox_publisher_loop`       | Публикация pending outbox events в Kafka                                           |
| `email_worker_loop`           | Отправка писем с retry/backoff (max 3 попытки, 30с backoff)             |
| `notifications_consumer_loop` | Kafka → SMTP                                                                                 |
| `csv_import_worker_loop`      | Обработка CSV jobs (восстановление stale jobs через 10 мин)    |
| `analytics_consumer_loop`     | Kafka → ClickHouse батчами (500 events / 5с), in-process дедуп по`event_id` |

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

Фиксируемые действия: создание/изменение/архивация/удаление департаментов, курсов, уроков, версий; назначения; приглашения/активации/изменения пользователей; выдача/отзыв ролей; изменение шаблонов; административный экспорт.

Запись содержит: `actor_user_id`, `actor_type` (user/system), `action`, `target_type`, `target_id`, `occurred_at`, `request_id`, `changes` (allowlisted before/after), `department_scope_ids`.

Не включается в аудит: пароли, токены, ответы учащихся, правильные ключи, rendered email body.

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
- Security headers: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.
- Request-id correlation для аудита и логирования.
- Uploads: magic-bytes идентификация (PNG, JPEG, GIF, WebP); лимит 5 MB; SHA-256 checksum.
- Video URLs: только HTTPS; whitelist провайдеров.
- SQL — только через ORM bindings; parameterized queries.
- CORS, secrets — через environment variables.
- Кросс-tenant доступ через workspace проверяется отдельно для read/write/assign.

---

## 16. Конфигурация

Все настройки — через environment variables (`.env`). См. `.env.example`.

| Группа | Ключевые переменные                                                         |
| ------------ | --------------------------------------------------------------------------------------------- |
| App          | `ENVIRONMENT`, `DEBUG`, `API_PREFIX` (`/api/v1`), `CORS_ORIGINS`                    |
| PostgreSQL   | `DATABASE_URL` (asyncpg), pool size/overflow                                                |
| Redis        | `REDIS_URL`                                                                                 |
| JWT          | `JWT_SECRET`, `JWT_ACCESS_TOKEN_EXPIRE_MINUTES`, `JWT_REFRESH_TOKEN_EXPIRE_DAYS`        |
| Kafka        | `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_TOPIC_DOMAIN_EVENTS`                                    |
| ClickHouse   | `CLICKHOUSE_HOST`, `CLICKHOUSE_PORT` (9000), `CLICKHOUSE_DATABASE`                      |
| SMTP         | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_USE_TLS`              |
| Departments  | `DEPARTMENTS_MAX_DEPTH` (10), `DEPARTMENTS_MAX_PER_ORG` (500)                             |
| CSV          | `CSV_MAX_FILE_SIZE_BYTES` (5 MB), `CSV_MAX_ROWS` (10000), `CSV_AUTO_CREATE_DEPARTMENTS` |
| Images       | `LESSON_IMAGE_MAX_FILE_SIZE_BYTES` (5 MB), `LESSON_IMAGE_STORAGE_PATH`                    |
| Rate limit   | `RATE_LIMIT_ATTEMPTS` (10), `RATE_LIMIT_WINDOW_SECONDS` (60)                              |
| Workers      | `WORKER_POLL_INTERVAL`, `EMAIL_MAX_RETRIES` (3), `EMAIL_RETRY_BACKOFF_SECONDS` (30)     |
| Onboarding   | `ONBOARDING_TOKEN_TTL_HOURS` (72), `PUBLIC_BASE_URL`                                      |

В production `JWT_SECRET` должен быть установлен в реальный секрет (валидируется при `ENVIRONMENT=production`).

---

## 17. Деплой

### Docker Compose

```bash
docker compose up -d --build
```

Сервисы:

| Сервис   | Порт  | Назначение                                                                   |
| -------------- | --------- | -------------------------------------------------------------------------------------- |
| `api`        | 8000      | Litestar REST API (`/api/v1`)                                                        |
| `workers`    | —        | Outbox publisher, email sender, notifications consumer, CSV import, analytics consumer |
| `postgres`   | 5432      | Source of truth                                                                        |
| `kafka`      | 9092      | Domain events                                                                          |
| `clickhouse` | 8123/9000 | Analytics read model                                                                   |
| `redis`      | 6379      | Rate limiting / cache                                                                  |
| `zookeeper`  | 2181      | Kafka coordination                                                                     |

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
