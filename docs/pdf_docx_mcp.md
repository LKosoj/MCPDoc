# ТЗ: MCP-сервер конвертации PDF → DOCX (OCR и формулы)

## Цель
- Конвертация PDF (текст/скан) в DOCX с сохранением структуры (заголовки, списки, таблицы, изображения, ссылки) и поддержкой редактируемых формул (OMML, где возможно).
- Работа как MCP-сервер (JSON-RPC/transport MCP), stateless.

## Интерфейс (MCP Tools)
- Tool `health`: возвращает `{status, version, deps_check}`.
- Tool `convert_pdf_to_docx`:
  - Аргументы:
    - `source` (string): base64 encoded PDF или URL.
    - `options` (object): настройки конвертации (см. ниже).
  - Поддержка прогресса: сервер должен отправлять уведомления о прогрессе (parsing -> ocr -> layout -> docx).
  - `options`:
    - `ocr`: `auto|on|off` (по умолчанию `auto`).
    - `language`: коды для OCR (пример `rus+eng`).
    - `preserve_layout`: bool.
    - `tables_mode`: `detect|grid|flow`.
    - `images`: `embed|extract|drop`.
    - `formulas`: `auto|math_ocr|image` (по умолчанию `auto`).
    - `math_ocr_provider`: `mathpix|off|local_im2latex`.
    - `max_pages`, `timeout_ms`, `dpi` (для OCR), `password`.
  - Лимит входа: `MAX_UPLOAD_MB` (конфиг).

## Выход
- Успех: `{docx: <base64>, meta: {pages, ocr_used, formulas_total, formulas_converted, duration_ms, warnings: []}}`.
- Ошибка: `{code, message, type, details}`, `type ∈ {VALIDATION, CONVERSION, TIMEOUT, UNSUPPORTED_FORMAT, INTERNAL}`.

## Функциональные требования
- Поддержка текстовых и сканированных PDF; автодетект скана, включение OCR при `auto/on`.
- Сохранение структуры: заголовки, списки, таблицы, изображения, гиперссылки.
- Таблицы: детект и перенос в DOCX; при сбое — фолбэк в текст с предупреждением.
- Формулы: попытка OMML через math-OCR; при низкой уверенности — изображение с предупреждением.
- Парольные PDF (если задан пароль), частично поврежденные — корректные ошибки/варнинги.
- Очистка временных файлов после запроса.

## Нефункциональные требования
- Производительность: ориентир ≥2 стр/с для текстовых PDF; KPI для OCR зафиксировать отдельно.
- Память: лимит процесса (конфиг, напр. 512–1024 МБ).
- Таймаут конверсии: дефолт 60–120 с (конфигируемо).
- Масштабируемость: горизонтальное; readiness/liveness/health.
- Логи: структурированные, уровни INFO/WARN/ERROR, request_id.
- Метрики: успех/ошибка, длительность, OCR used, math-OCR used, кол-во таблиц/формул.
- Безопасность: https/allowlist для URL, лимиты размера и страниц, защита от pdf/zip-bomb, изоляция temp, удаление временных данных.

## Технологический стек (рекомендации 2025)
- Основа: `mcp` (Python SDK) для реализации протокола.
- Извлечение/layout: Docling (есть интеграции с OCR); PyMuPDF как fallback; Poppler/pdfinfo для метаданных.
- OCR: Tesseract (базовый) или PaddleOCR (лучше качество/скорость); можно через Docling интеграцию.
- Таблицы: встроенный детект Docling; при необходимости camelot/tabula.
- Генерация DOCX: python-docx (основной), опционально pandoc (pdf→html→docx) как быстрый режим с меньшим контролем.
- Формулы: Mathpix (или аналог) → LaTeX → OMML (pandoc/omml-конвертер); фолбэк — изображение.
- CLI: `pdfinfo`, `pdftoppm` (растр под OCR).

