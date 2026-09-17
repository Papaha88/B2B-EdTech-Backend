
# Модернизация: древовидные департаменты организаций

**Версия:** 1.0
**Статус:** спецификация на реализацию (дополнение к MVP-спецификации)
**Дата:** 2026-09-17
**Базовый документ:** `docs/mvp-technical-specification.md` (далее — MVP-ТЗ)
**Язык API:** English identifiers, human-readable content may be Russian

## 1. Назначение документа

MVP реализует организацию как единый плоский tenant: все сотрудники принадлежат организации напрямую, а `Department` — вспомогательная текстовая метка без API, иерархии и событий.
Данный документ задаёт требования модернизации: **организация → дерево департаментов → работники**, где департамент может содержать вложенные департаменты произвольной глубины. Модернизация обязана сохранить действующую архитектуру: Litestar REST, PostgreSQL как source of truth, transactional outbox + Kafka, ClickHouse read model, SMTP-уведомления через фоновых воркеров, tenant isolation и существующие контракты событий.

## 2. Цели и критерии успеха

Модернизация успешна, если администратор может:

1. Создать департамент с корневым или вложенным размещением (`parent_id`).
2. Построить дерево любой допустимой глубины и получить его одним запросом.
3. Переместить департамент вместе со всем поддеревом без потери сотрудников и истории.
4. Закрепить сотрудника за любым узлом дерева и сменить его отдел.
5. Импортировать сотрудников через CSV с указанием пути департамента (`HQ/Engineering/Backend`).
6. Видеть аналитику прогресса, свёрнутую до департамента и его поддерева.
7. Назначить урок целому департаменту (этап 2, см. раздел 12).
   Нефункциональные критерии:

- Каждая мутация дерева — транзакция PostgreSQL + outbox event (атомарно).
- Tenant isolation: дерево департамента никогда не пересекает границы организации.
- Обычные CRUD/read endpoints — p95 ≤ 1 с при MVP-нагрузке (как в MVP-ТЗ §13.1).
- Обратная совместимость: существующие события, CSV-заголовки и `users.department_id` не ломаются.

## 3. Текущее состояние (as-is)

| Аспект                          | Состояние в коде                                                                                                                        |
| ------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Модель                          | `app/users/models.py: Department` — `organization_id`, `name`; unique `(organization_id, name)`; без иерархии                     |
| Привязка сотрудника | `users.department_id` — nullable FK `ON DELETE SET NULL`                                                                                         |
| Создание                      | Неявное:`invite_employee` и CSV-воркер создают департамент по строке имени, если не найден |
| API                                   | Нет endpoints для департаментов;`UserResponse` не возвращает department                                              |
| События                        | Нет department-событий;`EVENT_TYPES` в `app/events/outbox.py` их не содержит                                               |
| Аналитика                    | Нет группировки по департаментам; CSV-отчёт не содержит отдел                                        |
| CSV                                   | Заголовок`email,first_name,last_name,position,department`; department — плоское имя                                             |

## 4. Границы

### 4.1. Входит

- Дерево департаментов: CRUD, перемещение поддерева, архивация, удаление пустого листа.
- Явная привязка сотрудника к узлу дерева, смена отдела.
- CSV-импорт с путём департамента и автосозданием ветки.
- Новые доменные события и расширение envelope.
- Аналитика и CSV-отчёт с группировкой по поддереву департамента.
- Миграция БД и данных (существующие департаменты становятся корнями).
- Назначение урока департаменту (этап 2, отдельным изменением).

### 4.2. Не входит

- Роль «руководитель департамента» и департаментные права (в MVP только `admin`/`employee`).
- Динамическая перепривязка назначений при перемещении сотрудников между отделами.
- Матрица полномочий по узлам дерева, наследование прав вниз по дереву.
- Drag-and-drop UI, ручная сортировка узлов (стабильный порядок — по имени, затем `id`).
- Несколько департаментов у одного сотрудника.
- Департаменты в cross-organization workspace (дерево строго внутри tenant).
- Автоматические правила назначения по отделам.

