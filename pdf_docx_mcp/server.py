import base64
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from fastapi.concurrency import run_in_threadpool
from mcp.server import FastMCP
from mcp.server.fastmcp import Context
from pydantic import BaseModel, Field, ValidationError

from pdf_docx_mcp.config import settings
from pdf_docx_mcp.docx_gen import build_docx_base64
from pdf_docx_mcp.mathpix import MathpixConfigError, mathpix_ocr
from pdf_docx_mcp.ocr import ocr_pdf_with_paddle, ocr_pdf_with_tesseract
from pdf_docx_mcp.docling_pipeline import parse_with_docling
from pdf_docx_mcp.images import extract_images
from pdf_docx_mcp.tables import extract_tables
from pdf_docx_mcp.preprocessing import preprocess_pdf_for_ocr, should_preprocess


server = FastMCP(name="PDF→DOCX MCP Server")


class ConvertOptions(BaseModel):
    ocr: str = Field("auto", pattern="^(auto|on|off)$")
    ocr_force: bool = Field(False, description="Force OCR on all pages (for scans)")
    ocr_quality: str = Field("high", pattern="^(high|normal)$", description="OCR quality: high=slower but better")
    ocr_preprocess: str = Field(
        "auto", 
        pattern="^(auto|on|off)$",
        description="Preprocess images for better OCR: auto=for scans, on=always, off=never"
    )
    ocr_preprocess_save: bool = Field(
        False,
        description="Save preprocessed PDF for debugging"
    )
    language: Optional[str] = Field(
        None, description="OCR languages, e.g. rus+eng"
    )
    preserve_layout: bool = True
    tables_mode: str = Field("detect", pattern="^(detect|grid|flow)$")
    tables_max: Optional[int] = None  # None = без лимита
    images: str = Field("embed", pattern="^(embed|extract|drop)$")
    images_max: Optional[int] = None  # None = без лимита, извлекаем все
    formulas: str = Field("auto", pattern="^(auto|math_ocr|image)$")
    math_ocr_provider: str = Field(
        "mathpix", pattern="^(mathpix|off|local_im2latex)$"
    )
    max_pages: Optional[int] = None
    timeout_ms: Optional[int] = None
    dpi: Optional[int] = None
    password: Optional[str] = None
    return_docx: bool = True
    return_docling_md: bool = True  # Docling по умолчанию — лучшее качество


HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def _is_url(value: str) -> bool:
    return bool(HTTP_URL_RE.match(value))


