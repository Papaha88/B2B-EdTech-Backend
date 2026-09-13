# B2B EdTech LMS: техническое задание на MVP

**Версия:** 1.0  
**Статус:** рабочая спецификация для реализации MVP  
**Дата:** 2026-09-12  
**Целевой срок:** базовый MVP за один месяц разработки  
**Язык API:** English identifiers, human-readable content may be Russian  

## 1. Назначение продукта

B2B EdTech LMS - multi-tenant платформа для корпоративного обучения сотрудников через короткие линейные микроуроки.

Администратор организации создаёт сотрудников, собирает уроки из последовательности блоков, назначает уроки с дедлайнами и получает базовую аналитику. Сотрудник видит свои назначения, последовательно проходит уроки, отвечает на вопросы и видит личный прогресс.

Система проектируется как AI-native платформа, однако AI-генерация уроков и AI-ассистент не входят в MVP. Архитектура должна оставлять границы для последующего подключения AI-сервисов без изменения модели tenant isolation, версий уроков и событий.

## 2. Цели MVP

MVP считается успешным, если администратор может:

1. Зарегистрировать организацию и получить изолированное учебное пространство.
2. Добавить сотрудников вручную или через CSV.
3. Создать микроурок из поддерживаемых блоков и опубликовать его.
4. Назначить опубликованный урок одному или нескольким сотрудникам с дедлайном и признаком обязательности.
5. Получить базовые метрики по прохождению и выгрузить отчёт в CSV.
6. Управлять доступом через роли `admin` и `employee`.

Сотрудник должен иметь возможность:

1. Безопасно активировать учётную запись и войти в систему.
2. Просматривать назначенные уроки и свой прогресс.
3. Последовательно проходить блоки урока.
4. Отвечать на вопросы и получать рассчитанный сервером результат.
5. Просматривать разрешённый рейтинг сотрудников своей организации или workspace.

## 3. Границы MVP

### 3.1. Входит в MVP

- Регистрация организации и первого администратора.
- Один изолированный tenant на организацию.
- Роли `admin` и `employee`.
- Ручное создание сотрудника.
- Асинхронный CSV-импорт сотрудников.
- Отправка onboarding и assignment email через SMTP.
- Создание, редактирование, сохранение черновика и публикация микроурока.
- Линейный порядок блоков с операцией добавления блока.
- Блоки `text`, `image`, `video_link`, `question_single`, `definition_card`.
- Версионирование опубликованного контента.
- Назначение урока конкретным сотрудникам.
- Дедлайн и обязательность назначения.
- Плеер урока с прогрессом и проверкой вопросов.
- Dashboard сотрудника и администратора.
- Базовая аналитика и CSV-отчёт.
- Kafka-события пользовательских действий.
- Batch-загрузка аналитических событий в ClickHouse.
- Отображение планов Free, Starter и Team без автоматического биллинга.
- Адаптивная работа API для web/PWA-клиента.

### 3.2. Не входит в MVP

- AI-генерация урока из документа.
- AI-чат и AI-ассистент.
- Адаптивные траектории обучения.
- Полноценный offline-first режим и синхронизация.
- SCORM/xAPI.
- Интеграции с CRM, ERP, Telegram, Slack, Mattermost и Bitrix.
- Расширенные роли методиста, руководителя, наблюдателя.
- Автоматические правила назначения.
- Drag-and-drop редактор.
- Множественный выбор и другие сложные типы вопросов.
- Комментарии, социальные реакции, рекомендации и сообщества.
- Сертификаты.
- Полноценный платёжный шлюз и автоматическое списание.
- Нативные iOS/Android приложения.
- On-premise развёртывание.
- Пользовательский контент с модерацией.
- Глубокая аналитика по внешним KPI.

## 4. Термины и контекст