## 5. Целевая модель данных

### 5.1. Схема `departments` (to-be)

| Поле                                  | Тип / ограничение                                | Назначение                                                                                    |
| ----------------------------------------- | -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `id`                                    | UUID PK                                                        | неизменяемый идентификатор                                                     |
| `organization_id`                       | UUID FK →`organizations.id` `ON DELETE CASCADE`, not null | tenant-принадлежность                                                                     |
| `parent_id`                             | UUID FK →`departments.id` `ON DELETE RESTRICT`, nullable  | `NULL` = корень; родитель обязан быть из той же организации |
| `name`                                  | String(255), not null                                          | имя узла; уникально среди siblings                                                 |
| `path`                                  | Text, not null                                                 | materialized path из ID:`/{root_id}/.../{self_id}/`                                                 |
| `depth`                                 | Smallint, not null                                             | 1 = корень;`depth = len(path.split('/')) - 1`                                                   |
| `status`                                | Enum`active`/`archived`, default `active`                | soft-deactivate ветки                                                                              |
| `created_at`, `updated_at`            | timestamps                                                     | как в MVP                                                                                           |
| Ограничения и индексы: |                                                                |                                                                                                         |

```sql
-- уникальность имени среди siblings (NULL parent сворачивается в sentinel)
CREATE UNIQUE INDEX uq_department_sibling_name
  ON departments (organization_id, (COALESCE(parent_id, '00000000-0000-0000-0000-000000000000'::uuid)), name);
-- быстрая выборка детей и поддерева
CREATE INDEX ix_departments_org_parent ON departments (organization_id, parent_id);
CREATE INDEX ix_departments_path ON departments (path text_pattern_ops);
-- обратная связь сотрудников
CREATE INDEX ix_users_department_id ON users (department_id);
```

Старый `uq_department_org_name` удаляется: одноимённые узлы в разных ветках допустимы. Для PostgreSQL ≥ 15 допустимо `UNIQUE NULLS NOT DISTINCT (organization_id, parent_id, name)` вместо sentinel-индекса.

### 5.2. Почему adjacency + materialized path

- `parent_id` — source of truth структуры; `path` — производный кэш для O(index) запросов поддерева (`path LIKE :prefix || '%'`).
- `path` хранит **ID, а не имена**: переименование узла не требует каскадных обновлений.
- Recursive CTE рассматривался и отклонён как основной механизм: поддерево и проверка циклов через `path`-префикс дешевле и проще индексируются.
- `ltree` отклонён: требует расширения PostgreSQL и усложняет миграции; масштаб MVP (сотни узлов на tenant) не оправдывает.
- Closure table отклонён: избыточна для глубины ≤ 10 и объёма ≤ 500 узлов.

### 5.3. Инварианты дерева

1. `parent_id is NULL` **или** родитель существует, активен и имеет тот же `organization_id`.
2. `path` узла = `parent.path || id || '/'`; `depth` = `parent.depth + 1`; корень: `path = '/' || id || '/'`, `depth = 1`.
3. Циклы невозможны: при перемещении новый родитель не может быть потомком или самим перемещаемым узлом (`new_parent.path LIKE moved.path || '%'` → отказ).
4. `depth ≤ departments_max_depth` (config, default 10) с учётом высоты переносимого поддерева.
5. Количество департаментов организации ≤ `departments_max_per_org` (config, default 500).
6. Имя уникально среди siblings той же организации (включая неявное создание из CSV/invite).
7. Все запросы к дереву фильтруются по `organization_id` до бизнес-операции — как в MVP-ТЗ §5.2.
8. `users.department_id` ссылается только на департамент своей организации; нарушение = 404 без раскрытия чужого объекта.

### 5.4. Влияние на `users`

- `users.department_id` остаётся одиночным nullable FK; `ON DELETE SET NULL` сохраняется (жёсткое удаление разрешено только пустому листу, поэтому случай практически недостижим).
- `UserResponse` расширяется полями `department_id` и `department_path` (строка человекочитаемых имён, вычисляемая на лету; не хранится).