## Алгоритм (высокоуровневый)
1) Валидация входа, лимитов, пароля.
2) Report progress: "Loading PDF".
3) Загрузка/декодирование PDF.
4) Детект скана; при необходимости — OCR.
5) Report progress: "Analyzing Layout (Docling)".
6) Layout-анализ Docling → структура.
7) Таблицы/Формулы: извлечение и обработка.
8) Report progress: "Generating DOCX".
9) Генерация DOCX.
10) Очистка temp, возврат результата.

## Конфигурация
- Env/конфиг: порт, MAX_UPLOAD_MB, MAX_PAGES, TIMEOUT, OCR язык по умолчанию, пути к tesseract/langdata, включение Docling OCR backend, ключи Mathpix, лимиты на внешние API, temp dir, лимиты CPU/Mem.

## Ошибки
- `VALIDATION`: неверный вход, превышен размер/страницы, нет пароля.
- `CONVERSION`: сбои парсинга/рендера, math-OCR ошибки.
- `TIMEOUT`: общий таймаут или внешнее API.
- `UNSUPPORTED_FORMAT`: неподдерживаемые шифры/фичи.
- `INTERNAL`: прочие исключения.
- Сообщения человекочитаемые, по возможности с указанием страницы/шага.

## Тестирование
- Фикстуры: текстовые PDF, многоколонные, с таблицами, с шрифтами/ссылками; сканы разного качества; PDF с паролем; поврежденные; формулы (вектор/растр); большие документы.
- Проверки: структура (параграфы/таблицы), автовключение OCR, конверсия формул в OMML с варнингами при фолбэке, время/память в KPI.
- Нагрузка: параллельные запросы, большие PDF; проверка таймаутов/лимитов.

## Деплой и среда
- Docker: мультистейдж сборка (системные пакеты `poppler-utils`, `tesseract-ocr`, `libgl1` + python dependencies).
- Лимиты: cgroups CPU/Mem.
- Переменные окружения: `MATHPIX_APP_ID`, `MATHPIX_APP_KEY`, `TESSDATA_PREFIX`.
- Логи/метрики: совместимые с observability-стеком.

## Документация
- Описание MCP Tools, примеры вызова.
- Требования к ключам API (Mathpix).
- Известные ограничения.

---

# Чек-лист разработки
- [x] Настроить проект: `pyproject.toml` / `requirements.txt` с `mcp`, `docling`, `python-docx`.
- [x] Создать `Dockerfile`: установка system deps (tesseract, poppler), user non-root.
- [x] Конфиг: Environment variables (Port, Limits, Keys).
- [x] Реализовать MCP Server (`FastMCP` или low-level SDK).
- [x] Tool `convert_pdf_to_docx`:
  - [x] Валидация входных данных и пароля.
  - [x] Пайплайн: Load -> OCR check -> Docling Layout -> DOCX gen.
  - [x] Уведомления о прогрессе (context.report_progress).
- [x] Интеграция OCR (Tesseract через Docling или напрямую).
- [x] Интеграция Mathpix (опционально, если есть ключи).
- [x] Генерация DOCX:
  - [x] Текст и стили (через простой markdown Docling/OCR).
  - [x] Таблицы (markdown→DOCX).
  - [x] Изображения (встраивание из PDF при `images=embed`, кастом `images_max`).
  - [x] Формулы (latex из Mathpix вставляется текстом; OMML пока не реализован).
- [x] Tool `health`: проверка доступности Tesseract, валидность ключей.
- [x] Тесты: unit-тесты парсеров, e2e тесты на фикстурах PDF.
- [x] Документация (README.md) с примерами конфигурации для Claude Desktop / Cursor.
- [x] Нагрузка: параллельные запросы, большие документы; проверка таймаутов/лимитов.
- Опциональные ответы: `return_docx` (по умолчанию true), `return_docling_md` (по умолчанию false); `docling_md` возвращается полностью без обрезки.
- Defaults: `tables_max=50`, `images_max=50`.