- **Organization** - компания и основной tenant данных.
- **Educational workspace** - учебное пространство организации. В простом сценарии создаётся автоматически при регистрации.
- **Cross-organization workspace** - явно созданное пространство, в котором несколько организаций могут совместно использовать разрешённые курсы или материалы.
- **Admin** - пользователь, управляющий сотрудниками, уроками, назначениями и аналитикой в доступном tenant/workspace.
- **Employee** - пользователь, проходящий назначенные ему уроки.
- **Lesson** - логическая сущность микроурока с метаданными и версиями.
- **Lesson version** - неизменяемый опубликованный снимок контента урока.
- **Assignment** - назначение конкретной версии логического урока сотруднику.
- **Attempt** - попытка прохождения assignment сотрудником.
- **Block** - один элемент линейного урока.
- **Event** - доменное событие о значимом действии в системе.

## 5. Роли и permissions

### 5.1. Роли

| Permission | Admin | Employee |
|---|---:|---:|
| Просматривать свой профиль | Да | Да |
| Просматривать назначенные себе уроки | Да | Да |
| Проходить назначенные уроки | Да | Да |
| Просматривать рейтинг в доступном scope | Да | Да |
| Управлять сотрудниками | Да | Нет |
| Импортировать сотрудников | Да | Нет |
| Создавать и редактировать уроки | Да | Нет |
| Публиковать уроки | Да | Нет |
| Назначать уроки | Да | Нет |
| Просматривать агрегированную аналитику | Да | Нет |
| Экспортировать отчёт | Да | Нет |
| Управлять настройками организации | Да | Нет |

Права должны проверяться на сервере для каждого endpoint. Наличие роли в JWT не заменяет проверку, что пользователь активен и имеет доступ к запрошенному tenant/workspace.

### 5.2. Tenant isolation

1. Каждая организация получает уникальный `organization_id`.
2. Все tenant-owned записи имеют явный tenant-контекст.
3. Репозитории и application services применяют tenant filter до чтения или изменения данных.
4. Идентификаторы из URL не являются доказательством права доступа.
5. При отсутствии доступа система по возможности возвращает одинаковый `404 Not Found`, чтобы не раскрывать существование чужого объекта.
6. Cross-organization доступ возможен только через membership в конкретном `CrossOrganizationWorkspace` и через разрешение на конкретный ресурс.
7. В workspace нельзя автоматически получить доступ ко всем данным участвующей организации.

## 6. Основные пользовательские сценарии

### 6.1. Регистрация организации

1. Клиент отправляет email и пароль первого администратора.
2. Backend валидирует email, сложность пароля и отсутствие активной регистрации с этим email.
3. В одной транзакции создаются `Organization`, основной workspace, первый `User`, membership пользователя и `Subscription` на плане Free.
4. Backend генерирует уникальный корпоративный идентификатор/slug организации.
5. Пароль сохраняется только в виде безопасного password hash.
6. Возвращается JWT-сессия и данные созданного workspace.
7. Публикуется событие `organization.created`.

Регистрация должна быть идемпотентной по email только на уровне бизнес-правила: повторная отправка не должна создавать второго администратора или второй tenant.

### 6.2. Добавление сотрудника вручную

1. Admin отправляет email, имя, фамилию, а также опциональные должность и department.
2. Backend проверяет уникальность email в пределах tenant.
3. Создаётся неактивный или pending user с ролью `employee`.
4. Генерируется одноразовый onboarding token с ограниченным сроком действия.
5. В фоне ставится email-задача.
6. При переходе по ссылке сотрудник задаёт собственный пароль и активирует аккаунт.
7. Публикуется событие `user.invited` и затем `user.activated`.

MVP не должен отправлять сотруднику постоянный пароль в открытом виде и не должен возвращать его в API-ответе.

### 6.3. CSV-импорт сотрудников

Поддерживаемый заголовок CSV:

```text
email,first_name,last_name,position,department
```

Правила:

- `email`, `first_name`, `last_name` обязательны.
- `position` и `department` опциональны.
- Входной файл имеет ограничение размера, заданное конфигурацией.
- Заголовки сравниваются по точному согласованному набору.
- Дубликаты email внутри файла и существующих пользователей фиксируются как ошибки строк.
- Ошибка одной строки не должна скрывать ошибки остальных строк.
- Обработка выполняется асинхронно в рамках `CsvImportJob`.
- Повторная обработка одной job не создаёт дубликатов.
- API возвращает статус job, количество созданных, пропущенных и ошибочных строк.