## 6. REST API

Все endpoints — префикс `/api/v1`, permission `admin` (кроме явно отмеченных), формат ошибок — единый из MVP-ТЗ §9.6. Идентификаторы из URL не являются доказательством права доступа: каждый handler проверяет tenant-контекст.

### 6.1. Департаменты

| Method          | Path                                       | Назначение                                                                                                                |
| --------------- | ------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| `GET`         | `/departments`                           | Плоский список с пагинацией; фильтры:`parent_id`, `include_archived`, `search` по имени |
| `GET`         | `/departments/tree`                      | Всё дерево организации одним ответом (см. лимит ниже)                                    |
| `POST`        | `/departments`                           | Создать узел:`name`, `parent_id` (optional)                                                                          |
| `GET`         | `/departments/{department_id}`           | Узел + счётчики:`direct_employees`, `subtree_employees`, `children_count`                                         |
| `PATCH`       | `/departments/{department_id}`           | Переименовать / изменить метаданные                                                                  |
| `POST`        | `/departments/{department_id}/move`      | Переместить поддерево:`new_parent_id` (nullable = в корень)                                            |
| `POST`        | `/departments/{department_id}/archive`   | Архивировать узел (поддерево остаётся активным)                                            |
| `POST`        | `/departments/{department_id}/restore`   | Снять архивацию (если родитель активен)                                                            |
| `DELETE`      | `/departments/{department_id}`           | Жёсткое удаление: только лист без сотрудников и детей                                  |
| `GET`         | `/departments/{department_id}/employees` | Пагинированный список сотрудников поддерева                                                 |
| `GET`         | `/departments/{department_id}/subtree`   | Поддерево узла с пагинацией по`limit`/`offset`                                                        |
| Правила: |                                            |                                                                                                                                     |

- `GET /departments/tree` возвращает дерево целиком без пагинации, но с общим лимитом `departments_max_per_org`; при превышении — `413`/`422` с кодом `TREE_TOO_LARGE` и указанием использовать `/subtree`. Для MVP-лимитов (≤ 500 узлов) ответ укладывается в p95 ≤ 1 с.
- `POST /departments` при исчерпании лимита организации → `409 DEPARTMENT_LIMIT_REACHED`.
- `move` при цикле → `409 DEPARTMENT_CYCLE`, при превышении глубины → `422 DEPARTMENT_DEPTH_EXCEEDED`, при чужом `new_parent_id` → `404`.
- `DELETE` для непустого узла → `409 DEPARTMENT_NOT_EMPTY`; для архивированного родителя при `restore` → `409 PARENT_ARCHIVED`.
- Сортировка детей — по `name`, затем `id` (стабильная).

### 6.2. Сотрудники

| Изменение                 | Контракт                                                                                                                                                                                                                                                                                                                                        |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /employees`                | Добавляется`department_id: UUID \| null` (канонический способ). Поле `department: str` сохраняется для обратной совместимости и трактуется как **путь** (`"HQ/Engineering"`); при наличии обоих приоритет у `department_id` |
| `PATCH /employees/{employee_id}` | Добавляется`department_id`: присутствие с `null` отвязывает отдел; отсутствие поля не меняет его                                                                                                                                                                                     |
| `GET /employees`                 | Добавляется фильтр`department_id` — сотрудники всего поддерева                                                                                                                                                                                                                                              |
| `GET /me`                        | `UserResponse` включает `department_id`, `department_path`                                                                                                                                                                                                                                                                                |

### 6.3. DTO (новые)

```text
DepartmentResponse:      id, organization_id, parent_id, name, path, depth, status,
                         direct_employees, subtree_employees, children_count,
                         created_at, updated_at
