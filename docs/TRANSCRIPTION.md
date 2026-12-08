# Транскрибация записей встреч

В карточке внутренней встречи организатор загружает готовую запись из Meet
или другого сервиса. Закрытие карточки и смена страницы не прерывают обработку.
У приглашённых участников и организатора результат открывается в карточке
встречи и скачивается как TXT с временными метками. Организатор также может
удалить результат, отменить задание или повторить загрузку после ошибки.

Поддерживаются MP3, WAV, FLAC, OGG, M4A, MP4, WebM и MKV с аудиодорожкой.
Распознавание выполняется на сервере. Аудио хранится в очереди до завершения
обработки, затем удаляется. Текст хранится в PostgreSQL вместе с привязкой
к встрече. Доступ проверяется при каждом запросе.

## AI-конспект в базе знаний проекта

После распознавания организатору доступна кнопка «Конспект в базу знаний» справа
от «Скачать TXT». В диалоге перечислены доступные проекты, в базу знаний которых
разрешено добавлять документы. AI предлагает наиболее подходящий проект по
названию, описанию и полному транскрипту: рекомендация помечена и показана первой.
При недостатке данных проект не рекомендуется; ручной выбор доступен и при ошибке AI.

После выбора AI создаёт структурированный конспект с решениями, задачами и открытыми
вопросами и сохраняет страницу в корне базы знаний выбранного проекта. Документ
наследует права проекта, а не список участников встречи; это явно указано в диалоге.
Исходный транскрипт остаётся в карточке. Повторный запрос для той же записи и проекта
возвращает прежний документ, не создавая копию. Подбор и конспект используют провайдер,
квоты и журнал запросов существующего AI-помощника. Ошибки не создают пустых страниц.

API относительно `/api/v1/calendar/events/{event_id}/transcript`:
- `GET /projects` — проекты с правом записи;
- `POST /recommend-project` — AI-рекомендация (организатор);
- `POST /notes` с `project_id` — создать конспект (организатор), вернуть `document_id`.

## Движок и модель

