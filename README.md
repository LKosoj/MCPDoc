# PDF Converter

HTTP-сервис для конвертации PDF в Markdown и DOCX.

## Возможности

- Web-интерфейс: загрузка PDF, live-прогресс, ETA, скачивание DOCX/MD.
- API:
  - `POST /api/jobs` + `GET /api/jobs/{id}` для конвертации с прогрессом.
  - `POST /api/convert` для совместимого синхронного запроса.
- OCR pipeline автоматически определяет, нужен ли OCR: учитывает не только
  отсутствие текста, но и плохой native text layer со склейкой слов и
  фрагментированными glyph-image блоками. DeepSeek OCR запускается для сканов и
  таких проблемных цифровых PDF, Docling даёт структуру документа, Tesseract/Paddle
  — последний fallback.
- В режиме `best` сервис использует DeepSeek как основной OCR-текст. Если
  DeepSeek уже вернул хороший структурный Markdown, Docling пропускается;
  иначе Docling добавляет структуру: заголовки, таблицы и изображения.
- Улучшение входных изображений перед OCR: контраст, резкость, denoise,
  авто-бинаризация. Preprocessing включается отдельно от OCR: для сканов и
  низкокачественных изображений, но не для чистых цифровых PDF с плохим
  текстовым слоем.
- DOCX generation автоматически выбирает `pdf2docx` для обычных PDF и
  семантический Markdown -> Pandoc DOCX для OCR/формул; `python-docx`
  используется как внутренний fallback.
- Картинки:
  - `pdf2docx` сохраняет изображения из исходного PDF.
  - embedded изображения из Docling Markdown материализуются и передаются в Pandoc.
- Формулы:
  - LaTeX из Docling/DeepSeek Markdown конвертируется Pandoc в Word equations.
  - Mathpix может дополнительно обработать несколько страниц и добавить формулы в DOCX.

## Запуск локально

```bash
pip install -r requirements.txt
python -m pdf_docx_mcp.server
```

Открыть:

```text
http://127.0.0.1:8000/
```

За nginx reverse proxy сервис можно публиковать под prefix, например `/pdf/`.
Web-интерфейс использует относительные API path, поэтому `/pdf/api/jobs` и
`/pdf/api/convert` будут работать при `proxy_pass http://pdf-converter:8000/`.

## Docker

```bash
docker build -t pdf-converter .
docker run --rm -p 8000:8000 --env-file docs/env.example pdf-converter
```

## API

Подробный контракт API, жизненный цикл job, polling и скачивание результатов:
[docs/conversion_api.md](docs/conversion_api.md).

Асинхронный API с прогрессом:

```bash
JOB_ID=$(
  curl -s -X POST http://127.0.0.1:8000/api/jobs \
    -F file=@document.pdf \
    -F output=both |
  python -c 'import json,sys; print(json.load(sys.stdin)["id"])'
)

curl http://127.0.0.1:8000/api/jobs/$JOB_ID
curl http://127.0.0.1:8000/api/jobs/$JOB_ID/result
curl -OJ http://127.0.0.1:8000/api/jobs/$JOB_ID/download/docx
curl -OJ http://127.0.0.1:8000/api/jobs/$JOB_ID/download/md
```

`GET /api/jobs/{id}` возвращает `status`, `percent`, `stage`, `message`,
`elapsed_seconds`, `eta_seconds`, `progress`, `downloads` и признак
`result_available`. Web-интерфейс использует `/download/...`, чтобы большие
DOCX не проходили через base64 JSON в браузере.

Совместимый синхронный API:

```bash
curl -X POST http://127.0.0.1:8000/api/convert \
  -F file=@document.pdf \
  -F output=both
```

Ответ содержит:

- `docx_base64`
- `markdown`
- `preprocessed_pdf_base64`, если включено `ocr_preprocess_save=true`
- `progress`
- `meta`

## Конфигурация

Основные переменные окружения:

- `PDFDOCX_HOST`, `PDFDOCX_PORT`
- `PDFDOCX_MAX_UPLOAD_MB`, `PDFDOCX_MAX_PAGES`, `PDFDOCX_TIMEOUT_MS`
- `PDFDOCX_JOB_WORKERS`, `PDFDOCX_JOB_QUEUE_SIZE`, `PDFDOCX_JOB_TTL_SECONDS`
- `PDFDOCX_OCR_DEFAULT_LANGUAGE`
- `PDFDOCX_OCR_PREPROCESS_WORKERS`
- `PDFDOCX_DEEPSEEK_OCR_URL`, например `http://ocr:8000/ocr`
- `PDFDOCX_DEEPSEEK_OCR_MAX_PAGES`, `PDFDOCX_DEEPSEEK_OCR_BATCH_PAGES`
- `PDFDOCX_DEEPSEEK_OCR_CONCURRENCY`
- `PDFDOCX_DEEPSEEK_SKIP_DOCLING_MIN_SCORE`
- `PDFDOCX_DOCLING_USE_GPU`
- `PDFDOCX_TRANSLATION_BASE_URL`, OpenAI-compatible `/v1` base URL
- `PDFDOCX_TRANSLATION_API_KEY`, `PDFDOCX_TRANSLATION_MODEL`
- `PDFDOCX_TRANSLATION_CHUNK_CHARS`, `PDFDOCX_TRANSLATION_CONCURRENCY`
- `PDFDOCX_TRANSLATION_MAX_TOKENS`
- `PDFDOCX_MATHPIX_APP_ID`, `PDFDOCX_MATHPIX_APP_KEY`
- `PDFDOCX_MATHPIX_MAX_PAGES`

Пример: [docs/env.example](docs/env.example).

## Тесты

```bash
pytest
```

## Ограничения

PDF не хранит полноценную структуру Word-документа, поэтому 100% восстановление
невозможно для всех документов. Лучший практический режим:

OCR, OCR backend, сравнение DeepSeek/Docling, предобработка, сохранение
изображений, базовая обработка формул, DOCX engine и DPI выбираются
автоматически. Для дополнительного formula OCR можно включить
`math_ocr_provider=mathpix`, если есть ключи.

Перевод через LLM включается выбором `target_language` в API или web UI. Если
целевой язык пустой, перевод не выполняется. Текст переводится после выбора
лучшего OCR/Docling Markdown и до генерации Markdown/DOCX. Длинные документы
режутся на абзацные чанки, а предыдущий абзац передается модели только как
контекст, без повторного включения в результат.

По умолчанию запрос перевода ждёт ответ 200 секунд. При таймауте повторяется
только этот запрос, максимум три попытки всего; готовые переводы не повторяются.
После третьего таймаута задание завершается ошибкой. Повторы записываются в лог.
Лимит ответа модели по умолчанию — 32 000 токенов на запрос.
Если модель вернула пустой перевод блока, этот блок переводится отдельным
повторным вызовом; корректные переводы остальных блоков сохраняются.

Фоновые задания выполняются ограниченным числом обработчиков. Состояние и
готовые файлы сохраняются в каталоге `PDFDOCX_TMP_DIR/jobs`, поэтому завершённые
задания остаются доступными после перезапуска сервиса. Задание, выполнявшееся во
время перезапуска, помечается как прерванное и не запускается повторно.

Для сканов предобработка страниц выполняется параллельно в пределах
`PDFDOCX_OCR_PREPROCESS_WORKERS`. Рендер страниц адаптируется под размер листа:
небольшие страницы дорендериваются крупнее, большие страницы ограничиваются по
длинной стороне, чтобы OCR не получал слишком мелкие или чрезмерно тяжелые
изображения. DeepSeek OCR отправляет page batches параллельно в пределах
`PDFDOCX_DEEPSEEK_OCR_CONCURRENCY`. Минимальный score доверия к DeepSeek-тексту
в режиме `best` задает `PDFDOCX_DEEPSEEK_SKIP_DOCLING_MIN_SCORE`; Docling
пропускается только если у DeepSeek дополнительно есть реальные структурные
элементы: заголовки, таблицы, картинки или списки.