Статусы job: `pending`, `processing`, `completed`, `completed_with_errors`, `failed`.

### 6.4. Создание и публикация урока

1. Admin создаёт урок с названием и необязательными метаданными.
2. Backend создаёт draft-версию с пустым или начальным списком блоков.
3. Admin добавляет блоки в линейном порядке.
4. Backend валидирует тип и payload каждого блока.
5. Admin сохраняет draft или публикует урок.
6. При публикации backend проверяет обязательные поля и целостность контента.
7. Создаётся неизменяемая published `LessonVersion`.
8. Только опубликованную версию можно назначать сотрудникам.

Редактирование опубликованного урока не меняет опубликованную версию. Backend создаёт новый draft на основе последней версии; новая публикация получает следующий номер версии.

### 6.5. Назначение урока

1. Admin выбирает опубликованный урок и одного или нескольких сотрудников.
2. Указывает `due_at` и `is_required`.
3. Backend проверяет доступ к уроку и всем сотрудникам.
4. Для каждого сотрудника создаётся отдельный assignment с уникальностью по employee, lesson и активной версии/политике назначения.
5. Операция выполняется транзакционно.
6. После фиксации состояния создаются события и email tasks.
7. Сотрудник видит назначение со статусом `assigned`.

Если опубликована новая версия после назначения, существующее назначение продолжает ссылаться на зафиксированную версию. Переназначение на новую версию выполняется отдельной административной операцией.

### 6.6. Прохождение урока

1. Employee открывает доступное assignment.
2. Backend создаёт или возвращает активную attempt.
3. Attempt фиксирует `lesson_version_id`.
4. Клиент запрашивает блоки последовательно, без возможности подменить порядок или правильный ответ.
5. При отправке ответа backend валидирует формат ответа, проверяет его по snapshot версии и сохраняет результат.
6. После прохождения последнего блока backend рассчитывает итоговый progress и score.
7. Attempt получает статус `completed`, assignment получает соответствующий статус.
8. Публикуются события начала, ответа и завершения.

Повторная отправка одного ответа с тем же idempotency key не должна удваивать результат или аналитическое событие.

## 7. Контент урока

### 7.1. Метаданные Lesson

- `id` - UUID.
- `organization_id` или `workspace_id` - владелец/контекст.
- `title` - обязательная строка с ограничением длины.
- `description` - необязательная строка.
- `cover_asset_id` - необязательная ссылка на storage asset.
- `duration_seconds` - ручное или рассчитанное значение.
- `tags` - список нормализованных тегов.
- `status` - `draft` или `published` на логическом уровне.
- `current_version_id`.
- `created_by`, `created_at`, `updated_at`.

### 7.2. Поддерживаемые блоки

| Type | Назначение | Обязательные данные |
|---|---|---|
| `text` | Текстовый MDX/markdown-контент | sanitized content |
| `image` | Изображение | asset reference, alt text |
| `video_link` | Видео по внешней ссылке | validated URL, provider metadata if available |
| `question_single` | Вопрос с одним правильным ответом | prompt, options, correct option key |
| `definition_card` | Термин и определение | term, definition |

Для каждого блока хранятся `id`, `type`, `position`, `payload` и metadata. `position` должен быть уникальным в пределах версии урока.

Произвольное выполнение JS/MDX запрещено. MDX должен проходить серверную санитизацию и проверку разрешённых компонентов. Внешние video URL валидируются по разрешённому протоколу и правилам безопасности.

### 7.3. Продолжительность

MVP поддерживает:

- ручное значение `duration_seconds`; или
- серверный расчёт по типу и объёму блоков, если ручное значение не задано.

Конкретная формула расчёта должна быть детерминированной и версионируемой. Клиентское значение продолжительности не считается доверенным без серверной валидации.

## 8. Модель данных

Минимальный набор PostgreSQL-сущностей:

| Entity | Основные поля и ограничения |
|---|---|
| `organizations` | `id`, `name`, `slug`, `status`, timestamps; unique slug |
| `workspaces` | `id`, `kind`, `owner_organization_id`, status |
| `workspace_members` | workspace, organization/user membership; unique pair |
| `users` | `id`, `organization_id`, email, names, password_hash, status, timestamps; unique tenant email |
| `roles` / `user_roles` | role code and assignment; MVP admin/employee |
| `departments` | organization, name; unique within organization |
| `lessons` | logical lesson metadata and owner context |
| `lesson_versions` | lesson, version number, status, mdx/content snapshot, published_at; immutable after publish |
| `blocks` | lesson version, type, position, validated payload |
| `assignments` | employee, lesson version, due_at, is_required, status, unique business key |
| `attempts` | assignment, lesson version, employee, status, progress, score |
| `attempt_answers` | attempt, block, answer payload, is_correct, answered_at, idempotency key |
| `assets` | storage key, MIME, size, checksum, owner context |
| `csv_import_jobs` | owner, source metadata, status, counters, error summary |
| `csv_import_errors` | job, row number, field, safe error code/message |
| `subscriptions` | organization, plan code, status, dates |
| `outbox_events` | event envelope, aggregate, status, attempts, timestamps |
| `onboarding_tokens` | user, hashed token, expires_at, used_at |

Все внешние ключи должны быть явными. Для tenant keys, email, status/due date, assignment lookup и event delivery создаются индексы. Soft delete применяется только там, где это необходимо для сохранения истории; удаление не должно нарушать прошлые attempts и отчётность.

## 9. REST API

Все endpoints имеют префикс `/api/v1`. Формат даты и времени: ISO 8601 UTC. Идентификаторы: UUID. Списки используют `limit`, `offset` или cursor-пагинацию по единому стандарту проекта.

### 9.1. Public/auth endpoints

| Method | Path | Назначение |
|---|---|---|
| `POST` | `/auth/register` | Регистрация организации и admin |
| `POST` | `/auth/login` | Получение JWT |
| `POST` | `/auth/activate` | Установка пароля по onboarding token |
| `POST` | `/auth/refresh` | Обновление сессии, если включено политикой JWT |
| `GET` | `/health` | Health check без бизнес-данных |

`POST /auth/login` принимает корпоративный login/slug и password либо согласованный email-based login. Контракт должен выбрать один канонический вариант и не принимать tenant id из ненадёжного body без проверки.

### 9.2. User и employee endpoints

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/me` | authenticated | Текущий профиль и context |
| `PATCH` | `/me` | authenticated | Разрешённые поля профиля |
| `GET` | `/employees` | admin | Пагинированный список сотрудников |
| `POST` | `/employees` | admin | Приглашение сотрудника |
| `GET` | `/employees/{employee_id}` | admin | Карточка сотрудника |
| `PATCH` | `/employees/{employee_id}` | admin | Изменение профиля/status |
| `POST` | `/employees/imports` | admin | Загрузка CSV и создание job |
| `GET` | `/employees/imports/{job_id}` | admin | Статус и ошибки import job |

### 9.3. Lesson endpoints

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/lessons` | authenticated | Список доступных уроков по контексту |
| `POST` | `/lessons` | admin | Создание draft lesson |
| `GET` | `/lessons/{lesson_id}` | context | Метаданные и доступная версия |
| `PATCH` | `/lessons/{lesson_id}` | admin | Изменение draft metadata |
| `POST` | `/lessons/{lesson_id}/blocks` | admin | Добавление/обновление блока draft |
| `DELETE` | `/lessons/{lesson_id}/blocks/{block_id}` | admin | Удаление блока из draft |
| `POST` | `/lessons/{lesson_id}/publish` | admin | Валидация и публикация версии |
| `GET` | `/lessons/{lesson_id}/versions` | admin | История версий |
| `GET` | `/lessons/{lesson_id}/versions/{version}` | permitted | Получение конкретного snapshot |

