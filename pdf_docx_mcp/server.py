import base64
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError

from pdf_docx_mcp.config import settings
from pdf_docx_mcp.deepseek_ocr import ocr_pdf_with_deepseek
from pdf_docx_mcp.docx_gen import DocxBuildError, build_docx_base64, _fit_native_block
from pdf_docx_mcp.mathpix import MathpixConfigError, mathpix_ocr
from pdf_docx_mcp.markdown_select import (
    choose_markdown,
    markdown_to_plain_text,
    markdown_acceptance,
    markdown_quality_score,
    markdown_structure_score,
    strip_synthetic_page_headings,
)
from pdf_docx_mcp.ocr_consensus import repair_low_quality_pages
from pdf_docx_mcp.ocr import ocr_pdf_with_paddle, ocr_pdf_with_tesseract
from pdf_docx_mcp.docling_pipeline import parse_with_docling
from pdf_docx_mcp.images import extract_images
from pdf_docx_mcp.formula_layout import restore_formula_layout
from pdf_docx_mcp.llm_translate import (
    TextBlockForTranslation,
    TranslationConfig,
    translate_markdown,
    translate_text_blocks,
)
from pdf_docx_mcp.native_layout import (
    NativeTextBlock,
    apply_block_translations,
    extract_native_text_blocks,
    native_blocks_to_markdown,
)
from pdf_docx_mcp.tables import extract_tables
from pdf_docx_mcp.preprocessing import preprocess_pdf_for_ocr


ProgressCallback = Callable[[Dict[str, Any]], None]

DEEPSEEK_GROUNDING_PROMPT = "<image>\n<|grounding|>Convert the document to markdown."
DEEPSEEK_FREE_OCR_PROMPT = "<image>\nFree OCR."
DEEPSEEK_STRUCTURED_SKIP_MIN_SCORE = 2.0


def deepseek_ocr_prompt_for_pdf(
    pdf_bytes: bytes,
    password: Optional[str] = None,
    max_pages: Optional[int] = None,
) -> tuple[str, str]:
    if _pdf_has_embedded_visual_content(pdf_bytes, password=password, max_pages=max_pages):
        return DEEPSEEK_GROUNDING_PROMPT, "grounding"
    return DEEPSEEK_FREE_OCR_PROMPT, "free"


class ConvertOptions(BaseModel):
    ocr: str = Field("auto", pattern="^(auto|on|off)$")
    ocr_force: bool = Field(False, description="Force OCR on all pages (for scans)")
    ocr_quality: str = Field("high", pattern="^(high|normal)$", description="OCR quality: high=slower but better")
    ocr_preprocess: str = Field(
        "auto", 
        pattern="^(auto|on|off)$",
        description="Preprocess page images when enhancement should improve OCR: auto/on/off"
    )
    ocr_preprocess_save: bool = Field(
        False,
        description="Save preprocessed PDF for debugging"
    )
    ocr_preprocess_workers: Optional[int] = Field(None, ge=1, le=16)
    ocr_backend: str = Field("auto", pattern="^(auto|docling|deepseek|tesseract)$")
    ocr_merge_mode: str = Field("best", pattern="^(best|merge|deepseek|docling)$")
    deepseek_ocr_concurrency: Optional[int] = Field(None, ge=1, le=8)
    language: Optional[str] = Field(
        None, description="OCR languages, e.g. rus+eng"
    )
    preserve_layout: bool = True
    tables_mode: str = Field("detect", pattern="^(detect|grid|flow)$")
    tables_max: Optional[int] = None  # None = без лимита
    images: str = Field("embed", pattern="^(embed|extract|drop)$")
    md_images: bool = True
    images_max: Optional[int] = None  # None = без лимита, извлекаем все
    formulas: str = Field("auto", pattern="^(auto|math_ocr|image)$")
    math_ocr_provider: str = Field(
        "off", pattern="^(auto|mathpix|off|local_im2latex)$"
    )
    formulas_max_pages: Optional[int] = Field(None, ge=1)
    max_pages: Optional[int] = None
    timeout_ms: Optional[int] = None
    dpi: Optional[int] = None
    password: Optional[str] = None
    return_docx: bool = True
    return_docling_md: bool = True  # Docling по умолчанию — лучшее качество
    docx_engine: str = Field("auto", pattern="^(auto|layout|semantic|python-docx)$")
    target_language: Optional[str] = Field(
        None, description="Translate recognized Markdown/text to this language"
    )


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


def _page_image_coverage(page: Any) -> float:
    page_area = float(page.rect.width * page.rect.height)
    if page_area <= 0:
        return 0.0

    try:
        page_dict = page.get_text("dict")
    except Exception:
        return 0.0

    image_area = 0.0
    for block in page_dict.get("blocks", []):
        if block.get("type") != 1:
            continue
        bbox = block.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x0, y0, x1, y1 = bbox
        width = max(0.0, float(x1) - float(x0))
        height = max(0.0, float(y1) - float(y0))
        image_area += width * height

    return min(1.0, image_area / page_area)


@dataclass(frozen=True)
class PdfOcrDecision:
    needs_ocr: bool
    needs_preprocess: bool
    reason: str
    metrics: Dict[str, float]


def _safe_ratio(value: float, total: float) -> float:
    return value / total if total else 0.0


