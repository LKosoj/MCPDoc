# PDF Converter Service

Сервис конвертирует PDF в DOCX и Markdown через HTTP API и web-интерфейс.
MCP больше не входит в runtime-путь.

## Запуск

```bash
python -m pdf_docx_mcp.server
```

Маршруты:

- `GET /` - web-форма для загрузки PDF и скачивания DOCX/Markdown.
- `GET /health` - состояние зависимостей и конфигурации.
- `POST /api/jobs` - создать фоновую задачу конвертации.
- `GET /api/jobs/{id}` - статус, progress и ETA.
- `GET /api/jobs/{id}/result` - результат завершенной задачи.
- `GET /api/jobs/{id}/download/{docx|md|preprocessed-pdf}` - скачать
  результат как файл.
- `POST /api/convert` - совместимый синхронный multipart API.

Если сервис опубликован за nginx под `/pdf/`, web-интерфейс будет доступен как
`/pdf/`, health как `/pdf/health`, API как `/pdf/api/jobs` и
`/pdf/api/convert`.

## API

Полное описание API конвертации, job id, polling, downloads и ошибок:
[conversion_api.md](conversion_api.md).

Асинхронный пример с прогрессом:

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

Статус job содержит `status`, `percent`, `stage`, `message`,
`elapsed_seconds`, `eta_seconds`, `progress`, `downloads`, `error` и
`result_available`.
ETA считается приблизительно по текущему проценту выполнения; для DeepSeek OCR
дополнительно передаются обработанные страницы и общее число страниц.
Web-интерфейс использует download endpoints, чтобы не загружать большие DOCX
как base64 JSON.

Синхронный совместимый пример:

```bash
curl -X POST http://127.0.0.1:8000/api/convert \
  -F file=@document.pdf \
  -F output=both
```

Основные поля формы:

- `output`: `both`, `docx`, `md`.
- `language`: языки в формате Tesseract, например `rus+eng`.
- `math_ocr_provider`: `off`, `mathpix`, `local_im2latex`.
- `ocr_preprocess_save`: вернуть предобработанный PDF как artifact для отладки.

Ответ содержит DOCX в base64, Markdown, события progress, meta-данные и
предобработанный PDF, если включено `ocr_preprocess_save=true` и он был создан
внутренним pipeline.

## Стратегия Конвертации

Для обычных текстовых PDF pipeline сначала пробует `pdf2docx`.
Этот путь лучше сохраняет визуальную верстку и встроенные картинки, чем
пересборка документа из текста.

Для сканов сервис использует семантический путь:

1. Определяет, нужен ли OCR: проверяет отсутствие текста, full-page scan,
   sparse text layer и плохой native text layer со склейкой слов.
2. Отдельно решает, нужна ли предобработка изображений. Для сканов она обычно
   включается; для чистых цифровых PDF с плохим текстовым слоем OCR может идти
   без preprocessed PDF. Оригинал остается доступен для извлечения изображений и
   layout. Страницы предобработки выполняются параллельно в пределах
   `PDFDOCX_OCR_PREPROCESS_WORKERS`.
3. Запускает DeepSeek OCR, если задан `PDFDOCX_DEEPSEEK_OCR_URL` и это разрешено
   конфигурацией сервиса. Page batches могут отправляться параллельно в пределах
   `PDFDOCX_DEEPSEEK_OCR_CONCURRENCY`.
4. Проверяет Markdown от DeepSeek: отдельно оценивает полноту текста и наличие
   реальной структуры, не считая служебные `Page N` заголовки.
5. Если DeepSeek уже вернул хороший структурный Markdown, Docling пропускается.
   Иначе Docling запускается как источник структуры документа, а режим `best`
   склеивает структуру Docling с OCR-текстом DeepSeek.
6. Если семантический OCR ничего не вернул, падает обратно на Tesseract/Paddle.
7. Собирает DOCX из Markdown через Pandoc, а при сбое использует `python-docx`.

## DeepSeek OCR

Конфигурация существующего DeepSeek OCR сервиса:

```bash
PDFDOCX_DEEPSEEK_OCR_URL=http://ocr:8000/ocr
PDFDOCX_DEEPSEEK_OCR_DPI=220
PDFDOCX_DEEPSEEK_OCR_MAX_PAGES=30
PDFDOCX_DEEPSEEK_OCR_BATCH_PAGES=4
PDFDOCX_DEEPSEEK_OCR_CONCURRENCY=2
PDFDOCX_DEEPSEEK_SKIP_DOCLING_MIN_SCORE=8
PDFDOCX_DOCLING_USE_GPU=false
```

Сервис рендерит страницы PDF в PNG и отправляет их батчами как multipart
`files`. DPI является верхней целью, но итоговый рендер адаптируется под размер
страницы: для DeepSeek длинная сторона держится примерно в диапазоне
1600-2600 px, для preprocessed PDF - 1600-3200 px. Prompt не задается через env контейнера и не приходит из внешнего API:
`pdf-converter` выбирает его автоматически. Для обычного текста и full-page
сканов используется `<image>\nFree OCR.`; если в исходном PDF найдены значимые
встроенные изображения/визуальные блоки, используется
`<image>\n<|grounding|>Convert the document to markdown.`. Размер батча и лимит
страниц должны оставаться ограниченными, потому что каждая страница уходит в
GPU-сервис.

## LLM Translation

Перевод включается только непустым `target_language` в API или web-интерфейсе.
Отдельного флага включения нет: выбран язык — документ переводится, пустое
значение — результат остается на исходном языке. Перевод запускается после OCR
и выбора лучшего Markdown, но до сборки Markdown/DOCX.

При таймауте повторяется только сбойный запрос: максимум три попытки всего.
Успешные переводы сохраняются; после третьего таймаута возвращается ошибка.
Повторные попытки видны в логах конвертера.
Если текст блока в ответе пустой, содержит только пробелы или отсутствует,
для этого блока выполняется отдельный вызов перевода. Успешные блоки не
повторяются; если отдельный ответ тоже пустой, возвращается ошибка.

LLM endpoint задается только конфигурацией сервера:

```bash
PDFDOCX_TRANSLATION_BASE_URL=http://llm-gateway:8000/v1
PDFDOCX_TRANSLATION_API_KEY=...
PDFDOCX_TRANSLATION_MODEL=llmgateway/light_model
PDFDOCX_TRANSLATION_TIMEOUT_MS=200000
PDFDOCX_TRANSLATION_CHUNK_CHARS=8000
PDFDOCX_TRANSLATION_CONCURRENCY=4
PDFDOCX_TRANSLATION_MAX_TOKENS=32000
```

Сервис режет длинный Markdown на абзацные чанки, а не по страницам. Для каждого
чанка предыдущий абзац передается модели как context-only подсказка, но в
результат не добавляется, поэтому текст не дублируется.

## Выбор Качества

Внутренний режим выбора качества сначала оценивает Markdown от DeepSeek. Если
он достаточно полный и не содержит явных признаков мусора, этот текст считается
доверенным OCR-текстом. Если в нем также есть реальные структурные элементы
Markdown - заголовки, таблицы, embedded изображения или списки, Docling
пропускается. Если DeepSeek пустой, слишком короткий, содержит много повторов,
replacement chars, подозрительные длинные повторы, распознал слишком мало
страниц или дал только плоский текст, сервис запускает Docling как структурный
fallback.

Если оба результата содержат заголовки страниц вида `## Page 1`, сервис может
оценивать страницы отдельно и склеивать лучшие страницы. Это детерминированная
эвристика, а не семантическая корректура.

## Формулы

Pandoc конвертирует LaTeX math из Markdown в Word equations. Если настроены
ключи Mathpix и выбран `math_ocr_provider=mathpix`, сервис может распознать
ограниченное число отрендеренных страниц и добавить найденный LaTeX в DOCX.

## Ограничения

Идеальная конвертация PDF в DOCX невозможна для всех файлов: PDF хранит финальную
верстку, а DOCX - редактируемую структуру. Практические режимы:

OCR, OCR backend, сравнение DeepSeek/Docling, предобработка, сохранение
изображений, базовая обработка формул, DOCX engine и DPI выбираются
автоматически. Для дополнительного formula OCR можно включить Mathpix, если есть
ключи.