### 9.4. Assignment и player endpoints

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/assignments` | authenticated | Свои назначения или admin filter |
| `POST` | `/assignments` | admin | Назначение урока сотрудникам |
| `GET` | `/assignments/{assignment_id}` | owner/admin | Статус и прогресс |
| `POST` | `/assignments/{assignment_id}/attempts` | employee/admin | Начать или продолжить attempt |
| `GET` | `/attempts/{attempt_id}/next-block` | owner/admin | Следующий доступный блок |
| `POST` | `/attempts/{attempt_id}/answers` | owner/admin | Отправить ответ |
| `POST` | `/attempts/{attempt_id}/complete` | owner/admin | Завершить attempt после валидации |

### 9.5. Dashboard, analytics и plans

| Method | Path | Permission | Назначение |
|---|---|---|---|
| `GET` | `/dashboard/employee` | employee | Назначения, progress, score |
| `GET` | `/dashboard/admin` | admin | Количество сотрудников, уроков, средний progress |
| `GET` | `/analytics/lessons/{lesson_id}` | admin | Assigned/completed/accuracy и детализация |
| `GET` | `/analytics/employees/export` | admin | CSV-отчёт или export job |
| `GET` | `/leaderboard` | authenticated | Рейтинг в доступном scope |
| `GET` | `/subscription` | admin | Текущий план и лимиты |
| `GET` | `/plans` | public/authenticated | Free, Starter, Team и ссылка на pricing |

Обычные read endpoints должны отвечать не более чем за 1 секунду в целевом профиле нагрузки. Импорт, экспорт, email и тяжёлая аналитика возвращают job id и выполняются асинхронно.

### 9.6. Формат ошибок

Единый формат:

```json
{
  "type": "https://api.example.com/errors/validation",
  "title": "Validation error",
  "status": 422,
  "code": "VALIDATION_ERROR",
  "detail": "Request contains invalid fields",
  "errors": [
    {"field": "email", "code": "INVALID_EMAIL"}
  ],
  "request_id": "uuid"
}
```

Не возвращать stack trace, SQL, секреты или различающиеся сообщения, по которым можно подтвердить существование чужого tenant-объекта.

## 10. Domain events и интеграции

### 10.1. Event envelope

Каждое событие содержит:

```json
{
  "event_id": "uuid",
  "event_type": "assignment.created",
  "event_version": 1,
  "occurred_at": "2026-09-12T12:00:00Z",
  "actor_id": "uuid",
  "organization_id": "uuid",
  "workspace_id": "uuid",
  "aggregate_type": "assignment",
  "aggregate_id": "uuid",
  "payload": {}
}
```

`payload` не должен содержать пароль, JWT, onboarding token или избыточные персональные данные.

### 10.2. Минимальные события

- `organization.created`
- `user.invited`
- `user.activated`
- `user.updated`
- `csv_import.started`
- `csv_import.completed`
- `lesson.created`
- `lesson.updated`
- `lesson.published`
- `assignment.created`
- `attempt.started`
- `attempt.answer_submitted`
- `attempt.completed`
- `notification.requested`
- `subscription.viewed`

Состояние и outbox event сохраняются в одной PostgreSQL-транзакции. Отдельный publisher доставляет outbox events в Kafka. Повторная доставка допустима; consumers должны дедуплицировать по `event_id`.

### 10.3. Consumers

MVP предусматривает следующие потребители:

- **Analytics consumer:** преобразует события и пишет batch в ClickHouse.
- **Notification consumer:** ставит и отправляет SMTP email с retry/backoff.
- **Optional audit/metrics consumer:** может логировать технические метрики без хранения лишних персональных данных.

Отказ ClickHouse или SMTP не должен откатывать пользовательскую транзакцию PostgreSQL. Ошибочные сообщения отправляются в retry/DLQ поток согласно инфраструктуре.

## 11. Analytics и расчёты

Источник истины для progress и score - PostgreSQL, источник аналитических read models - ClickHouse.

Минимальные метрики:

- количество активных сотрудников;
- количество уроков по статусам;
- количество назначений;
- количество завершённых назначений;
- средний progress;
- средний процент правильных ответов;
- детализация по employee для конкретного урока;
- рейтинг сотрудников по progress.

Правила:

- `progress_percent` = завершённые блоки / общее количество блоков * 100.
- `accuracy_percent` считается по проверяемым вопросным блокам; уроки без вопросов не дают искусственный accuracy.
- `completed` фиксируется только сервером после прохождения обязательных блоков.
- Для одинакового результата рейтинга используется стабильный tie-breaker, например `completed_at`, затем user id.
- Рейтинг ограничен tenant/workspace и не показывает email без необходимости.
- Analytics endpoints явно допускают eventual consistency для данных ClickHouse.

## 12. Безопасность и персональные данные

- Пароли хранятся только как password hash.
- JWT secret, SMTP credentials, database credentials и Kafka credentials передаются через environment/secret manager.
- JWT не содержит доверенный `organization_id`, позволяющий обойти membership checks.
- Onboarding token хранится в БД только в hashed form, имеет TTL и одноразовое использование.
- Логи не содержат пароли, токены, полные email lists, ответы сотрудников и содержимое урока без необходимости.
- Uploads проверяются по размеру, MIME, checksum и разрешённому storage policy.
- SQL выполняется только через parameterized queries/ORM bindings.
- Для всех внешних ссылок действует allowlist/валидация протокола и защита от небезопасных URL.
- CORS, rate limits для auth endpoints и security headers задаются конфигурацией окружения.
- Доступ к Cross-org workspace проверяется отдельно для чтения, редактирования, назначения и аналитики.

## 13. Нефункциональные требования

### 13.1. Производительность

- Целевой p95 для обычных CRUD/read endpoints: не более 1 секунды при согласованной MVP нагрузке.
- Долгие операции не выполняются в request thread: CSV, экспорт, SMTP, публикация крупных assets и аналитические пересчёты.
- Списки имеют лимит размера и пагинацию.
- Индексы покрывают tenant filters, foreign keys, assignment status/due date и event delivery.

### 13.2. Надёжность

- PostgreSQL transaction boundaries определены для каждого write use case.
- Outbox предотвращает потерю события между commit и публикацией Kafka.
- Consumers идемпотентны и имеют retry/backoff.
- API корректно обрабатывает повторные запросы и timeout клиента.
- Health checks разделяют liveness и readiness, если это поддерживает deployment.

### 13.3. Совместимость

- API должен быть пригоден для responsive web/PWA клиента на iOS и Android browsers.
- Контракты используют ISO 8601 UTC, UUID и UTF-8.
- MDX render pipeline должен быть одинаково интерпретируемым frontend и backend validator.

### 13.4. Наблюдаемость

Каждый request и background job имеют correlation/request id. Логи содержат operation name, duration, result, actor/tenant context в безопасном виде. Метрики минимум включают latency, error rate, database pool, Kafka lag, outbox backlog, import duration и email delivery failures.

## 14. Архитектура backend

Рекомендуемые границы модулей:

```text
app/
  api/                 # Litestar controllers, DTOs, exception mapping
  auth/                # JWT, password hashing, sessions, permissions
  organizations/       # organization/workspace/membership
  users/               # profiles, employees, invitations, CSV jobs
  lessons/             # lessons, versions, blocks, MDX validation
  assignments/         # assignment lifecycle and access rules
  attempts/            # player, answers, progress and scoring
  analytics/           # read models and report queries
  events/              # domain events, outbox, Kafka contracts
  notifications/       # email commands and SMTP adapter
  subscriptions/       # plans and subscription projection
  infrastructure/      # PostgreSQL, Kafka, ClickHouse, storage, config
