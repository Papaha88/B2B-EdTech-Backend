# B2B EdTech LMS Backend

Multi-tenant платформа для корпоративного обучения сотрудников через короткие линейные микроуроки.

**Стек:** Python 3.14, Litestar, PostgreSQL (SQLAlchemy + Alembic), Kafka (transactional outbox), ClickHouse (analytics read model), Redis, Yandex SMTP.

> Полная спецификация продукта: [`docs/PRODUCT_SPECIFICATION.md`](docs/PRODUCT_SPECIFICATION.md) — стек, доменная модель, все эндпоинты, роли, события, архитектура и кодинг-конвенции.

## Быстрый старт (Docker)

```bash
docker compose up -d --build
```

Поднимаются сервисы:

| Сервис | Порт | Назначение |
|---|---|---|
| `api` | 8000 | Litestar REST API (`/api/v1`) |
| `workers` | — | Outbox publisher, Kafka-triggered SMTP sender, email retry poller, CSV import, analytics consumer |
| `postgres` | 5432 | Source of truth (users, lessons, assignments, attempts) |
| `kafka` | 9092 | Domain events (topic `edtech.domain.events`) |
| `clickhouse` | 8123/9000 | Аналитические события (batch insert) |
| `redis` | 6379 | Rate limiting / cache (зарезервировано) |

Для отправки писем укажите `SMTP_USER` и `SMTP_PASSWORD` в `.env` (для Яндекс ID с двухфакторной аутентификацией используйте пароль приложения). API и worker используют Yandex SMTP (`smtp.yandex.ru:587`, STARTTLS); отправитель берется из `SMTP_USER`.

Миграции применяются автоматически при старте `api` (`alembic upgrade head`).

Health check: `GET http://localhost:8000/api/v1/health`  
OpenAPI schema: `http://localhost:8000/api/v1/schema/openapi.json`  
Swagger UI: `http://localhost:8000/api/v1/schema/swagger/` — кнопка Authorize принимает JWT access token из `POST /api/v1/auth/login` (без префикса `Bearer `)

## Локальная разработка (без Docker)

```bash
uv sync
cp .env.example .env   # отредактируйте при необходимости
alembic upgrade head
uvicorn main:app --reload
python -m app.infrastructure.workers   # отдельным процессом
```

## Основной сценарий (curl)

```bash
# 1. Регистрация организации + admin
curl -X POST http://localhost:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"organization_name":"Acme","admin_email":"admin@acme.com","admin_password":"Passw0rd123","admin_first_name":"Alice","admin_last_name":"Admin"}'

# 2. Login (email + organization slug + password)
curl -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@acme.com","password":"Passw0rd123","organization_slug":"acme"}'

# 3. Приглашение сотрудника (письмо с onboarding-ссылкой уходит через Yandex SMTP)
curl -X POST http://localhost:8000/api/v1/employees \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"email":"bob@acme.com","first_name":"Bob","last_name":"Builder"}'

# 4. Создание курса и урока внутри курса
curl -X POST http://localhost:8000/api/v1/courses -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"title":"Safety Training"}'
# Укажите id курса из ответа в $COURSE_ID
curl -X POST http://localhost:8000/api/v1/lessons -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d "{\"course_id\":\"$COURSE_ID\",\"title\":\"Safety Basics\"}"
# Самостоятельный урок (без курса) — course_id можно опустить
curl -X POST http://localhost:8000/api/v1/lessons -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"title":"Fire Safety Quick Brief"}'
curl -X POST http://localhost:8000/api/v1/lessons/$LESSON_ID/blocks \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"type":"question_single","payload":{"prompt":"2+2?","options":{"a":"4","b":"5"},"correct_option_key":"a"}}'
curl -X POST http://localhost:8000/api/v1/lessons/$LESSON_ID/publish -H "Authorization: Bearer $TOKEN"

# 5. Назначение курса (создаёт назначения на опубликованные уроки и отправляет email)
curl -X POST http://localhost:8000/api/v1/assignments -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"course_id\":\"$COURSE_ID\",\"employee_ids\":[\"$EMP_ID\"],\"is_required\":true}"
# Назначение отдельного урока, попытка, ответы и завершение
curl -X POST http://localhost:8000/api/v1/assignments -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"lesson_id\":\"$LESSON_ID\",\"employee_ids\":[\"$EMP_ID\"],\"is_required\":true}"
```

## Архитектура