DepartmentTreeNode:      department: DepartmentResponse, children: list[DepartmentTreeNode]
CreateDepartmentRequest: name (1..255), parent_id: UUID | null
UpdateDepartmentRequest: name (1..255) | null
MoveDepartmentRequest:   new_parent_id: UUID | null
```

## 7. Пользовательские сценарии

### 7.1. Создание ветки

1. Admin отправляет `name` и опциональный `parent_id`.
2. Сервис проверяет: лимит организации, глубину, уникальность имени среди siblings, tenant родителя.
3. В одной транзакции создаётся узел (`path`/`depth` вычисляются от родителя) и outbox event `department.created`.
4. Ответ — `DepartmentResponse` со счётчиками (нули).

### 7.2. Перемещение поддерева

1. Admin отправляет `new_parent_id` (или `null` для корня).
2. Сервис берёт advisory-транзакционный лок на организацию (см. §10), блокирует перемещаемый узел и нового родителя (`SELECT ... FOR UPDATE`).
3. Проверки: не цикл, не сам в себя, tenant, глубина с учётом высоты поддерева, sibling-уникальность имени в новом родителе.
4. Один `UPDATE ... SET path = :new_prefix || substring(path from length(:old_prefix) + 1) WHERE path LIKE :old_prefix || '%'` пересобирает пути поддерева; `parent_id` и `depth` узла обновляются, `depth` потомков пересчитывается тем же выражением.
5. Фиксируется `department.moved` с числом затронутых узлов.
6. `users.department_id` не меняется: сотрудники «переезжают» вместе с узлами автоматически, т.к. ссылаются на ID.

### 7.3. Смена отдела сотрудника

1. Admin отправляет `PATCH /employees/{id}` с `department_id`.
2. Проверяется tenant и активность целевого департамента.
3. Обновление + outbox event `user.department_changed` (payload: старый и новый `department_id`, без имён).
4. Назначения, попытки и история сотрудника не пересчитываются — смена отдела не меняет прошлые факты.

### 7.4. CSV-импорт с путями

Заголовок не меняется: `email,first_name,last_name,position,department`. Семантика столбца `department` расширяется:

- `"HQ/Engineering/Backend"` — путь от корня; сегменты разделяются `/`.
- `"Engineering"` без `/` — корневой департамент (полная обратная совместимость с текущим поведением).
- Пустое значение — сотрудник без отдела.
  Правила:
- Сегменты: 1–255 символов, без ведущих/хвостовых пробелов; пустые сегменты (`"A//B"`) → ошибка строки `DEPARTMENT_PATH_INVALID`.
- Глубина пути ≤ `departments_max_depth`, иначе `DEPARTMENT_DEPTH_EXCEEDED`.
- `csv_auto_create_departments` (config, default `true`): отсутствующие сегменты создаются каскадно в транзакции импорта; при `false` — ошибка строки `DEPARTMENT_NOT_FOUND`.
- Автосоздание уважает лимиты организации; их исчерпание → ошибка строки `DEPARTMENT_LIMIT_REACHED`, а не падение job.
- Разрешение пути идемпотентно: повторный импорт не создаёт дубликатов ветки.

### 7.5. Архивация и удаление

- `archive` помечает узел `archived`: он исчезает из дефолтовых списков, дерева и целей назначения; сотрудники остаются привязанными (в ответах помечается `status`); поддерево не архивируется каскадно.
- `restore` требует активного родителя.
- `DELETE` — только лист без сотрудников и детей; иначе `409`. История аналитики не должна зависеть от физического удаления: свёртки по поддереву считаются на момент запроса, а факты в ClickHouse ссылаются на `department_id` события, не на строку.

## 8. Доменные события

Архитектура не меняется: состояние + outbox event в одной транзакции (`app/events/outbox.py`), publisher → Kafka, consumers идемпотентны по `event_id`.

### 8.1. Новые типы (добавляются в `EVENT_TYPES`)

| Тип                                                                                                                     | aggregate      | payload                                                  |
| -------------------------------------------------------------------------------------------------------------------------- | -------------- | -------------------------------------------------------- |
| `department.created`                                                                                                     | `department` | `parent_id`, `name`, `path`, `depth`             |
| `department.updated`                                                                                                     | `department` | `fields: [...]` (как `user.updated`)              |
| `department.moved`                                                                                                       | `department` | `old_parent_id`, `new_parent_id`, `affected_nodes` |
| `department.archived`                                                                                                    | `department` | `{}`                                                   |
| `department.deleted`                                                                                                     | `department` | `name`                                                 |
| `user.department_changed`                                                                                                | `user`       | `old_department_id`, `new_department_id`             |
| Payload не содержит персональных данных сверх необходимого (MVP-ТЗ §10.1). |                |                                                          |

### 8.2. Расширение envelope

В envelope добавляется **опциональное** поле `department_id: UUID | null` — контекст затронутого департамента. Изменение обратно совместимо: consumers обязаны терпеть отсутствие поля (существующий `_parse_event_row` уже читает только известные ключи). Для `user.department_changed` поле = новый отдел; для department-событий = сам узел.

### 8.3. Consumers

- **Analytics consumer** (`app/infrastructure/workers/runner.py`): `_parse_event_row` и `insert_events_batch` расширяются колонкой `department_id`; таблица ClickHouse получает `department_id Nullable(UUID)` через `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` (колонка не входит в `ORDER BY`, миграция безопасна). Старые события дают `NULL`; backfill не требуется.
- **Notification consumer**: без изменений — SMTP-письма по department-событиям не предусмотрены.
- Отказ ClickHouse/SMTP не откатывает пользовательскую транзакцию (MVP-ТЗ §10.3 сохраняется).

## 9. Аналитика

Source of truth для прогресса и счётчиков — PostgreSQL (как сейчас); ClickHouse хранит сырые события с `department_id` для последующих ad-hoc разрезов.
Новые endpoints (permission `admin`, tenant-scoped):

| Method          | Path                                       | Назначение                                                                                                                                                                                                              |
| --------------- | ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET`         | `/analytics/departments`                 | Свёртка по каждому корневому департаменту: активные сотрудники поддерева, назначений, завершено, средний progress, средний score |
| `GET`         | `/analytics/departments/{department_id}` | То же для одного поддерева + разбивка по прямым детям                                                                                                                                  |
| Правила: |                                            |                                                                                                                                                                                                                                   |