def _page_text_layer_stats(page: Any) -> Dict[str, float]:
    text = (page.get_text("text") or "").strip()
    chars = len(text)
    spaces = text.count(" ")
    words = len(re.findall(r"[A-Za-zА-Яа-яЁё0-9]{2,}", text))
    letters = len(re.findall(r"[A-Za-zА-Яа-яЁё]", text))

    try:
        page_dict = page.get_text("dict")
    except Exception:
        page_dict = {"blocks": []}

    text_blocks = 0
    image_blocks = 0
    tiny_image_blocks = 0
    for block in page_dict.get("blocks", []):
        block_type = block.get("type")
        if block_type == 0:
            text_blocks += 1
        elif block_type == 1:
            image_blocks += 1
            width = float(block.get("width") or 0)
            height = float(block.get("height") or 0)
            if 0 < width <= 8 and 0 < height <= 8:
                tiny_image_blocks += 1

    return {
        "chars": float(chars),
        "words": float(words),
        "letters": float(letters),
        "space_ratio": _safe_ratio(float(spaces), float(chars)),
        "text_blocks": float(text_blocks),
        "image_blocks": float(image_blocks),
        "tiny_image_blocks": float(tiny_image_blocks),
        "text_blocks_per_word": _safe_ratio(float(text_blocks), float(words)),
        "image_coverage": _page_image_coverage(page),
    }


def _looks_like_broken_text_layer(stats: Dict[str, float]) -> bool:
    """
    Detect PDFs where native text exists but is fragmented/glued enough that OCR
    or vision extraction usually produces better Markdown/DOCX.
    """
    if stats["chars"] < 300 or stats["words"] < 40:
        return False

    fragmented_text = (
        stats["text_blocks"] >= 35
        and stats["text_blocks_per_word"] >= 0.55
    )
    suspicious_spacing = stats["space_ratio"] < 0.16
    glyph_image_noise = (
        stats["image_blocks"] >= 20
        and stats["tiny_image_blocks"] >= 15
    )

    return fragmented_text and suspicious_spacing and glyph_image_noise


def _pdf_ocr_decision(
    pdf_bytes: bytes, password: Optional[str] = None
) -> PdfOcrDecision:
    try:
        import fitz  # type: ignore
    except Exception:
        return PdfOcrDecision(
            needs_ocr=True,
            needs_preprocess=True,
            reason="pymupdf_unavailable",
            metrics={},
        )

    doc = None
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if doc.is_encrypted:
            if not password:
                return PdfOcrDecision(
                    needs_ocr=True,
                    needs_preprocess=False,
                    reason="encrypted_without_password",
                    metrics={},
                )
            if not doc.authenticate(password):
                return PdfOcrDecision(
                    needs_ocr=True,
                    needs_preprocess=False,
                    reason="encrypted_wrong_password",
                    metrics={},
                )

        pages_to_check = doc.page_count
        if pages_to_check <= 0:
            return PdfOcrDecision(
                needs_ocr=False,
                needs_preprocess=False,
                reason="empty_pdf",
                metrics={},
            )

        page_stats = [_page_text_layer_stats(doc[i]) for i in range(pages_to_check)]

        def avg(name: str) -> float:
            return sum(stats[name] for stats in page_stats) / pages_to_check

        image_dominant_pages = sum(
            1 for stats in page_stats if stats["image_coverage"] >= 0.65
        )
        sparse_text_pages = sum(1 for stats in page_stats if stats["chars"] < 100)
        broken_text_pages = sum(
            1 for stats in page_stats if _looks_like_broken_text_layer(stats)
        )

        metrics = {
            "pages_checked": float(pages_to_check),
            "avg_chars": avg("chars"),
            "avg_words": avg("words"),
            "avg_space_ratio": avg("space_ratio"),
            "avg_text_blocks": avg("text_blocks"),
            "avg_image_blocks": avg("image_blocks"),
            "avg_tiny_image_blocks": avg("tiny_image_blocks"),
            "avg_text_blocks_per_word": avg("text_blocks_per_word"),
            "avg_image_coverage": avg("image_coverage"),
            "image_dominant_pages": float(image_dominant_pages),
            "sparse_text_pages": float(sparse_text_pages),
            "broken_text_pages": float(broken_text_pages),
        }

        majority_threshold = pages_to_check // 2 + 1
        if image_dominant_pages >= majority_threshold:
            return PdfOcrDecision(
                needs_ocr=True,
                needs_preprocess=True,
                reason="image_dominant_scan",
                metrics=metrics,
            )

        if sparse_text_pages >= majority_threshold or metrics["avg_chars"] < 100:
            return PdfOcrDecision(
                needs_ocr=True,
                needs_preprocess=True,
                reason="sparse_text_layer",
                metrics=metrics,
            )

        if broken_text_pages >= majority_threshold:
            return PdfOcrDecision(
                needs_ocr=True,
                needs_preprocess=False,
                reason="broken_text_layer",
                metrics=metrics,
            )

        if image_dominant_pages or sparse_text_pages or broken_text_pages:
            return PdfOcrDecision(
                needs_ocr=True,
                needs_preprocess=False,
                reason="mixed_content",
                metrics=metrics,
            )

        return PdfOcrDecision(
            needs_ocr=False,
            needs_preprocess=False,
            reason="native_text_ok",
            metrics=metrics,
        )
    except Exception:
        return PdfOcrDecision(
            needs_ocr=True,
            needs_preprocess=True,
            reason="analysis_failed",
            metrics={},
        )
    finally:
        if doc:
            doc.close()