def _decode_base64_pdf(source: str) -> bytes:
    try:
        return base64.b64decode(source, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("source is not valid base64 PDF data") from exc


def _check_size_limit(data: bytes) -> None:
    mb = len(data) / (1024 * 1024)
    if mb > settings.max_upload_mb:
        raise ValueError(f"PDF exceeds max_upload_mb={settings.max_upload_mb}")


def _check_allowlist(url: str) -> None:
    if (
        settings.allowlist_url_prefix and
        not url.startswith(str(settings.allowlist_url_prefix))
    ):
        raise ValueError("URL not allowed by allowlist prefix")


def _download_pdf_from_url(url: str) -> bytes:
    """
    Загружает PDF файл по URL с проверкой размера и таймаута.
    """
    try:
        response = requests.get(
            url,
            timeout=settings.url_download_timeout_ms / 1000.0,
            headers={"User-Agent": "PDF-DOCX-MCP-Server/0.1.0"},
        )
        response.raise_for_status()

        # Проверка типа контента
        content_type = response.headers.get("content-type", "").lower()
        if "application/pdf" not in content_type and "pdf" not in content_type:
            raise ValueError(
                f"URL does not return PDF content-type: {content_type}"
            )

        pdf_bytes = response.content

        # Проверка размера
        _check_size_limit(pdf_bytes)

        return pdf_bytes

    except requests.exceptions.RequestException as exc:
        raise ValueError(f"Failed to download PDF from URL: {exc}") from exc


def _fake_progress(stages: List[str]) -> List[Dict[str, Any]]:
    now = time.time()
    return [
        {"stage": stage, "ts": now + idx * 0.01}
        for idx, stage in enumerate(stages)
    ]


# Маппинг кодов языков Tesseract → EasyOCR
_LANG_MAP = {
    "rus": "ru",
    "eng": "en", 
    "deu": "de",
    "fra": "fr",
    "spa": "es",
    "ita": "it",
    "por": "pt",
    "chi_sim": "ch_sim",
    "chi_tra": "ch_tra",
    "jpn": "ja",
    "kor": "ko",
    "ara": "ar",
}


def _convert_lang_codes(tesseract_langs: str) -> list[str]:
    """
    Преобразует языковые коды из формата Tesseract в формат EasyOCR.
    
    Примеры:
        "rus+eng" → ["ru", "en"]
        "rus" → ["ru"]
        "chi_sim+eng" → ["ch_sim", "en"]
    """
    codes = tesseract_langs.split("+")
    result = []
    for code in codes:
        code = code.strip().lower()
        if code in _LANG_MAP:
            result.append(_LANG_MAP[code])
        elif len(code) == 2:
            # Уже в формате EasyOCR
            result.append(code)
        else:
            # Неизвестный код — пробуем как есть
            result.append(code)
    return result if result else ["en"]  # fallback на английский


def _pdf_needs_ocr(pdf_bytes: bytes, password: Optional[str] = None) -> bool:
    """
    Определяет, нужен ли OCR для PDF.
    
    Возвращает True если PDF не содержит текстового слоя (скан).
    Проверяет первые несколько страниц на наличие текста.
    """
    try:
        import fitz  # type: ignore
    except Exception:
        return True  # Если не можем проверить — лучше сделать OCR
    
    doc = None
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if doc.is_encrypted and password:
            doc.authenticate(password)
        
        # Проверяем первые 3 страницы (или меньше если документ короче)
        pages_to_check = min(3, doc.page_count)
        total_text_len = 0
        
        for i in range(pages_to_check):
            page = doc[i]
            text = page.get_text().strip()
            total_text_len += len(text)
        
        # Если средняя длина текста на странице < 100 символов — нужен OCR
        avg_text = total_text_len / pages_to_check if pages_to_check > 0 else 0
        return avg_text < 100
        
    except Exception:
        return True  # При ошибке — лучше сделать OCR
    finally:
        if doc:
            doc.close()


def _get_pdf_page_count(pdf_bytes: bytes, password: Optional[str]) -> int:
    """
    Открывает PDF, проверяет пароль, возвращает кол-во страниц.
    Закрывает документ сразу.
    """
    try:
        import fitz  # type: ignore
    except Exception as exc_fitz:  # noqa: BLE001
        raise RuntimeError(f"PyMuPDF import failed: {exc_fitz}") from exc_fitz

    doc = None
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        # В PyMuPDF 1.24+ пароль проверяется через authenticate()
        if doc.is_encrypted:
            if not password:
                raise ValueError("PDF is encrypted but no password provided")
            if not doc.authenticate(password):
                raise ValueError("Wrong password for encrypted PDF")
        return doc.page_count
    except ValueError:
        raise
    except Exception as exc_open:  # noqa: BLE001
        raise ValueError(
            f"Failed to open PDF: {exc_open}"
        ) from exc_open
    finally:
        if doc:
            doc.close()


@server.tool()
async def health() -> dict:
    """
    Проверка зависимостей: Tesseract, Mathpix конфиг.
    """
    tesseract_ok = True
    tesseract_version = None
    mathpix_ok = bool(settings.mathpix_app_id and settings.mathpix_app_key)

    try:
        import pytesseract  # type: ignore

        tesseract_version = str(pytesseract.get_tesseract_version())
    except Exception:  # noqa: BLE001
        tesseract_ok = False

    return {
        "status": "ok" if tesseract_ok else "warn",
        "version": "0.1.0",
        "deps": {
            "tesseract": {"ok": tesseract_ok, "version": tesseract_version},
            "mathpix": {"configured": mathpix_ok},
        },
    }


@server.tool()
async def convert_pdf_to_docx(
    source: str, 
    options: Dict[str, Any] | None = None,
    ctx: Optional[Context] = None
) -> dict:
    """
    Конвертация PDF в DOCX с поддержкой base64 и URL источников.
    Включает OCR, извлечение таблиц, изображений и математических формул.
    
    Поддерживает MCP прогресс в реальном времени при вызове через MCP клиент.
    """
    try:
        opts = ConvertOptions.model_validate(options or {})
    except ValidationError as exc:
        return {
            "error": "VALIDATION",
            "details": exc.errors(),
        }

    # Helper для отправки прогресса (работает только через MCP)
    async def report(progress_value: float, message: str) -> None:
        if ctx is not None:
            try:
                ctx.report_progress(progress_value, 100.0, message)
            except Exception:
                pass  # Игнорируем ошибки прогресса

    await report(0, "🔄 Загрузка PDF...")

    # Проверка источника: URL или base64
    pdf_bytes: Optional[bytes] = None
    if _is_url(source):
        _check_allowlist(source)
        # Выполняем синхронный запрос в пуле потоков, чтобы не блокировать loop
        pdf_bytes = await run_in_threadpool(_download_pdf_from_url, source)
        source_kind = "url"
    else:
        pdf_bytes = _decode_base64_pdf(source)
        _check_size_limit(pdf_bytes)
        source_kind = "base64"

    await report(5, "📄 PDF загружен")

    progress: List[Dict[str, Any]] = []

    def mark(stage: str, detail: Optional[str] = None) -> None:
        progress.append({"stage": stage, "ts": time.time(), "detail": detail})

    # Шаг: открытие PDF (для проверки пароля/страниц)
    page_count = None
    if pdf_bytes:
        mark("load", "open_pdf")
        await report(10, "📖 Открытие PDF...")
        try:
            page_count = await run_in_threadpool(
                _get_pdf_page_count, pdf_bytes, opts.password
            )
        except ValueError as exc_open:
            return {"error": "VALIDATION", "details": str(exc_open)}
        except Exception as exc_open:
            return {"error": "CONVERSION", "details": str(exc_open)}

        await report(15, f"📄 PDF открыт: {page_count} стр.")

        # Проверка лимита страниц
        max_pages_allowed = opts.max_pages or settings.max_pages
        if page_count and page_count > max_pages_allowed:
            return {
                "error": "VALIDATION",
                "details": (
                    f"PDF pages={page_count} "
                    f"exceeds max_pages={max_pages_allowed}"
                ),
            }

    ocr_text: Optional[List[str]] = None
    mathpix_result: Optional[Dict[str, Any]] = None
    docling_md: Optional[str] = None
    images: Optional[List[Tuple[bytes, str]]] = None
    tables_data: Optional[List[List[List[str]]]] = None
    
    # Определяем нужен ли OCR
    needs_ocr = False
    if pdf_bytes and opts.ocr == "auto":
        mark("detect_ocr", "checking")
        await report(20, "🔍 Анализ текстового слоя...")
        needs_ocr = await run_in_threadpool(
            _pdf_needs_ocr, pdf_bytes, opts.password
        )
        mark("detect_ocr", f"needs_ocr={needs_ocr}")
        await report(25, f"🔍 OCR {'нужен' if needs_ocr else 'не нужен'}")
    elif opts.ocr == "on":
        needs_ocr = True
    
    # Предобработка изображений для улучшения OCR (для сканов)
    do_preprocess = (
        opts.ocr_preprocess == "on" or
        (opts.ocr_preprocess == "auto" and needs_ocr)
    )
    preprocessed_pdf_b64: Optional[str] = None
    if pdf_bytes and do_preprocess:
        mark("preprocess", "start")
        await report(27, "🖼️ Предобработка изображений...")
        try:
            pdf_bytes = await run_in_threadpool(
                preprocess_pdf_for_ocr,
                pdf_bytes,
                dpi=max(opts.dpi or 200, 350),  # Минимум 350 для OCR
                enhance_contrast=None,  # Auto — анализ каждой страницы
                enhance_sharpness=3,
                denoise=True,
                binarize=None,  # Auto — решение по методу Отсу
                auto_mode=True,  # Автоматический подбор параметров
                password=opts.password,
            )
            mark("preprocess", "done")
            await report(29, "✅ Предобработка завершена")
            # Сохраняем для отладки если запрошено
            if opts.ocr_preprocess_save:
                preprocessed_pdf_b64 = base64.b64encode(pdf_bytes).decode("utf-8")
        except Exception as exc_preprocess:
            # Предобработка не критична — продолжаем с оригиналом
            mark("preprocess", f"failed: {exc_preprocess}")
            await report(29, "⚠️ Предобработка пропущена")
    
    # Docling — основной конвертер (умеет и текст и OCR)
    # Запускаем его первым, если включён
    if pdf_bytes and opts.return_docling_md:
        mark("docling", "start")
        await report(30, "🔄 Docling: парсинг документа...")
        # Преобразуем формат языков: "rus+eng" → ["ru", "en"]
        lang_str = opts.language or settings.ocr_default_language
        ocr_langs = _convert_lang_codes(lang_str)
        # Docling с настройками качества OCR
        docling_md = await run_in_threadpool(
            parse_with_docling, 
            pdf_bytes, 
            include_images=True, 
            ocr_languages=ocr_langs,
            force_ocr=opts.ocr_force or needs_ocr,  # Принудительно для сканов
            high_quality=(opts.ocr_quality == "high")
        )
        mark("docling", "done" if docling_md else "failed")
        await report(60, "✅ Docling: готово" if docling_md else "⚠️ Docling: не удалось")
    
    # Fallback на Tesseract/Paddle OCR если Docling не сработал и нужен OCR
    if pdf_bytes and needs_ocr and not docling_md:
        mark("ocr", "start")
        await report(65, "🔤 Fallback OCR: Tesseract...")
        lang = opts.language or settings.ocr_default_language
        dpi = opts.dpi or 200
        try:
            ocr_text = await run_in_threadpool(
                ocr_pdf_with_tesseract, pdf_bytes, lang=lang, dpi=dpi
            )
        except Exception as exc_tess:  # noqa: BLE001
            # fallback на PaddleOCR
            await report(70, "🔤 Fallback OCR: PaddleOCR...")
            try:
                ocr_text = await run_in_threadpool(
                    ocr_pdf_with_paddle, pdf_bytes, lang="en", dpi=dpi
                )
            except Exception as exc_paddle:  # noqa: BLE001
                # OCR не критичен если есть Docling
                if not docling_md:
                    return {
                        "error": "CONVERSION",
                        "details": (
                            f"OCR failed: tesseract={exc_tess}; "
                            f"paddle={exc_paddle}"
                        ),
                    }
        mark("ocr", "done")
        await report(75, "✅ OCR завершён")

    # Демонстрационный вызов Mathpix (позже будет применяться к
    # выделенным областям формул).
    if (
        pdf_bytes
        and opts.formulas in ("auto", "math_ocr")
        and opts.math_ocr_provider == "mathpix"
    ):
        mark("math_ocr", "start")
        await report(78, "🧮 Распознавание формул (Mathpix)...")
        try:
            def _mathpix_preview_task(
                data: bytes, p_dpi: int, p_timeout: Optional[int]
            ) -> Dict[str, Any]:
                try:
                    import fitz  # type: ignore
                    with fitz.open(stream=data, filetype="pdf") as doc:
                        if doc.page_count > 0:
                            page = doc[0]
                            pix = page.get_pixmap(dpi=p_dpi)
                            img_bytes = pix.tobytes("png")
                            return mathpix_ocr(img_bytes, timeout_ms=p_timeout)
                except Exception as exc:
                    raise RuntimeError(
                        f"Mathpix preview failed: {exc}"
                    ) from exc
                return {}

            mathpix_raw = await run_in_threadpool(
                _mathpix_preview_task,
                pdf_bytes,
                opts.dpi or 200,
                opts.timeout_ms or settings.mathpix_timeout_ms
            )

            if mathpix_raw:
                # Сохраняем только ключевые поля для ответа
                mathpix_result = {
                    "latex_simplified": mathpix_raw.get("latex_simplified"),
                    "latex_styled": mathpix_raw.get("latex_styled"),
                    "text": mathpix_raw.get("text"),
                    "error": mathpix_raw.get("error"),
                }
        except MathpixConfigError as exc_cfg:
            mathpix_result = {"error": "CONFIG", "details": str(exc_cfg)}
        except Exception as exc_mathpix:  # noqa: BLE001
            mathpix_result = {"error": "MATHPIX", "details": str(exc_mathpix)}
        mark("math_ocr", "done")
        await report(82, "✅ Формулы обработаны")

    if pdf_bytes:
        mark("analyze_layout", "start")
        await report(85, "📊 Анализ структуры документа...")
        # Docling уже запущен выше, не дублируем
        
        # Извлекаем изображения только если не используем Docling
        # (Docling встраивает изображения в markdown)
        if opts.images == "embed" and not docling_md:
            # Без лимита если не указан явно
            max_img = opts.images_max if opts.images_max is not None else 10000
            images = await run_in_threadpool(
                extract_images, pdf_bytes, max_images=max_img
            )

        # Таблицы извлекаем только если не используем Docling
        # (Docling сам обрабатывает таблицы)
        if not docling_md:
            max_tbl = opts.tables_max if opts.tables_max is not None else 1000
            tables_data = await run_in_threadpool(
                extract_tables,
                pdf_bytes,
                flavor=(
                    "lattice"
                    if opts.tables_mode in ("detect", "grid")
                    else "stream"
                ),
                max_tables=max_tbl,
            )
        mark(
            "analyze_layout",
            (
                "done" if (docling_md is not None or images or tables_data)
                else "skipped"
            ),
        )

    response_docx = None
    if opts.return_docx:
        await report(90, "📝 Генерация DOCX...")
        response_docx = await run_in_threadpool(
            build_docx_base64,
            ocr_text,
            title="PDF→DOCX (draft)",
            docling_md=docling_md,  # Docling включён по умолчанию
            images=images if opts.images == "embed" and not docling_md else None,
            math_latex=(
                mathpix_result.get("latex_simplified")
                if isinstance(mathpix_result, dict) else None
            ),
            tables=tables_data,
        )
        await report(100, "✅ Конвертация завершена!")

    return {
        "status": "ok",
        "source_kind": source_kind,
        "options": opts.model_dump(),
        "progress": progress,
        "ocr_preview": ocr_text[:2] if ocr_text else None,
        "mathpix_preview": mathpix_result,
        "docling_md": docling_md,
        "docx": response_docx,
        "preprocessed_pdf": preprocessed_pdf_b64,  # Для отладки предобработки
        "meta": {
            "message": (
                "Draft pipeline: OCR/Mathpix wired; "
                "DOCX from Docling MD or OCR text"
            ),
            "max_upload_mb": settings.max_upload_mb,
        },
    }


def main() -> None:
    import os
    import signal

    def handle_signal(signum: int, frame: Any) -> None:
        """Принудительное завершение процесса."""
        print(f"\n[MCP Server] Получен сигнал {signum}, завершение...")
        # os._exit() обходит asyncio event loop и завершает процесс немедленно
        os._exit(0)

    # Регистрируем обработчики сигналов
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    server.run()


if __name__ == "__main__":
    main()