- Принадлежность сотрудника к поддереву: `users.department_id → departments.path LIKE :node_path || '%'` (один join, индекс по `path`).
- Сотрудники без отдела попадают в отдельную строку `unassigned` агрегата `/analytics/departments`.
- Endpoints явно допускают eventual consistency ClickHouse-данных (MVP-ТЗ §11).
- CSV-отчёт `/analytics/employees/export` получает колонку `department_path` (человекочитаемый путь на момент выгрузки).
- `GET /dashboard/admin` дополняется счётчиком `departments` (активные узлы).

## 10. Конкурентность и транзакции

- Структурные мутации дерева (create/move/delete/restore) сериализуются per-tenant advisory-локом: `pg_advisory_xact_lock(hashtextextended(organization_id::text, 0))` внутри транзакции. При MVP-масштабе это устраняет гонки путей и циклов без изоляции SERIALIZABLE.
- Переименование и смена отдела сотрудника лок не требуют: корректность обеспечивают unique-констрейнты (409 при конфликте) и FK.
- Перемещение поддерева — одна транзакция: лок → проверки → bulk-`UPDATE` путей → outbox event → commit. Частичные обновления путей невозможны.
- Повторный запрос (retry клиента, redelivery) не создаёт дублей: create отклоняется sibling-уникальностью, move/delete идемпотентны по итоговому состоянию, CSV-разрешение путей идемпотентно.

## 11. Миграция данных

Alembic-миграция (одна ревизия, additive, без даунтайма):