```
app/
  api/                 # Litestar controllers, DTOs, exception mapping
  auth/                # JWT, Argon2 hashing, guards/permissions (RBAC+ABAC)
  organizations/       # organization/workspace/membership/subscription
  departments/         # department tree (adjacency + materialized path)
  users/               # employees, invitations, CSV import, onboarding
  courses/             # tenant-scoped course administration
  lessons/             # lessons, versions, blocks, MDX validation, image storage
  assignments/         # assignment lifecycle (employee / department)
  attempts/            # player, answers, progress and scoring
  achievements/        # employee achievements and level progress
  analytics/           # dashboards, leaderboard, CSV report, ClickHouse
  events/              # transactional outbox, Kafka publisher
  notifications/       # email tasks, SMTP, editable templates
  calendar/            # corporate calendar: meetings, study slots, RSVP, Free/Busy
  subscriptions/       # plans (Free, Starter, Team)
  audit/               # AuditRecord, request_id correlation
  infrastructure/      # config, db engine, workers
```

Ключевые инварианты:

- **Tenant isolation**: каждый запрос фильтруется по `organization_id` до бизнес-логики; чужие объекты возвращают единый `404`.
- **Версионирование**: опубликованная `LessonVersion` неизменяема; редактирование создаёт новый draft; `Attempt` фиксирует версию.
- **Outbox**: состояние + событие сохраняются в одной транзакции PostgreSQL; отдельный publisher доставляет в Kafka; consumers идемпотентны по `event_id`.
- **Сервер — источник истины**: порядок блоков, правильность ответов, progress, score и completion рассчитываются только на сервере; `correct_option_key` никогда не отдаётся клиенту.
- **Идемпотентность**: повторный ответ с тем же `idempotency_key` не дублирует результат; повторный CSV-импорт не создаёт дубликаты сотрудников.
- **Audit log**: неизменяемый журнал бизнес-действий с tenant и department scope.

## Достижения сотрудников

`GET /api/v1/achievements/me` возвращает достижения текущего сотрудника: общий
прогресс, заработанные уровни и все уровни каждой ачивки. Для каждого уровня
указаны цель, текущий прогресс, процент выполнения и статус `achieved`, поэтому
клиент может показать как уже выполненные, так и ожидающие уровни. В список
входят первый урок, этапы за 5/10/25/50/75 уроков, серии занятий в течение
3/7/30 дней, идеальные результаты (5/20), средний балл 90%, завершение урока
в день назначения, обязательные назначения и места в рейтинге организации.
Также есть бонус за завершённый урок после незавершённой попытки. Серия —
максимум последовательных календарных дней по UTC; рейтинг использует тот же
порядок сортировки, что и рейтинг организации. Когда сотрудник впервые
получает уровень, после завершения урока он получает уведомление в приложении;
повторная обработка события не создаёт повторных уведомлений. Выдача уровня
фиксируется audit-записью `achievement.earned` и одноимённым доменным событием
в transactional outbox; уведомление создаётся из этого события.

## AI-ассистент

`POST /api/v1/ai/execute` (SSE) выбирает сценарий параметром `action_type`; `GET /api/v1/ai/scenarios` отдаёт список доступных вызывающему сценариев и нужных им полей.

- Сотрудник: `lesson_qa` (вопросы по назначенным урокам), `lesson_summary` (TL;DR в 5–7 пунктах), `practice` («проверь меня»: три вопроса по очереди), `recommend` («что поучить дальше» — только из назначенных незавершённых).
- Администратор: `improve_text` / `shorten_text` / `generate_block` (`block_type`: `text`, `question_single`, `definition_card`) — результат приходит как предложение (`proposal`) и применяется только после `POST /ai/proposals/{id}/apply`; `analytics_qa` — ответы по текстовой сводке; `agent` — свободный агент с инструментами.

Ответы `lesson_qa` строятся по базе знаний уроков (векторный поиск в Qdrant, права проверяются в PostgreSQL до промпта) и возвращают `is_from_knowledge_base` и проверенные `sources`. Для работы поиска задайте `QDRANT_URL` и один раз вызовите `POST /api/v1/ai/index/rebuild` (admin).

Полный контракт для FE и BE, права и границы MVP: [`docs/AGENTS.md`](docs/AGENTS.md), разделы 21, 26 и 27.