```

Route handlers остаются тонкими. Domain/application services владеют правилами, repositories владеют запросами и tenant-scoped data access. DTO не смешиваются с persistence models.

## 15. Acceptance criteria

### AC-01. Организация и login

- Новая организация получает уникальный tenant, workspace, admin и Free subscription.
- Нельзя зарегистрировать дубликат tenant/admin по согласованному уникальному ключу.
- Login выдаёт JWT только активному пользователю при корректном пароле.
- Неактивный и заблокированный пользователь не получает доступ к защищённым endpoints.

### AC-02. Tenant isolation

- Пользователь организации A не может получить, изменить или удалить данные организации B.
- Подмена UUID в URL не меняет результат авторизации.
- Cross-org workspace предоставляет только явно разрешённые ресурсы.
- Аналитика и CSV export не пересекают tenant/workspace boundaries.

### AC-03. Employees и CSV

- Admin может создать employee вручную.
- Employee активирует аккаунт через одноразовую ссылку.
- CSV с валидными строками создаёт сотрудников асинхронно.
- Невалидные строки отображаются с номерами строк и безопасными кодами ошибок.
- Повторный импорт не создаёт дубликаты.

### AC-04. Lessons

- Admin может сохранить draft без публикации.
- Сервер отклоняет неизвестный block type, неправильный payload и некорректный вопрос.
- Нельзя назначить draft.
- Публикация создаёт immutable lesson version.
- Редактирование опубликованного урока не меняет уже опубликованную версию.

### AC-05. Assignments и player

- Admin назначает опубликованную версию конкретным сотрудникам.
- Due date и required flag сохраняются и отображаются.
- Employee видит только свои assignments.
- Attempt фиксирует lesson version.
- Progress, answer correctness, score и completion рассчитываются сервером.
- Повторная отправка запроса не создаёт двойной answer/result.

### AC-06. Analytics и events

- Write operation сохраняет состояние и outbox event атомарно.
- Kafka delivery может повториться без двойного analytical fact.
- ClickHouse получает события batch-запросами.
- Admin видит метрики урока и может получить ограниченный CSV report.
- Ошибка ClickHouse или SMTP не делает основной write request неуспешным после commit.

### AC-07. Security

- Secrets отсутствуют в исходном коде и логах.
- Auth endpoints защищены от очевидного brute force через rate limit/configurable policy.
- MDX и внешние ссылки проходят server-side validation.
- File upload ограничен по размеру и типу.

## 16. Тестовая стратегия

Минимальный набор:

- unit tests для progress, score, versioning, permissions и tenant context;
- integration tests для PostgreSQL transactions и repositories;
- API tests для регистрации, login, employee CRUD, CSV job, lessons, assignments и attempts;
- authorization matrix tests для admin/employee и organization A/B;
- outbox/consumer tests с повторной доставкой;
- contract tests для event envelope;
- tests для CSV malformed headers, duplicates и partial errors;
- security tests для MDX sanitization, upload limits и onboarding token reuse;
- smoke test `/health` и OpenAPI schema.

## 17. Definition of Done для MVP

Функция готова, если:

1. Реализован API-контракт и permission matrix.
2. Есть PostgreSQL schema/migrations, constraints и tenant indexes.
3. Write use case имеет транзакцию и outbox event, если он меняет доменное состояние.
4. Есть позитивный тест, validation test, forbidden/not-found test и repeat/idempotency test там, где применимо.
5. Ошибки не раскрывают секреты и cross-tenant existence.
6. Background work не блокирует HTTP request.
7. OpenAPI и README отражают фактический контракт.
8. Поведение опубликованных версий и прошлых attempts воспроизводимо.
9. MVP не расширен функциональностью второй или третьей очереди.
10. Проверены lint/type checks и тесты в чистом окружении проекта.

## 18. Открытые решения до начала полной реализации

Эти вопросы не должны молча решаться в коде:

1. Канонический способ входа: email + organization slug или corporate login + password.
2. Конкретный PostgreSQL access layer/ORM и миграционный инструмент.
3. Object storage для изображений, обложек, PDF, DOCX и video files.
4. Максимальные размеры upload/CSV и лимиты количества сотрудников по тарифам.
5. Конкретная формула автоматического расчёта duration.
6. Нужна ли одна active attempt на assignment или разрешены повторные попытки.
7. Политика изменения assignment при публикации новой lesson version.
8. Какой scope имеет leaderboard в cross-org workspace.
9. Требуется ли подтверждение email организации до первого login.
10. Kafka topics, partition key, retention и DLQ policy.
11. ClickHouse schema, batch interval и допустимая задержка аналитики.
12. Конкретный SMTP provider и шаблоны системных писем.
13. Численные SLA/RPS и размер тестовой нагрузки для требования p95 <= 1 секунды.

До принятия этих решений следует использовать configuration или отдельные adapters, а не зашивать инфраструктурные допущения в domain logic.