1. `ALTER TABLE departments ADD COLUMN parent_id UUID REFERENCES departments(id) ON DELETE RESTRICT` (nullable), `path TEXT`, `depth SMALLINT`, `status` (enum `department_status`: `active`/`archived`, default `active`).
2. Backfill: `path = '/' || id || '/'`, `depth = 1`, `status = 'active'` для всех существующих строк (они становятся корнями).
3. `SET NOT NULL` для `path`, `depth`, `status`.
4. `DROP CONSTRAINT uq_department_org_name`; создать `uq_department_sibling_name` и индексы из §5.1 (включая `ix_users_department_id`).
5. `users.department_id` не меняется.
   Конфликтов не возникает: старая уникальность строже новой. Развертывание: миграция до релиза кода (additive-колонки безопасны для старого кода).
   Новые настройки (`app/infrastructure/config.py`): `departments_max_depth=10`, `departments_max_per_org=500`, `csv_auto_create_departments=true`.

## 12. Назначение урока департаменту (этап 2)

Отдельное изменение поверх дерева; семантика — **снимок**, не динамическое правило:

1. `POST /assignments` принимает `employee_ids` **или** `department_ids` (взаимоисключающие; минимум одно).
2. Департамент разворачивается в активных сотрудников поддерева **на момент создания**; дальнейшие перемещения людей между отделами назначения не меняют (автоматические правила назначения — вне MVP, MVP-ТЗ §3.2).
3. Развёрнутый список проходит существующие проверки (`EMPLOYEE_NOT_ACTIVE`, дедуп по business key) и лимит `max 500` сотрудников на операцию; при превышении — `422 TOO_MANY_EMPLOYEES` с подсказкой дробить по детям.
4. Событие `assignment.created` (тип не меняется) получает в payload `source_department_id`; email-воркер работает как сейчас.
5. Архивированные департаменты не принимаются как цель (`409 DEPARTMENT_ARCHIVED`).

## 13. Структура кода

```text
app/
  departments/          # НОВЫЙ модуль
    models.py           # Department (переносится из app/users/models.py)
    service.py          # tree ops: create/rename/move/archive/delete, path utils,
                        # subtree queries, CSV path resolution
    __init__.py
  api/
    departments_controller.py   # НОВЫЙ
    dtos.py                     # + Department DTOs, UserResponse расширяется
  users/
    service.py         # invite/update/list: department_id + path-строка
  events/
    outbox.py          # EVENT_TYPES += department.*, user.department_changed
  analytics/
    service.py         # department rollups, CSV + department_path
  infrastructure/
    workers/runner.py  # _parse_event_row + department_id
    config.py          # новые настройки
```

Route handlers тонкие; правила дерева — в `departments/service.py`; tenant-фильтр — во всех запросах. `app/infrastructure/db/models.py` обновляется на новый импорт `Department`.

## 14. Тестовая стратегия

- **Unit:** построение `path`/`depth`; детекция цикла; лимит глубины с высотой поддерева; парсинг CSV-пути (пустые сегменты, глубина, пробелы); sibling-уникальность.
- **Integration (PostgreSQL):** миграция и backfill; bulk-переписывание путей при move (включая 3+ уровня вложенности); advisory-лок при конкурентных move (два параллельных перемещения); FK-поведение при delete листа/непустого.
- **API:** CRUD-матрица department endpoints; 404 для чужого tenant; 409 cycle/limit/not-empty; tree endpoint при превышении лимита; `PATCH /employees` с `department_id` (в т.ч. `null` = отвязать).
- **Authorization matrix:** admin A не видит/не двигает дерево организации B; employee получает 403 на все department endpoints.
- **Events:** каждый write use case эмитит событие в той же транзакции; contract-тест envelope с `department_id`; повторная доставка не дублирует ClickHouse-факт.
- **CSV:** путь с автосозданием ветки; `csv_auto_create_departments=false` → `DEPARTMENT_NOT_FOUND`; повторный импорт не дублирует ветку; лимит департаментов — ошибка строки, не падение job.
- **Аналитика:** свёртка поддерева совпадает с ручным суммированием детей; `unassigned` строка; CSV содержит `department_path`.