Если ответа нет в материалах, ассистент отвечает из общих знаний (по умолчанию только по рабочим/учебным темам; `AI_GENERAL_KNOWLEDGE_SCOPE`) и помечает такой ответ (`is_from_knowledge_base: false`, `notice`). Под ответом можно нажать «Спросить методолога» — `POST /api/v1/ai/chat/messages/{id}/escalate` создаёт запись в журнале и письмо автору урока или администраторам.

## Веб-клиент и офлайн-режим (серверная часть)

Если задан `STATIC_DIR`, API раздаёт собранный PWA с того же origin: `index.html`, `sw.js` и манифест всегда ревалидируются, `assets/*` — immutable, отсутствующий файл — JSON 404 (не HTML). Ответы API — `no-store`. `GET /api/v1/version` и заголовок `X-App-Version` сообщают версию; клиент шлёт `X-Client-Version`, при `MIN_CLIENT_VERSION` старая сборка получает `426 CLIENT_OUTDATED`. HSTS и редирект на HTTPS настраиваются `HSTS_MAX_AGE_SECONDS` и `HTTPS_REDIRECT`. Контракт и порядок выкладки: [`docs/AGENTS.md`](docs/AGENTS.md), раздел 22.

### Офлайн-пакеты уроков

`GET /api/v1/offline/lessons` — манифест открытых назначений сотрудника (версия пакета, размеры, ограничения); `GET /api/v1/offline/lessons/{assignment_id}` — пакет урока: блоки без ключей правильных ответов и список ресурсов (изображения с размером и SHA-256; внешние видео помечены `offline_available: false`). Режим скачивания, матрица типов контента и статус «Доступно офлайн»: [`docs/AGENTS.md`](docs/AGENTS.md), раздел 23.

## Корпоративный календарь

`GET/POST /api/v1/calendar/events`, `PATCH/DELETE /calendar/events/{id}`, `POST /calendar/events/{id}/rsvp`, `POST /calendar/free-busy`, `GET /calendar/lessons` (панель назначенных уроков), `GET /calendar/people` (поиск коллег). Внутренние встречи, учебные слоты (длительность из урока), дедлайны назначений как All-Day, RSVP, приглашения по SMTP; Free/Busy отдаёт только занятые интервалы своей компании. Синхронизация с Google Calendar — следующий этап. Контракт, приватность, допущения и открытые вопросы: [`docs/AGENTS.md`](docs/AGENTS.md), раздел 24.

## Департаменты (древовидные)

Организация → дерево департаментов → работники. Структура: `parent_id` (adjacency list, source of truth) + `path` (materialized path из ID, производный кэш для O(index) запросов поддерева). Структурные мутации (create/move/delete/restore) сериализуются per-tenant advisory-локом `pg_advisory_xact_lock`; каждая мутация — транзакция + outbox event.

```bash
# Создание ветки
curl -X POST http://localhost:8000/api/v1/departments -H "Authorization: ******" \
  -H "Content-Type: application/json" -d '{"name":"Engineering","parent_id":"<root_id>"}'

# Всё дерево одной выборкой
curl http://localhost:8000/api/v1/departments/tree -H "Authorization: ******"

# Перемещение поддерева
curl -X POST http://localhost:8000/api/v1/departments/$DEPT_ID/move -H "Authorization: ******" \
  -H "Content-Type: application/json" -d '{"new_parent_id":"<other_root_id>"}'

# Назначение урока целому департаменту (снимок активных сотрудников поддерева)
curl -X POST http://localhost:8000/api/v1/assignments -H "Authorization: ******" \
  -H "Content-Type: application/json" \
  -d "{\"lesson_id\":\"$LESSON_ID\",\"department_ids\":[\"$DEPT_ID\"],\"is_required\":true}"

# Аналитика по департаментам
curl http://localhost:8000/api/v1/analytics/departments -H "Authorization: ******"
```

Правила: имена уникальны среди siblings; глубина ≤ `DEPARTMENTS_MAX_DEPTH` (10); узлов ≤ `DEPARTMENTS_MAX_PER_ORG` (500); `DELETE` — только пустой лист; архивация скрывает узел из списков, но не трогает поддерево и сотрудников. CSV-импорт принимает путь в колонке `department` (`HQ/Engineering/Backend`), отсутствующие ветки создаются каскадно (`CSV_AUTO_CREATE_DEPARTMENTS=true`).

## Тесты

```bash
uv run pytest
```

## Переменные окружения

См. `.env.example`. Все секреты (JWT, SMTP, БД) передаются только через environment; значения по умолчанию не являются production-credentials.