Docker Compose по умолчанию собирает облегчённый образ. Многоязычная
`base` (74 млн параметров) работает на CPU в INT8 через
[Faster-Whisper и CTranslate2](https://github.com/SYSTRAN/faster-whisper).
Быстрый режим даёт временные метки сегментов. ML-процесс переиспользует
загруженную модель, а первый запуск скачивает веса из Hugging Face.
[Размеры моделей Whisper](https://github.com/openai/whisper#available-models-and-languages)

```bash
docker compose up -d --build api workers
```

Можно выбрать `TRANSCRIPTION_MODEL=small`, если нужна более точная модель.
Для выравнивания слов и разделения спикеров используйте WhisperX.
Для загрузки Community-1 потребуется принять условия доступа к
[модели Pyannote](https://huggingface.co/pyannote/speaker-diarization-community-1)
и передать токен чтения через `HF_TOKEN`.

```bash
TRANSCRIPTION_IMAGE_TARGET=transcription-api TRANSCRIPTION_ENGINE=whisperx \
  docker compose up -d --build api workers
```

Для Linux x86-64 с NVIDIA GPU или WSL2 с доступом Docker к GPU используйте
`docker-compose.gpu.yml`. В этом образе есть CUDA-зависимости, а по умолчанию
выбирается `large-v3-turbo`.

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build api workers
```

При прямом запуске из checkout установите ML-зависимости в отдельное окружение.

```bash
uv sync --locked
uv sync --project transcription-ml --locked --python 3.13.12 --only-group fast
TRANSCRIPTION_MEETING_SPOOL_DIR=.cache/transcription/meeting-recordings \
  uv run --locked uvicorn app.main:app --port 8000
```

Для WhisperX замените `--only-group fast` на `--extra cpu`. Для CUDA используйте
`--extra cuda` и настройте пути к библиотекам cuBLAS и cuDNN, как в Compose override.

## Конфигурация

| Переменная | Значение по умолчанию |
| --- | --- |
| `TRANSCRIPTION_ENGINE` | `faster-whisper`. Режим со спикерами — `whisperx` |
| `TRANSCRIPTION_DEVICE` | `cpu`, в GPU override — `cuda` |
| `TRANSCRIPTION_MODEL` | `base` на CPU, `small` в режиме WhisperX на CPU, `large-v3-turbo` на CUDA |
| `TRANSCRIPTION_COMPUTE_TYPE` | `int8` на CPU, `float16` на CUDA |
| `TRANSCRIPTION_CPU_THREADS` | 4 на ML-процесс |
| `TRANSCRIPTION_BATCH_SIZE` | Для WhisperX: 2 на CPU, 8 на CUDA |
| `TRANSCRIPTION_LANGUAGE` | `ru` |
| `TRANSCRIPTION_MAX_FILE_SIZE_MB` | 200 МиБ |
| `TRANSCRIPTION_MAX_DURATION_MINUTES` | 180 минут |
| `TRANSCRIPTION_MAX_CONCURRENT_JOBS` | 1 на процесс API |
| `TRANSCRIPTION_TIMEOUT_SECONDS` | 7200 секунд на обработку, включая загрузку моделей |
| `TRANSCRIPTION_MODEL_CACHE_DIR` | `.cache/transcription` в checkout, `/data/transcription-models` в Docker |
| `TRANSCRIPTION_MEETING_SPOOL_DIR` | В Compose — `/data/transcription-models/meeting-recordings`. При другом способе запуска задайте путь, чтобы включить загрузку в карточке встречи |
| `TRANSCRIPTION_OFFLINE` | `false`. Установите `true`, чтобы использовать уже скачанные модели |
| `TRANSCRIPTION_PYTHON` | `transcription-ml/.venv/bin/python` в checkout, `/opt/transcription-venv/bin/python` в Docker |

В Compose модели и очередь встреч находятся в постоянном Docker volume.
При развёртывании с несколькими экземплярами API задайте общий постоянный
каталог очереди. У прокси должен быть лимит тела не меньше
`TRANSCRIPTION_MAX_FILE_SIZE_MB` плюс 1 МиБ на multipart-заголовки.

## API

С действующим JWT:

- `GET /api/v1/calendar/events/{event_id}/transcript` возвращает статус встречи
  (`none`, `queued`, `processing`, `ready`, `failed`) и готовый текст.
- `POST /api/v1/calendar/events/{event_id}/transcript` принимает один файл в
  multipart-поле `file` и возвращает 202. Ошибку распознавания можно увидеть
  в статусе, а исходную запись загрузить повторно.
- `DELETE /api/v1/calendar/events/{event_id}/transcript` удаляет транскрипт
  или отменяет ожидающее задание.

Самостоятельная транскрибация без встречи, как и раньше, через
`POST /api/v1/transcription` с multipart-полем `file` и ответом UTF-8 TXT.

```bash
curl --fail-with-body http://localhost:8000/api/v1/transcription \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -F "file=@meeting.mp3" \
  --output transcription.txt
```

## Режим с Kafka

Опциональный override переносит распознавание в существующий сервис
`workers`. API управляет очередью встреч и передаёт распознавание через
Kafka. Запись обрабатывается на общем томе `transcription_queue`, в Kafka
передаётся только ID задания.

```bash
docker compose -f docker-compose.yml -f docker-compose.transcription-kafka.yml \
  up -d --build api workers
```

## Проверки

```bash
docker compose -f docker-compose.test.yml run --rm --build tests \
  pytest -q tests/test_transcription.py tests/test_meeting_transcripts.py
```

Тесты покрывают обработку в фоне, права доступа, повтор после ошибки,
удаление, формирование TXT и жизненный цикл ML-процесса. Реальные записи
проверяйте отдельно. Время этапов и модель видны в логах ML.