## 15. Acceptance criteria

**AC-D01. Дерево и tenant isolation**

- Admin создаёт вложенные департаменты до разрешённой глубины; превышение → 422.
- Пользователь организации A не получает, не создаёт, не перемещает и не удаляет узлы организации B (404/409 без раскрытия существования).
- Подмена `parent_id`/`department_id` чужого tenant в body не проходит валидацию.
  **AC-D02. Перемещение**
- Move поддерева обновляет `path`/`depth` всех потомков одной транзакцией; сотрудники остаются привязанными.
- Перемещение узла в собственного потомка или в себя → 409 `DEPARTMENT_CYCLE`.
- Конкурентные move одной организации сериализуются advisory-локом; ни один узел не получает неконсистентный `path`.
  **AC-D03. Сотрудники**
- Invite с `department_id` и с path-строкой создаёт сотрудника в правильном узле.
- `PATCH /employees` переносит и отвязывает отдел; событие `user.department_changed` фиксирует старый/новый ID.
- `GET /employees?department_id=...` возвращает сотрудников всего поддерева с пагинацией.
  **AC-D04. CSV**
- Импорт с `"HQ/Engineering/Backend"` создаёт ветку и сотрудников; повторный импорт тех же строк — без дублей ветки и людей.
- Невалидный путь — построчная ошибка с номером строки и кодом; job завершается `completed_with_errors`.
  **AC-D05. События и аналитика**
- Каждая мутация дерева атомарна с outbox event; Kafka-доставка может повторяться без двойного факта в ClickHouse.
- ClickHouse-строки новых событий содержат `department_id`; старые — `NULL`.
- `/analytics/departments/{id}` корректно сворачивает поддерево; CSV-отчёт содержит `department_path`.
  **AC-D06. Жизненный цикл**
- Архивированный узел скрыт из дефолтовых списков и недоступен как цель назначения; restore работает при активном родителе.
- `DELETE` пустого листа удаляет узел; непустого — 409.
- Существующие до миграции департаменты доступны как корни дерева; их сотрудники не потеряли привязку.

## 16. Открытые решения до начала реализации

1. Уникальность имён: только среди siblings (рекомендуется) или глобально в организации (как сейчас).
2. Значения по умолчанию лимитов: `departments_max_depth=10`, `departments_max_per_org=500` — согласовать с тарифами.
3. Оставлять ли поле `department` (path-строка) в `POST /employees` на постоянной основе или задепрекатировать после перехода клиентов на `department_id`.
4. Этап 2 (назначение по департаменту): подтверждение семантики снимка и лимита развёртывания (500).
5. Нужен ли `GET /departments/tree` с ленивой подгрузкой детей (children URL) вместо полного дерева — при текущих лимитах не требуется.
6. Включать ли `department_path` в leaderboard и employee dashboard (в MVP-ТЗ leaderboard не раскрывает лишние данные).
   До принятия решений использовать configuration и отдельные adapters, не зашивая допущения в domain logic (MVP-ТЗ §18).

## 17. План реализации

| Этап                                                                                                                                                                | Состав                                                                                      | Зависимости |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- | ---------------------- |
| 1                                                                                                                                                                       | Миграция БД, backfill, конфиг, перенос модели в`app/departments/` | —                     |
| 2                                                                                                                                                                       | Сервис дерева + department endpoints + DTO + события                           | 1                      |
| 3                                                                                                                                                                       | Интеграция с users: invite/update/фильтры, CSV-пути                         | 2                      |
| 4                                                                                                                                                                       | Аналитика: rollups, CSV-колонка, ClickHouse`department_id`, consumer            | 2                      |
| 5                                                                                                                                                                       | Этап 2: назначение по департаменту                                    | 3                      |
| Каждый этап завершается по Definition of Done из MVP-ТЗ §17 (тесты, OpenAPI, tenant-проверки, идемпотентность). |                                                                                                   |                        |
