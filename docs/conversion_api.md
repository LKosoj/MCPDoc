# Conversion API

Документ описывает HTTP API конвертера PDF в DOCX/Markdown и жизненный цикл
фоновых задач.

## Базовый URL

Во всех примерах используется переменная:

```bash
BASE_URL=http://127.0.0.1:8000
```

Если сервис опубликован за nginx под prefix, указывайте внешний prefix:

```bash
BASE_URL=http://host:port/pdf
```

Все `url` в ответах job являются относительными путями от базового URL сервиса.

## Какой API Использовать

Рекомендуемый путь для production-клиентов:

1. `POST /api/jobs` - создать фоновую задачу.
2. `GET /api/jobs/{id}` - периодически читать статус, progress и ETA.
3. После `status=succeeded` скачать файлы через
   `GET /api/jobs/{id}/download/{artifact}`.

`POST /api/convert` оставлен как совместимый синхронный endpoint. Он удобен для
маленьких файлов и тестов, но для больших PDF хуже: клиент держит HTTP-запрос до
конца конвертации, а DOCX возвращается внутри JSON как base64.

## Создать Job

```http
POST /api/jobs
Content-Type: multipart/form-data
```

Обязательное поле:

| Поле | Тип | Описание |
| --- | --- | --- |
| `file` | file | PDF-файл. Пустой файл вернет `400`. |

Основные поля:

| Поле | Значения | По умолчанию | Описание |
| --- | --- | --- | --- |
| `output` | `both`, `docx`, `md` | `both` | Какие результаты нужны. |
| `language` | строка | `rus+eng` | Языки Tesseract fallback, например `rus+eng`. |
| `target_language` | строка | пусто | Если задан, перевести Markdown/DOCX на этот язык через LLM. Пустое значение отключает перевод. |
| `math_ocr_provider` | `off`, `mathpix`, `local_im2latex` | `off` | Дополнительный OCR для формул. |
| `ocr_preprocess_save` | bool | `false` | Вернуть предобработанный PDF как отдельный artifact для отладки OCR. |

Дополнительные поля:

| Поле | Тип | По умолчанию | Описание |
| --- | --- | --- | --- |
| `formulas_max_pages` | int | из env | Максимум страниц для formula OCR. |
| `max_pages` | int | из env | Максимум страниц для обработки. |
| `password` | string | пусто | Пароль для зашифрованного PDF. |

OCR, OCR backend, сравнение DeepSeek/Docling, предобработка страниц,
сохранение изображений, базовая обработка формул, DOCX engine и DPI выбираются
автоматически внутри pipeline. Детектор OCR учитывает не только отсутствие
текстового слоя, но и его качество: фрагментированные блоки, склейку слов и
служебные glyph-image фрагменты. Preprocessing выбирается отдельным решением:
он включается для сканов и низкокачественных изображений, но может быть
пропущен для чистого цифрового PDF, которому нужен OCR только из-за плохого
native text layer. Рендер страниц адаптируется под физический размер страницы,
чтобы OCR получал достаточно крупное, но не чрезмерное изображение. После
DeepSeek OCR сервис проверяет не только качество текста, но и структурность
Markdown. Если DeepSeek уже дал хороший структурный результат, Docling
пропускается; если результат плоский или слабый, Docling используется как
источник структуры документа.
Клиент не управляет этими режимами через внешний API.

Перевод выполняется после выбора лучшего Markdown от DeepSeek/Docling и до
сборки Markdown/DOCX. Сервис не режет документ по страницам: он формирует чанки
по абзацам и передает предыдущий абзац как context-only подсказку, чтобы модель
лучше переводила переносы мысли между частями. В итоговый Markdown попадает
только перевод текущего чанка, поэтому контекст не дублируется. Настройки LLM
задаются переменными окружения сервера:
`PDFDOCX_TRANSLATION_BASE_URL`, `PDFDOCX_TRANSLATION_API_KEY`,
`PDFDOCX_TRANSLATION_MODEL`, `PDFDOCX_TRANSLATION_CHUNK_CHARS`,
`PDFDOCX_TRANSLATION_CONCURRENCY`, `PDFDOCX_TRANSLATION_MAX_TOKENS`.

### Пример Создания

```bash
JOB_ID=$(
  curl -s -X POST "$BASE_URL/api/jobs" \
    -F file=@document.pdf \
    -F output=both |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])'
)

echo "$JOB_ID"
```

Успешный ответ имеет HTTP `202` и сразу возвращает snapshot job:

