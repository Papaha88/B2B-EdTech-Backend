# Транскрибация MP3 с разделением спикеров

`POST /api/v1/transcription` принимает один MP3 в поле `file` формы
`multipart/form-data`. Нужен действующий access token пользователя организации,
как для остальных приватных маршрутов LMS. Ответ 200 содержит UTF‑8 TXT с
временными метками и нумерацией спикеров по первому появлению.

```bash
curl --fail-with-body http://localhost:8000/api/v1/transcription \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -F "file=@meeting.mp3;type=audio/mpeg" \
  --output transcription.txt
```

Пример строки результата

```text
[00:00:01 – 00:00:07] Спикер 1:
Коллеги, предлагаю перенести встречу на пятницу.
```

## Запуск проекта

1. Примите условия доступа на странице [Pyannote Community-1](https://huggingface.co/pyannote/speaker-diarization-community-1).
   Создайте [токен Hugging Face](https://huggingface.co/settings/tokens) с правом
   чтения модели и передайте его как `HF_TOKEN` через окружение или локальный
   `.env`. Храните токен вне Git и вне образов.
2. Запустите весь проект стандартной командой. Существующий Compose-сервис
   `collab` использует соседний checkout `../B2B-EdTech-Frontend`.
3. Отправьте первый MP3. Он инициирует загрузку моделей и поэтому может
   обрабатываться дольше последующих запросов. Для первоначальной загрузки
   нужен исходящий доступ к Hugging Face и репозиторию данных NLTK.

Локальный и серверный запуск на CPU (Linux x86-64, Docker на Apple Silicon,
WSL2)

```bash
docker compose up -d --build
```

Если в соседнем checkout отсутствует `Dockerfile.collab`, запустите
backend и его инфраструктуру явным списком сервисов. Совместное
редактирование базы знаний требует отдельного сервиса `collab`.

```bash
docker compose up -d --build api workers mailpit
```

Сервер на Linux x86-64 с NVIDIA GPU или WSL2 с доступом Docker к NVIDIA GPU

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
```

Для GPU нужен драйвер с поддержкой CUDA 12.8 и настроенный NVIDIA Container
Toolkit на Linux либо поддержка GPU в Docker Desktop для WSL2. CUDA 12.8
и cuDNN 9 поставляются с CUDA-пакетами PyTorch в образе. У CPU-образа свой
набор колёс PyTorch без NVIDIA-библиотек. Для моделей, PyTorch и временных
файлов понадобится несколько гигабайт диска. Потребление RAM и VRAM зависит
от модели, длительности аудио и размера батча.

На macOS Apple Silicon для прямого запуска CPU-окружения нужны macOS 14
или новее и доступные колёса зависимостей для ARM64.

При запуске backend напрямую из checkout ML-окружение устанавливается
отдельной командой uv. У ML-компонента по-прежнему нет отдельной команды запуска.

```bash
uv sync --locked
uv python install 3.13.12
uv sync --project transcription-ml --locked --python 3.13.12 --extra cpu
uv run --locked uvicorn app.main:app --port 8000
```

Для прямого запуска нужны доступная настроенная инфраструктура LMS и
FFmpeg с разделяемыми библиотеками для TorchCodec. Для CUDA используйте
`--extra cuda` на Linux x86-64 и сделайте каталоги cuBLAS и cuDNN из
ML-окружения доступными динамическому загрузчику, как в Compose override.

## Конфигурация

| Переменная | Значение по умолчанию |
| --- | --- |
| `TRANSCRIPTION_DEVICE` | `cpu` в основном Compose-файле, `cuda` в GPU override. `auto` выбирает CUDA, когда она доступна PyTorch и CTranslate2 |
| `TRANSCRIPTION_MODEL` | `small` на CPU, `large-v3-turbo` на CUDA |
| `TRANSCRIPTION_COMPUTE_TYPE` | `int8` на CPU, `float16` на CUDA |
| `TRANSCRIPTION_CPU_THREADS` | 4 вычислительных потока на ML-процесс |
| `TRANSCRIPTION_BATCH_SIZE` | 2 на CPU, 8 на CUDA |
| `TRANSCRIPTION_LANGUAGE` | `ru` |
| `TRANSCRIPTION_DIARIZATION_MODEL` | `pyannote/speaker-diarization-community-1` |
| `TRANSCRIPTION_MAX_FILE_SIZE_MB` | 200 МиБ |
| `TRANSCRIPTION_MAX_DURATION_MINUTES` | 180 минут |
| `TRANSCRIPTION_MAX_CONCURRENT_JOBS` | 1 на процесс API |
| `TRANSCRIPTION_TIMEOUT_SECONDS` | 7200 секунд на обработку, включая первую загрузку моделей |
| `TRANSCRIPTION_MODEL_CACHE_DIR` | `.cache/transcription` в checkout, Docker volume `transcription_models` в `/data/transcription-models` |
| `TRANSCRIPTION_OFFLINE` | `false`. После успешного запроса с нужной конфигурацией `true` использует сохранённые веса и данные выравнивания |
| `TRANSCRIPTION_PYTHON` | `transcription-ml/.venv/bin/python` в checkout, `/opt/transcription-venv/bin/python` в образе |
| `HF_TOKEN` | Токен чтения Community-1 для первой загрузки |

Кеш сохраняется при пересоздании API-контейнера. Для проверки офлайн-режима
после первого успешного запроса перезапустите API с `TRANSCRIPTION_OFFLINE=true`
и снова отправьте MP3. Задайте лимит тела и таймаут ожидания ответа для этого
маршрута на reverse proxy. Значения должны учитывать размер multipart-запроса
и заданный таймаут обработки. Стандартный Compose запускает один процесс API.
При добавлении процессов или увеличении лимита заданий каждый экземпляр
ML-процесса загружает свою копию моделей.

## Обработка и ошибки

API на Python 3.14 ограничивает размер и число одновременных загрузок,
создаёт отдельный временный каталог на запрос и передаёт путь к файлу через
локальный pipe. Python 3.13 проверяет MP3 по контейнеру и кодеку, декодирует
аудио с ограничением длительности и выполняет VAD, WhisperX, выравнивание и
диаризацию Community-1. API форматирует структурированный результат. Аудио
и текст не хранятся в БД. В логах ML остаются длительности, модель,
устройство и количество спикеров.

ML-процесс стартует лениво и переиспользует загруженные модели. При превышении
таймаута API останавливает процесс и очищает временный каталог. Следующий
запрос запускает новый процесс. При штатном завершении API закрывает pipe
и даёт дочернему процессу время выйти.

- **401** — нужен действительный JWT access token.
- **413** — превышен лимит файла или тела запроса.
- **422** — проверьте, что передан один непустой MP3, что его длительность
  укладывается в лимит и в записи есть речь.
- **429** — заняты все слоты. Повторите запрос после завершения обработки.
- **503** — проверьте ML-окружение, доступ к модели, доступность CUDA и память.
  При нехватке памяти снизьте размер батча, используйте меньшую модель или
  уменьшите число параллельных заданий.
- **504** — превышен таймаут транскрибации. Сверьте лимит приложения и прокси
  с длительностью и моделью.

Версии ML-зависимостей закреплены в `transcription-ml/uv.lock`. Основные
компоненты включают WhisperX 3.8.6, Faster-Whisper 1.2.1, CTranslate2 4.7.1,
Pyannote Audio 4.0.4, PyTorch и Torchaudio 2.8.0.

## Тестирование

```bash
uv run --locked pytest -q tests/test_transcription.py
docker compose -f docker-compose.test.yml run --rm --build tests
```

Автотесты проверяют API, формирование TXT и жизненный цикл subprocess.
Для проверки качества Community-1 используйте разрешённые к обработке
записи с одним и несколькими спикерами, паузами и без речи. Сверяйте текст,
границы реплик и номера спикеров с записью. Время распознавания и
диаризации выводится в `docker compose logs api`. Во время обработки
`docker compose logs -f api` показывает текущий этап и прогресс диаризации.

## Режим с Kafka

Подключите override, чтобы отправлять задания существующему сервису
`workers`. Он использует тот же CPU-образ с Python 3.13, собираемый для API.

```bash
docker compose -f docker-compose.yml -f docker-compose.transcription-kafka.yml \
  up -d --build api workers mailpit
```

При доступном `Dockerfile.collab` можно опустить имена сервисов для запуска
всего Compose-стека. Обычная конфигурация продолжает выполнять ML в дочернем
процессе API. GPU override относится к этому обычному режиму.

HTTP-контракт остаётся прежним. API сохраняет запись во временный каталог
тома `transcription_queue` и публикует только ID задания в Kafka-топик
`edtech.transcription.v1`. Сервис `workers` обрабатывает задания последовательно,
переиспользует ML-процесс и атомарно записывает результат. По умолчанию API
принимает до четырёх одновременных запросов в режиме с Kafka. API возвращает TXT
и удаляет временные данные. Таймаут включает ожидание в очереди. После
истечения таймаута воркер пропускает удалённое задание или останавливает его
обработку. Просроченные каталоги, оставшиеся после аварийного завершения API,
периодически очищаются воркером.

Kafka возвращает сообщения повторно при сбое до подтверждения. Воркер
пропускает уже сохранённые результаты и задания, каталог которых удалён.
Режим с общим Docker-томом рассчитан на один хост. При недоступности Kafka
маршрут отвечает `503 ML_QUEUE_UNAVAILABLE`.
