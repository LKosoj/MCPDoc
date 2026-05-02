# PDF→DOCX MCP Server

MCP сервер на `mcp[fastapi]` для конвертации PDF в DOCX с OCR, Mathpix и Docling.

## Быстрый старт (локально)
```bash
# Установка основных зависимостей
pip install -r requirements.txt

# Или установка с dev зависимостями (для разработки)
pip install -e '.[dev]'

# Запуск сервера
python -m pdf_docx_mcp.server
```

## Конфиг через env (пример)
- См. `docs/env.example`
- Ключевые переменные:
  - `PDFDOCX_HOST` / `PDFDOCX_PORT`
  - `PDFDOCX_MAX_UPLOAD_MB`, `PDFDOCX_MAX_PAGES`, `PDFDOCX_TIMEOUT_MS`
  - `PDFDOCX_OCR_DEFAULT_LANGUAGE`, `PDFDOCX_TESSDATA_PREFIX`
  - `PDFDOCX_MATHPIX_APP_ID` / `PDFDOCX_MATHPIX_APP_KEY`
  - `PDFDOCX_URL_DOWNLOAD_TIMEOUT_MS` (таймаут загрузки по URL)

## MCP Tools
- `health()`: проверка Tesseract (версия) и наличия ключей Mathpix.
- `convert_pdf_to_docx(source, options)`: принимает base64 PDF или URL.
  - `options`: `ocr`, `language`, `preserve_layout`, `tables_mode`, `images`,
    `formulas`, `math_ocr_provider`, `max_pages`, `timeout_ms`, `dpi`, `password`,
    `tables_max` (default 50), `images_max` (default 50), `return_docx` (bool, по умолчанию true), `return_docling_md` (bool, по умолчанию false).
  - Возвращает: прогресс, OCR preview, Mathpix preview, base64 DOCX (если `return_docx=true`), полный Docling Markdown (если `return_docling_md=true`).

## Запуск в Docker
```bash
docker build -t pdf-docx-mcp .
docker run --rm -p 8000:8000 --env-file docs/env.example pdf-docx-mcp
```

## Тесты
```bash
pytest
```

## Проверка кода
```bash
# Линтеры
ruff check .
flake8 pdf_docx_mcp/ tests/

# Проверка типов
mypy pdf_docx_mcp/
```

## Нагрузочное/лимиты
- Ограничения задаются env: `PDFDOCX_MAX_UPLOAD_MB`, `PDFDOCX_MAX_PAGES`, `PDFDOCX_TIMEOUT_MS`.
- Для smoke нагрузки: запустить 5-10 параллельных запросов к `convert_pdf_to_docx` с большим PDF (но < лимитов) и убедиться, что статус `ok` или корректный `TIMEOUT/VALIDATION`.
- При необходимости использовать `ab`/`wrk`/`hey` (HTTP POST к FastAPI endpoint) или MCP-клиент с параллельными вызовами.

## Ограничения
- Layout/таблицы/OMML могут требовать доработки для сложных документов.
- Mathpix требует ключей; при их отсутствии математические формулы обрабатываются иначе.
- Для URL источников требуется стабильное интернет-соединение.