```json
{
  "id": "09b4eb381e9b4819bef033d48c1152cf",
  "filename": "document.pdf",
  "status": "queued",
  "stage": "queued",
  "message": "Queued",
  "detail": null,
  "percent": 0.0,
  "current": null,
  "total": null,
  "elapsed_seconds": null,
  "eta_seconds": null,
  "created_at": 1777740000.0,
  "started_at": null,
  "updated_at": 1777740000.0,
  "finished_at": null,
  "result_available": false,
  "downloads": [],
  "error": null,
  "progress": []
}
```

Сохраняйте поле `id`. Это job id для всех дальнейших запросов.

## Читать Статус Job

```http
GET /api/jobs/{id}
```

Пример:

```bash
curl -s "$BASE_URL/api/jobs/$JOB_ID"
```

Статусы:

| Статус | Значение |
| --- | --- |
| `queued` | Job создана, worker еще не начал обработку. |
| `running` | Конвертация идет. |
| `succeeded` | Конвертация завершена, можно скачивать доступные artifacts. |
| `failed` | Конвертация завершилась ошибкой, детали в `error`. |

Ключевые поля snapshot:

| Поле | Описание |
| --- | --- |
| `id` | Идентификатор job. |
| `filename` | Имя загруженного PDF. |
| `status` | `queued`, `running`, `succeeded` или `failed`. |
| `stage` | Текущий этап pipeline: например `deepseek_ocr`, `docling`, `done`. |
| `message` | Человекочитаемое сообщение. |
| `detail` | Дополнительная деталь текущего этапа, если есть. |
| `percent` | Прогресс от `0` до `100`. |
| `current` / `total` | Текущий счетчик страниц или batch-единиц, если этап его отдает. |
| `elapsed_seconds` | Сколько секунд job работает. |
| `eta_seconds` | Приблизительное оставшееся время. Может быть `null`. |
| `result_available` | `true`, если результат уже лежит в job. |
| `downloads` | Список файлов, доступных для скачивания. |
| `error` | Детали ошибки при `status=failed`. |
| `progress` | Список событий progress. Может расти на длинных документах. |

Пример успешного snapshot:

```json
{
  "id": "09b4eb381e9b4819bef033d48c1152cf",
  "filename": "document.pdf",
  "status": "succeeded",
  "stage": "done",
  "message": "Conversion finished",
  "detail": "pages=47/47",
  "percent": 100.0,
  "current": 47,
  "total": 47,
  "elapsed_seconds": 184.2,
  "eta_seconds": null,
  "result_available": true,
  "downloads": [
    {
      "artifact": "docx",
      "label": "DOCX",
      "filename": "document.docx",
      "url": "api/jobs/09b4eb381e9b4819bef033d48c1152cf/download/docx"
    },
    {
      "artifact": "md",
      "label": "Markdown",
      "filename": "document.md",
      "url": "api/jobs/09b4eb381e9b4819bef033d48c1152cf/download/md"
    }
  ],
  "error": null
}
```

## Polling

Минимальный polling-цикл:

```bash
while true; do
  STATUS_JSON=$(curl -s "$BASE_URL/api/jobs/$JOB_ID")
  STATUS=$(printf '%s' "$STATUS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')
  PERCENT=$(printf '%s' "$STATUS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["percent"])')

  echo "status=$STATUS percent=$PERCENT"

  if [ "$STATUS" = "succeeded" ]; then
    break
  fi
  if [ "$STATUS" = "failed" ]; then
    printf '%s\n' "$STATUS_JSON"
    exit 1
  fi

  sleep 2
done
```

Практические правила:

- Поллить раз в `1-3` секунды достаточно.
- Не использовать `GET /result` во время работы job: для этого есть статус.
- `eta_seconds` приблизительный. На OCR/Docling этапах скорость может меняться.
- `progress` может быть большим; для UI обычно достаточно верхнеуровневых
  `stage`, `message`, `percent`, `current`, `total`, `eta_seconds`.

## Скачать Результаты

После `status=succeeded` смотрите `downloads`. Возможные artifacts:

| Artifact | Endpoint | Когда доступен |
| --- | --- | --- |
| `docx` | `/api/jobs/{id}/download/docx` | Если `output=docx` или `output=both`. |
| `md` | `/api/jobs/{id}/download/md` | Если `output=md` или `output=both`. |
| `preprocessed-pdf` | `/api/jobs/{id}/download/preprocessed-pdf` | Если `ocr_preprocess_save=true` и предобработка выполнялась. |