def _pdf_has_embedded_visual_content(
    pdf_bytes: bytes,
    password: Optional[str] = None,
    max_pages: Optional[int] = None,
) -> bool:
    """
    Detect non-scan embedded images/figures. Full-page raster scans are ignored:
    they need OCR, but usually work better with plain `Free OCR`.
    """
    try:
        import fitz  # type: ignore
    except Exception:
        return False

    doc = None
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if doc.is_encrypted:
            if not password:
                return False
            if not doc.authenticate(password):
                return False

        pages_to_check = min(doc.page_count, max_pages or doc.page_count)
        for i in range(pages_to_check):
            page = doc[i]
            if page.get_drawings():
                return True
            page_area = float(page.rect.width * page.rect.height)
            if page_area <= 0:
                continue
            try:
                page_dict = page.get_text("dict")
            except Exception:
                continue

            total_image_ratio = 0.0
            has_content_image = False
            for block in page_dict.get("blocks", []):
                if block.get("type") != 1:
                    continue
                bbox = block.get("bbox")
                if not bbox or len(bbox) != 4:
                    continue
                x0, y0, x1, y1 = bbox
                area = max(0.0, float(x1) - float(x0)) * max(
                    0.0, float(y1) - float(y0)
                )
                ratio = area / page_area
                total_image_ratio += ratio
                if 0 < ratio <= 0.65:
                    has_content_image = True

            if has_content_image and total_image_ratio < 0.75:
                return True

        return False
    except Exception:
        return False
    finally:
        if doc:
            doc.close()


def _pdf_needs_ocr(pdf_bytes: bytes, password: Optional[str] = None) -> bool:
    """
    Определяет, нужен ли OCR для PDF.

    OCR нужен не только для сканов без текста, но и для PDF с плохим
    текстовым слоем: текст есть, но он фрагментирован, слова склеиваются,
    а страница содержит много служебных glyph-image блоков.
    """
    return _pdf_ocr_decision(pdf_bytes, password).needs_ocr


def _pdf_needs_preprocess(
    pdf_bytes: bytes, password: Optional[str] = None
) -> bool:
    """
    Определяет, нужна ли image preprocessing стадия перед OCR.

    Это отдельное решение: плохой текстовый слой требует OCR/vision, но не
    всегда требует рендеринга в preprocessed PDF. Для чистых цифровых страниц
    preprocessing может только ухудшить картинку, а для сканов обычно полезен.
    """
    return _pdf_ocr_decision(pdf_bytes, password).needs_preprocess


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


def _translation_backend_health() -> Dict[str, Any]:
    base_url = str(settings.translation_base_url or "").rstrip("/")
    result: Dict[str, Any] = {
        "configured": bool(base_url),
        "ok": False,
        "base_url": base_url or None,
        "transport_secure": base_url.startswith("https://"),
        "model": settings.translation_model,
        "model_available": False,
        "chunk_chars": settings.translation_chunk_chars,
        "concurrency": settings.translation_concurrency,
        "max_tokens": settings.translation_max_tokens,
    }
    if not base_url:
        return result

    headers: Dict[str, str] = {}
    if settings.translation_api_key:
        headers["Authorization"] = f"Bearer {settings.translation_api_key}"
    started_at = time.monotonic()
    try:
        response = requests.get(
            f"{base_url}/models",
            headers=headers,
            timeout=min(5.0, max(1.0, settings.translation_timeout_ms / 1000.0)),
        )
        result["status_code"] = response.status_code
        result["latency_ms"] = round((time.monotonic() - started_at) * 1000)
        if response.ok:
            payload = response.json()
            model_ids = {
                str(item.get("id"))
                for item in payload.get("data", [])
                if isinstance(item, dict) and item.get("id")
            }
            result["model_available"] = settings.translation_model in model_ids
            result["ok"] = (
                result["model_available"] and result["transport_secure"]
            )
            if result["model_available"] and not result["transport_secure"]:
                result["warning"] = "insecure_transport"
    except Exception as exc:  # noqa: BLE001
        result["latency_ms"] = round((time.monotonic() - started_at) * 1000)
        result["error"] = type(exc).__name__
    return result


async def health() -> dict:
    """
    Проверка зависимостей: Tesseract, Mathpix конфиг.
    """
    tesseract_ok = True
    tesseract_version = None
    mathpix_ok = bool(settings.mathpix_app_id and settings.mathpix_app_key)
    translation_health = await run_in_threadpool(_translation_backend_health)

    try:
        import pytesseract  # type: ignore

        tesseract_version = str(pytesseract.get_tesseract_version())
    except Exception:  # noqa: BLE001
        tesseract_ok = False

    translation_ok = (
        not translation_health["configured"] or translation_health["ok"]
    )
    return {
        "status": "ok" if tesseract_ok and translation_ok else "warn",
        "version": "0.1.0",
        "deps": {
            "tesseract": {"ok": tesseract_ok, "version": tesseract_version},
            "mathpix": {"configured": mathpix_ok},
            "deepseek_ocr": {
                "configured": bool(settings.deepseek_ocr_url),
                "url": (
                    str(settings.deepseek_ocr_url)
                    if settings.deepseek_ocr_url
                    else None
                ),
                "concurrency": settings.deepseek_ocr_concurrency,
            },
            "preprocessing": {
                "workers": settings.ocr_preprocess_workers,
            },
            "docling": {
                "use_gpu": settings.docling_use_gpu,
            },
            "translation": translation_health,
        },
    }