Примеры:

```bash
curl -fL -o result.docx "$BASE_URL/api/jobs/$JOB_ID/download/docx"
curl -fL -o result.md "$BASE_URL/api/jobs/$JOB_ID/download/md"
curl -fL -o preprocessed.pdf "$BASE_URL/api/jobs/$JOB_ID/download/preprocessed-pdf"
```

Можно использовать `downloads[].url`, если клиент корректно склеивает его с
`BASE_URL`:

```python
from urllib.parse import urljoin

download_url = urljoin(BASE_URL.rstrip("/") + "/", download["url"])
```

## Получить Результат JSON

```http
GET /api/jobs/{id}/result
```

Endpoint возвращает весь результат job как JSON:

```json
{
  "filename": "document.pdf",
  "docx_filename": "document.docx",
  "md_filename": "document.md",
  "docx_base64": "...",
  "markdown": "# Document\n\n...",
  "preprocessed_pdf_base64": null,
  "progress": [],
  "ocr_preview": null,
  "mathpix_preview": null,
  "meta": {}
}
```

Используйте этот endpoint только если нужен JSON/base64. Для браузера и больших
документов лучше download endpoints, потому что они не раздувают DOCX в base64.

Коды:

| Код | Значение |
| --- | --- |
| `200` | Job завершена, результат возвращен. |
| `409` | Job еще не завершена или результат пока недоступен. |
| `500` | Job завершилась ошибкой. |
| `404` | Job id не найден. |

## Синхронный Endpoint

```http
POST /api/convert
Content-Type: multipart/form-data
```

Форма такая же, как у `POST /api/jobs`.

Пример:

```bash
curl -s -X POST "$BASE_URL/api/convert" \
  -F file=@document.pdf \
  -F output=both > result.json
```

Ответ:

```json
{
  "filename": "document.pdf",
  "docx_filename": "document.docx",
  "md_filename": "document.md",
  "docx_base64": "...",
  "markdown": "...",
  "preprocessed_pdf_base64": null,
  "progress": [],
  "ocr_preview": null,
  "mathpix_preview": null,
  "meta": {}
}
```

## Пример На Python

```python
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urljoin

import requests


BASE_URL = "http://127.0.0.1:8000"
PDF_PATH = Path("document.pdf")


with PDF_PATH.open("rb") as handle:
    response = requests.post(
        f"{BASE_URL}/api/jobs",
        files={"file": (PDF_PATH.name, handle, "application/pdf")},
        data={
            "output": "both",
        },
        timeout=30,
    )
response.raise_for_status()
job_id = response.json()["id"]

while True:
    response = requests.get(f"{BASE_URL}/api/jobs/{job_id}", timeout=15)
    response.raise_for_status()
    job = response.json()

    print(job["status"], job["percent"], job.get("message"))

    if job["status"] == "succeeded":
        break
    if job["status"] == "failed":
        raise RuntimeError(job["error"])

    time.sleep(2)

for artifact in job["downloads"]:
    download_url = urljoin(BASE_URL.rstrip("/") + "/", artifact["url"])
    response = requests.get(
        download_url,
        timeout=60,
    )
    response.raise_for_status()
    Path(artifact["filename"]).write_bytes(response.content)
```

## Ошибки И Поведение Job

- Состояние и готовые файлы job хранятся в `PDFDOCX_TMP_DIR/jobs`. Завершённые
  job остаются доступны после перезапуска контейнера.
- Job, выполнявшаяся во время перезапуска, получает статус `failed` с ошибкой
  `SERVICE_RESTART` и не запускается повторно.
- Завершённые и упавшие job вместе с файлами удаляются через
  `PDFDOCX_JOB_TTL_SECONDS` (по умолчанию `3600` секунд).
- Одновременно работает не больше `PDFDOCX_JOB_WORKERS` job. Если заняты все
  обработчики и `PDFDOCX_JOB_QUEUE_SIZE` мест в очереди, создание job возвращает
  `503`; запрос можно повторить позже.
- Если job еще работает, download endpoints и `/result` возвращают `409`.
- Если запрошенный artifact не был создан, download endpoint вернет `404`.
- Если конвертация упала, статус job будет `failed`, а `/result` и `/download`
  вернут `500` с деталями ошибки.

## Рекомендованные Режимы

Обычный текстовый PDF:

```bash
-F output=docx
```

Скан или PDF с картинками страниц:

```bash
-F output=both
```