async def convert_pdf_to_docx(
    source: str, 
    options: Dict[str, Any] | None = None,
    progress_callback: Optional[ProgressCallback] = None,
) -> dict:
    """
    Конвертация PDF в DOCX с поддержкой base64 и URL источников.
    Включает OCR, извлечение таблиц, изображений и математических формул.
    
    """
    try:
        opts = ConvertOptions.model_validate(options or {})
    except ValidationError as exc:
        return {
            "error": "VALIDATION",
            "details": exc.errors(),
        }

    progress: List[Dict[str, Any]] = []

    def emit_progress(
        stage: str,
        detail: Optional[str] = None,
        *,
        percent: Optional[float] = None,
        message: Optional[str] = None,
        current: Optional[int] = None,
        total: Optional[int] = None,
    ) -> None:
        event: Dict[str, Any] = {"stage": stage, "ts": time.time()}
        if detail is not None:
            event["detail"] = detail
        if percent is not None:
            event["percent"] = max(0.0, min(100.0, float(percent)))
        if message is not None:
            event["message"] = message
        if current is not None:
            event["current"] = current
        if total is not None:
            event["total"] = total
        progress.append(event)
        if progress_callback:
            progress_callback(dict(event))

    async def report(progress_value: float, message: str) -> None:
        emit_progress(
            "progress",
            percent=progress_value,
            message=message,
        )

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
    original_pdf_bytes = pdf_bytes
    ocr_pdf_bytes = pdf_bytes

    def mark(stage: str, detail: Optional[str] = None) -> None:
        emit_progress(stage, detail)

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
    deepseek_md: Optional[str] = None
    deepseek_attempted = False
    deepseek_expected_pages: Optional[int] = None
    deepseek_quality = None
    images: Optional[List[Tuple[bytes, str]]] = None
    tables_data: Optional[List[List[List[str]]]] = None
    native_blocks: Optional[List[NativeTextBlock]] = None
    translation_sources: dict[str, NativeTextBlock] = {}
    target_language = (opts.target_language or "").strip()
    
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

    needs_semantic_markdown = (
        opts.return_docling_md
        or bool(target_language)
        or (
            opts.return_docx
            and (
                needs_ocr
                or opts.ocr_force
                or opts.docx_engine in ("semantic", "python-docx")
            )
        )
    )

    if (
        original_pdf_bytes
        and opts.return_docx
        and opts.preserve_layout
        and opts.docx_engine in ("auto", "layout")
        and (not (needs_ocr or opts.ocr_force) or opts.ocr_backend in ("auto", "tesseract"))
    ):
        mark("native_layout", "start")
        ocr_quality = {}
        try:
            native_blocks = await run_in_threadpool(
                extract_native_text_blocks,
                original_pdf_bytes,
                opts.password,
                opts.max_pages,
                ocr=needs_ocr,
                force_ocr=opts.ocr_force,
                language=opts.language or settings.ocr_default_language,
                dpi=opts.dpi or 200,
                ocr_quality=ocr_quality if opts.ocr_backend == "auto" else None,
            )
        except Exception as exc_native:  # noqa: BLE001
            native_blocks = None
            mark("native_layout", f"failed: {exc_native}")
        if native_blocks:
            for page, quality in ocr_quality.items():
                mark("ocr_quality", f"page={page} {quality}")

            def _consensus_progress(event: Dict[str, Any]) -> None:
                emit_progress(
                    "ocr_consensus", f"page={event['page']} {event['detail']}",
                    message=f"Сверка распознавания: {event['current']}/{event['total']}",
                    current=event["current"], total=event["total"],
                )

            if opts.math_ocr_provider == "off" or opts.formulas == "image":
                native_blocks = [replace(block, kind="text", math_latex=None) if block.kind == "math" else block
                                 for block in native_blocks]

            native_blocks = await run_in_threadpool(
                repair_low_quality_pages, native_blocks, ocr_quality, original_pdf_bytes,
                password=opts.password,
                language=opts.language or settings.ocr_default_language,
                progress_callback=_consensus_progress,
            )
            if not target_language:
                def _editable_ocr_blocks() -> List[NativeTextBlock]:
                    editable_blocks = []
                    for block in native_blocks:
                        if block.background_color is not None:
                            try:
                                _fit_native_block(block)
                            except DocxBuildError:
                                mark("native_layout", f"block={block.block_id} OCR region retained as image: text does not fit")
                                continue
                        editable_blocks.append(block)
                    return editable_blocks

                native_blocks = await run_in_threadpool(_editable_ocr_blocks)

            if opts.formulas != "image" and opts.math_ocr_provider == "auto" and settings.deepseek_ocr_url:
                def _formula_progress(event: Dict[str, Any]) -> None:
                    message = "Проверка формул" if event.get("phase") == "verify" else "Распознавание формул"
                    emit_progress("formulas", f"pages={event['current']}/{event['total']} page={event['page']} equations={event['equations']}",
                                  percent=25 + event['current'] / event['total'],
                                  message=f"{message}: {event['current']}/{event['total']}",
                                  current=event['current'], total=event['total'])

                native_blocks = await run_in_threadpool(
                    restore_formula_layout, native_blocks, original_pdf_bytes, settings.deepseek_ocr_url,
                    password=opts.password, timeout_ms=settings.translation_timeout_ms,
                    progress_callback=_formula_progress,
                    verification_config=TranslationConfig(
                        base_url=settings.translation_base_url, api_key=settings.translation_api_key,
                        model=settings.translation_model, timeout_ms=settings.translation_timeout_ms,
                        chunk_chars=settings.translation_chunk_chars, concurrency=settings.translation_concurrency,
                        max_tokens=settings.translation_max_tokens,
                    ) if settings.translation_base_url else None,
                )
            docling_md = native_blocks_to_markdown(native_blocks)
            mark("native_layout", f"blocks={len(native_blocks)}")
        else:
            if needs_ocr or opts.ocr_force:
                native_blocks = None
            mark("native_layout", "empty")

    # Предобработка улучшает OCR для сканов/плохих изображений, но не нужна
    # каждому документу, которому нужен OCR из-за плохого текстового слоя.
    needs_preprocess = False
    if opts.ocr_preprocess == "on":
        needs_preprocess = True
    elif opts.ocr_preprocess == "auto" and pdf_bytes and needs_ocr:
        needs_preprocess = await run_in_threadpool(
            _pdf_needs_preprocess, pdf_bytes, opts.password
        )
        mark("detect_preprocess", f"needs_preprocess={needs_preprocess}")

    do_preprocess = opts.ocr_preprocess == "on" or (needs_ocr and needs_preprocess)
    preprocessed_pdf_b64: Optional[str] = None
    if pdf_bytes and do_preprocess and not native_blocks:
        mark("preprocess", "start")
        await report(27, "🖼️ Предобработка изображений...")
        try:
            def _preprocess_progress(event: Dict[str, Any]) -> None:
                current = event.get("current")
                total = event.get("total")
                percent = None
                message = "Предобработка изображений..."
                detail = event.get("detail")
                if isinstance(current, int) and isinstance(total, int) and total > 0:
                    percent = 27 + (current / total) * 2
                    message = f"Предобработка: страницы {current}/{total}"
                    detail = detail or f"pages={current}/{total}"
                emit_progress(
                    "preprocess",
                    str(detail) if detail is not None else None,
                    percent=percent,
                    message=message,
                    current=current if isinstance(current, int) else None,
                    total=total if isinstance(total, int) else None,
                )

            ocr_pdf_bytes = await run_in_threadpool(
                preprocess_pdf_for_ocr,
                original_pdf_bytes,
                dpi=max(opts.dpi or 200, 350),  # Минимум 350 для OCR
                enhance_contrast=None,  # Auto — анализ каждой страницы
                enhance_sharpness=3,
                denoise=True,
                binarize=None,  # Auto — решение по методу Отсу
                auto_mode=True,  # Автоматический подбор параметров
                password=opts.password,
                workers=opts.ocr_preprocess_workers or settings.ocr_preprocess_workers,
                progress_callback=_preprocess_progress,
            )
            mark("preprocess", "done")
            await report(29, "✅ Предобработка завершена")
            # Сохраняем для отладки если запрошено
            if opts.ocr_preprocess_save:
                preprocessed_pdf_b64 = base64.b64encode(ocr_pdf_bytes).decode("utf-8")
        except Exception as exc_preprocess:
            # Предобработка не критична — продолжаем с оригиналом
            mark("preprocess", f"failed: {exc_preprocess}")
            ocr_pdf_bytes = original_pdf_bytes
            await report(29, "⚠️ Предобработка пропущена")
    
    if (
        ocr_pdf_bytes
        and needs_ocr
        and needs_semantic_markdown
        and not native_blocks
        and opts.ocr_backend in ("auto", "deepseek")
        and settings.deepseek_ocr_url
    ):
        deepseek_attempted = True
        mark("deepseek_ocr", "start")
        await report(30, "🔎 DeepSeek OCR: распознавание документа...")
        try:
            deepseek_max_pages = min(
                opts.max_pages or settings.deepseek_ocr_max_pages,
                settings.deepseek_ocr_max_pages,
            )
            deepseek_expected_pages = (
                min(page_count, deepseek_max_pages)
                if page_count is not None
                else deepseek_max_pages
            )
            deepseek_prompt, deepseek_prompt_mode = await run_in_threadpool(
                deepseek_ocr_prompt_for_pdf,
                original_pdf_bytes,
                opts.password,
                deepseek_max_pages,
            )
            mark("deepseek_prompt", f"mode={deepseek_prompt_mode}")

            def _deepseek_progress(event: Dict[str, Any]) -> None:
                current = event.get("current")
                total = event.get("total")
                percent = None
                message = "DeepSeek OCR: распознавание документа..."
                detail = event.get("detail")
                if isinstance(current, int) and isinstance(total, int) and total > 0:
                    percent = 30 + (current / total) * 25
                    message = f"DeepSeek OCR: страницы {current}/{total}"
                    detail = detail or f"pages={current}/{total}"
                emit_progress(
                    "deepseek_ocr",
                    str(detail) if detail is not None else None,
                    percent=percent,
                    message=message,
                    current=current if isinstance(current, int) else None,
                    total=total if isinstance(total, int) else None,
                )

            deepseek_md = await run_in_threadpool(
                ocr_pdf_with_deepseek,
                ocr_pdf_bytes,
                endpoint_url=str(settings.deepseek_ocr_url),
                prompt=deepseek_prompt,
                dpi=max(
                    opts.dpi or settings.deepseek_ocr_dpi,
                    settings.deepseek_ocr_dpi,
                ),
                max_pages=deepseek_max_pages,
                batch_pages=settings.deepseek_ocr_batch_pages,
                timeout_ms=opts.timeout_ms or settings.deepseek_ocr_timeout_ms,
                password=opts.password,
                progress_callback=_deepseek_progress,
                concurrency=(
                    opts.deepseek_ocr_concurrency
                    or settings.deepseek_ocr_concurrency
                ),
            )
            mark("deepseek_ocr", "done" if deepseek_md else "empty")
            await report(55, "✅ DeepSeek OCR: готово")
            if opts.ocr_backend == "deepseek" and not deepseek_md:
                return {"error": "CONVERSION", "details": "DeepSeek OCR returned empty text"}
        except Exception as exc_deepseek:  # noqa: BLE001
            mark("deepseek_ocr", f"failed: {exc_deepseek}")
            await report(55, "⚠️ DeepSeek OCR: fallback")
            if opts.ocr_backend == "deepseek":
                return {"error": "CONVERSION", "details": str(exc_deepseek)}

    skip_docling = False
    if (
        opts.ocr_backend == "auto"
        and opts.ocr_merge_mode == "best"
        and deepseek_attempted
    ):
        deepseek_quality = markdown_acceptance(
            deepseek_md,
            min_score=settings.deepseek_skip_docling_min_score,
            expected_pages=deepseek_expected_pages,
        )
        mark(
            "deepseek_quality",
            (
                f"accepted={deepseek_quality.accepted} "
                f"score={deepseek_quality.score} "
                f"reason={deepseek_quality.reason}"
            ),
        )
        deepseek_structure_score = markdown_structure_score(deepseek_md)
        skip_docling = (
            deepseek_quality.accepted
            and deepseek_structure_score >= DEEPSEEK_STRUCTURED_SKIP_MIN_SCORE
            and not opts.preserve_layout
            and not opts.return_docx
            and opts.images == "drop"
        )
        mark(
            "deepseek_structure",
            (
                f"score={deepseek_structure_score} "
                f"threshold={DEEPSEEK_STRUCTURED_SKIP_MIN_SCORE} "
                f"skip_docling={skip_docling}"
            ),
        )
        if skip_docling:
            mark(
                "docling",
                (
                    "skipped: deepseek markdown is accepted and structured "
                    f"quality={deepseek_quality.score} "
                    f"structure={deepseek_structure_score}"
                ),
            )

    # Docling — основной конвертер для текстовых PDF и второй кандидат после DeepSeek.
    if (
        ocr_pdf_bytes
        and needs_semantic_markdown
        and opts.ocr_backend in ("auto", "docling")
        and not skip_docling
        and not native_blocks
    ):
        mark("docling", "start")
        docling_start_percent = 56 if deepseek_attempted else 30
        docling_done_percent = 70 if deepseek_attempted else 60
        docling_message = (
            "🔄 Docling: анализ структуры документа..."
            if deepseek_attempted and needs_ocr
            else "🔄 Docling: парсинг документа..."
        )
        await report(docling_start_percent, docling_message)
        # Преобразуем формат языков: "rus+eng" → ["ru", "en"]
        lang_str = opts.language or settings.ocr_default_language
        ocr_langs = _convert_lang_codes(lang_str)
        docling_force_ocr = opts.ocr_force or needs_ocr
        if needs_ocr and not opts.ocr_force:
            decision = await run_in_threadpool(
                _pdf_ocr_decision, original_pdf_bytes, opts.password
            )
            docling_force_ocr = decision.reason != "mixed_content"
        # Docling с настройками качества OCR
        docling_md = await run_in_threadpool(
            parse_with_docling,
            original_pdf_bytes,
            include_images=True,
            ocr_languages=ocr_langs,
            force_ocr=docling_force_ocr,
            high_quality=(opts.ocr_quality == "high"),
            use_gpu=settings.docling_use_gpu,
        )
        mark("docling", "done" if docling_md else "failed")
        await report(
            docling_done_percent,
            "✅ Docling: готово" if docling_md else "⚠️ Docling: не удалось",
        )

    if (deepseek_md or docling_md) and not native_blocks:
        choice = choose_markdown(
            deepseek_md=deepseek_md,
            docling_md=docling_md,
            mode=opts.ocr_merge_mode,
        )
        docling_md = choice.markdown
        mark(
            "select_markdown",
            f"source={choice.source} deepseek={choice.scores['deepseek']} docling={choice.scores['docling']}",
        )
        cleaned_docling_md = strip_synthetic_page_headings(docling_md)
        if cleaned_docling_md != docling_md:
            docling_md = cleaned_docling_md
            mark("cleanup_markdown", "stripped synthetic page headings")
    
    # Fallback на Tesseract/Paddle OCR если Docling не сработал и нужен OCR
    if ocr_pdf_bytes and needs_ocr and not docling_md and opts.ocr_backend in ("auto", "tesseract"):
        mark("ocr", "start")
        await report(65, "🔤 Fallback OCR: Tesseract...")
        lang = opts.language or settings.ocr_default_language
        dpi = opts.dpi or 200
        paddle_langs = _convert_lang_codes(lang)
        paddle_lang = "ru" if "ru" in paddle_langs else paddle_langs[0]
        try:
            ocr_text = await run_in_threadpool(
                ocr_pdf_with_tesseract, ocr_pdf_bytes, lang=lang, dpi=dpi
            )
        except Exception as exc_tess:  # noqa: BLE001
            # fallback на PaddleOCR
            await report(70, "🔤 Fallback OCR: PaddleOCR...")
            try:
                ocr_text = await run_in_threadpool(
                    ocr_pdf_with_paddle, ocr_pdf_bytes, lang=paddle_lang, dpi=dpi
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

    if target_language and (native_blocks or docling_md or ocr_text):
        if not settings.translation_base_url:
            return {
                "error": "CONFIG",
                "details": "PDFDOCX_TRANSLATION_BASE_URL is required for translation",
            }
        mark("translate", f"start target_language={target_language}")
        await report(76, f"🌐 Перевод документа: {target_language}...")

        def _translation_progress(event: Dict[str, Any]) -> None:
            current = event.get("current")
            total = event.get("total")
            percent = None
            message = f"Перевод документа: {target_language}..."
            detail = event.get("detail")
            if isinstance(current, int) and isinstance(total, int) and total > 0:
                percent = 76 + (current / total) * 8
                message = f"Перевод: части {current}/{total}"
                detail = detail or f"chunks={current}/{total}"
            emit_progress(
                "translate",
                str(detail) if detail is not None else None,
                percent=percent,
                message=message,
                current=current if isinstance(current, int) else None,
                total=total if isinstance(total, int) else None,
            )

        translation_config = TranslationConfig(
            base_url=settings.translation_base_url,
            api_key=settings.translation_api_key,
            model=settings.translation_model,
            timeout_ms=settings.translation_timeout_ms,
            chunk_chars=settings.translation_chunk_chars,
            concurrency=settings.translation_concurrency,
            max_tokens=settings.translation_max_tokens,
        )
        try:
            if native_blocks:
                translations = await run_in_threadpool(
                    translate_text_blocks,
                    [
                        TextBlockForTranslation(
                            block_id=block.block_id,
                            text=block.text,
                        )
                        for block in native_blocks if block.kind not in ("math", "code")
                    ],
                    target_language,
                    translation_config,
                    _translation_progress,
                )
                translation_sources = {block.block_id: block for block in native_blocks if block.kind not in ("math", "code")}
                native_blocks = apply_block_translations(native_blocks, translations)
                docling_md = strip_synthetic_page_headings(
                    native_blocks_to_markdown(native_blocks)
                )
            elif docling_md:
                docling_md = await run_in_threadpool(
                    translate_markdown,
                    docling_md,
                    target_language,
                    translation_config,
                    _translation_progress,
                )
            elif ocr_text:
                source_markdown = "\n\n".join(
                    text.strip() for text in ocr_text if text.strip()
                )
                translated_md = await run_in_threadpool(
                    translate_markdown,
                    source_markdown,
                    target_language,
                    translation_config,
                    _translation_progress,
                )
                docling_md = strip_synthetic_page_headings(translated_md)
                ocr_text = None
        except Exception as exc_translate:  # noqa: BLE001
            return {"error": "CONVERSION", "details": f"Translation failed: {exc_translate}"}
        mark("translate", "done")
        await report(84, "✅ Перевод завершён")

    if (
        docling_md
        and opts.images == "embed"
        and "data:image/" not in docling_md
        and _pdf_has_embedded_visual_content(
            original_pdf_bytes, opts.password, opts.max_pages
        )
    ):
        images = await run_in_threadpool(
            extract_images,
            original_pdf_bytes,
            max_images=opts.images_max if opts.images_max is not None else 10000,
        )
        for image_bytes, label in images:
            encoded = base64.b64encode(image_bytes).decode("ascii")
            docling_md += f"\n\n![{label}](data:image/png;base64,{encoded})"

    # Демонстрационный вызов Mathpix (позже будет применяться к
    # выделенным областям формул).
    if (
        original_pdf_bytes
        and opts.formulas in ("auto", "math_ocr")
        and opts.math_ocr_provider == "mathpix"
    ):
        mark("math_ocr", "start")
        await report(78, "🧮 Распознавание формул (Mathpix)...")
        try:
            def _mathpix_pages_task(
                data: bytes, p_dpi: int, p_timeout: Optional[int]
            ) -> Dict[str, Any]:
                try:
                    import fitz  # type: ignore
                    with fitz.open(stream=data, filetype="pdf") as doc:
                        pages_limit = min(
                            doc.page_count,
                            opts.formulas_max_pages or settings.mathpix_max_pages,
                        )
                        page_results: List[Dict[str, Any]] = []
                        latex_parts: List[str] = []
                        text_parts: List[str] = []
                        for page_index in range(pages_limit):
                            page = doc[page_index]
                            pix = page.get_pixmap(dpi=p_dpi)
                            img_bytes = pix.tobytes("png")
                            page_result = mathpix_ocr(img_bytes, timeout_ms=p_timeout)
                            page_results.append(
                                {
                                    "page": page_index + 1,
                                    "latex_simplified": page_result.get("latex_simplified"),
                                    "latex_styled": page_result.get("latex_styled"),
                                    "text": page_result.get("text"),
                                    "error": page_result.get("error"),
                                }
                            )
                            latex = page_result.get("latex_simplified")
                            if latex:
                                latex_parts.append(str(latex))
                            text = page_result.get("text")
                            if text:
                                text_parts.append(str(text))
                        return {
                            "pages": page_results,
                            "latex_simplified": "\n\n".join(latex_parts) or None,
                            "text": "\n\n".join(text_parts) or None,
                        }
                except Exception as exc:
                    raise RuntimeError(
                        f"Mathpix failed: {exc}"
                    ) from exc
                return {}

            mathpix_raw = await run_in_threadpool(
                _mathpix_pages_task,
                ocr_pdf_bytes if needs_ocr else original_pdf_bytes,
                max(opts.dpi or 200, 220),
                opts.timeout_ms or settings.mathpix_timeout_ms
            )

            if mathpix_raw:
                # Сохраняем только ключевые поля для ответа
                mathpix_result = {
                    "latex_simplified": mathpix_raw.get("latex_simplified"),
                    "latex_styled": mathpix_raw.get("latex_styled"),
                    "text": mathpix_raw.get("text"),
                    "pages": mathpix_raw.get("pages"),
                    "error": mathpix_raw.get("error"),
                }
        except MathpixConfigError as exc_cfg:
            mathpix_result = {"error": "CONFIG", "details": str(exc_cfg)}
        except Exception as exc_mathpix:  # noqa: BLE001
            mathpix_result = {"error": "MATHPIX", "details": str(exc_mathpix)}
        mark("math_ocr", "done")
        await report(82, "✅ Формулы обработаны")

    if original_pdf_bytes:
        mark("analyze_layout", "start")
        await report(85, "📊 Анализ структуры документа...")
        # Docling уже запущен выше, не дублируем
        
        # Извлекаем изображения только если не используем Docling
        # (Docling встраивает изображения в markdown)
        if opts.images == "embed" and not docling_md:
            # Без лимита если не указан явно
            max_img = opts.images_max if opts.images_max is not None else 10000
            images = await run_in_threadpool(
                extract_images, original_pdf_bytes, max_images=max_img
            )

        # Таблицы извлекаем только если не используем Docling
        # (Docling сам обрабатывает таблицы)
        if not docling_md:
            max_tbl = opts.tables_max if opts.tables_max is not None else 1000
            tables_data = await run_in_threadpool(
                extract_tables,
                original_pdf_bytes,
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
        docx_engine = opts.docx_engine
        if target_language and docx_engine == "layout" and native_blocks is None:
            return {"error": "CONVERSION", "details": "Translated layout requires positioned text blocks"}
        if docx_engine == "auto" and (
            needs_ocr or opts.ocr_force or target_language
        ):
            docx_engine = "semantic"
        if native_blocks is not None and opts.docx_engine == "auto":
            docx_engine = "auto"
        fit_retries: dict[str, int] = {}
        while True:
            try:
                response_docx = await run_in_threadpool(
                    build_docx_base64,
                    ocr_text,
                    docling_md=docling_md,  # Docling включён по умолчанию
                    images=images if opts.images == "embed" and not docling_md else None,
                    math_latex=(
                        mathpix_result.get("latex_simplified")
                        if isinstance(mathpix_result, dict) else None
                    ),
                    tables=tables_data,
                    pdf_bytes=original_pdf_bytes,
                    password=opts.password,
                    engine=docx_engine,
                    layout_blocks=native_blocks,
                )
                break
            except DocxBuildError as exc:
                match = re.fullmatch(r"Translated text does not fit its page block: (.+)", str(exc))
                source = translation_sources.get(match[1]) if match else None
                if source is None or fit_retries.get(source.block_id, 0) >= 3:
                    raise
                fit_retries[source.block_id] = fit_retries.get(source.block_id, 0) + 1
                await report(90, f"Повторный перевод блока {source.block_id}: {fit_retries[source.block_id]}/3")
                translations = await run_in_threadpool(
                    translate_text_blocks,
                    [TextBlockForTranslation(source.block_id, source.text)],
                    target_language,
                    translation_config,
                )
                native_blocks = apply_block_translations(native_blocks, translations)
                docling_md = strip_synthetic_page_headings(native_blocks_to_markdown(native_blocks))
        await report(100, "✅ Конвертация завершена!")

    if opts.return_docling_md and docling_md:
        docling_md = markdown_to_plain_text(docling_md, include_images=opts.md_images)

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
    import uvicorn

    from pdf_docx_mcp.service import app

    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
