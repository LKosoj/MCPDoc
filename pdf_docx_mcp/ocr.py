from __future__ import annotations

import io
import logging
from typing import List, Optional, Any

import fitz  # type: ignore  # PyMuPDF
import pytesseract  # type: ignore

from pdf_docx_mcp.config import settings


logger = logging.getLogger(__name__)

_paddle_instance: Optional[Any] = None
_paddle_version: Optional[int] = None  # 2 or 3


def _ensure_tesseract_paths() -> None:
    if settings.tesseract_path:
        pytesseract.pytesseract.tesseract_cmd = settings.tesseract_path
    if settings.tessdata_prefix:
        pytesseract.pytesseract.tessdata_prefix = settings.tessdata_prefix


def _get_paddle(lang: str) -> Any:
    """
    Создаёт singleton-экземпляр PaddleOCR с определением версии API.
    Поддерживает PaddleOCR 2.x и 3.x с разными параметрами инициализации.
    """
    global _paddle_instance, _paddle_version

    if _paddle_instance is not None:
        return _paddle_instance

    try:
        from paddleocr import PaddleOCR  # type: ignore
        import paddleocr  # type: ignore

        # Определяем версию по номеру пакета
        version_str = getattr(paddleocr, "__version__", "2.0.0")
        major_version = int(version_str.split(".")[0])
        _paddle_version = major_version

        if major_version >= 3:
            # PaddleOCR 3.x API - требует paddlepaddle
            # Используем минимальные параметры для совместимости
            _paddle_instance = PaddleOCR(
                lang=lang or "en",
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )
        else:
            # PaddleOCR 2.x API
            _paddle_instance = PaddleOCR(
                lang=lang or "en",
                use_angle_cls=True,
                show_log=False,
            )

        return _paddle_instance

    except ImportError as exc:
        raise RuntimeError(
            "PaddleOCR is not installed or paddlepaddle is missing. "
            "Install with: pip install paddleocr paddlepaddle"
        ) from exc
    except Exception as exc:
        # При ошибке инициализации (например, отсутствует paddlepaddle)
        # пробросим исключение выше
        raise RuntimeError(f"Failed to initialize PaddleOCR: {exc}") from exc


def _extract_text_from_paddle_result(result: Any) -> List[str]:
    """
    Извлекает текст из результата PaddleOCR.

    PaddleOCR 2.x формат: [[box, (text, confidence)], ...]
    PaddleOCR 3.x формат: может отличаться, обрабатываем оба варианта.
    """
    lines: List[str] = []

    if result is None:
        return lines

    # PaddleOCR 3.x может возвращать объекты Result с методом print()
    # PaddleOCR 2.x возвращает вложенные списки

    # Проверяем формат 3.x - результат может иметь атрибут 'rec_texts'
    # или быть итератором по Result объектам
    if hasattr(result, "__iter__"):
        for item in result:
            # PaddleOCR 3.x Result object
            if hasattr(item, "rec_texts"):
                # Новый API 3.x
                for text in item.rec_texts:
                    if text:
                        lines.append(str(text))
            elif isinstance(item, (list, tuple)):
                # PaddleOCR 2.x формат: [box, (text, confidence)]
                if item and len(item) >= 2:
                    text_info = item[1]
                    if isinstance(text_info, (list, tuple)) and len(text_info) >= 1:
                        lines.append(str(text_info[0]))
                    elif isinstance(text_info, str):
                        lines.append(text_info)
                # Также обрабатываем вложенный список блоков
                elif item and isinstance(item[0], (list, tuple)):
                    for line in item:
                        if line and len(line) >= 2:
                            text_info = line[1]
                            if isinstance(text_info, (list, tuple)) and len(text_info) >= 1:
                                lines.append(str(text_info[0]))
                            elif isinstance(text_info, str):
                                lines.append(text_info)

    return lines


def ocr_pdf_with_tesseract(
    pdf_bytes: bytes, lang: str, dpi: int = 200
) -> List[str]:
    """OCR PDF с использованием Tesseract."""
    from PIL import Image  # type: ignore

    _ensure_tesseract_paths()
    texts: List[str] = []
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        for page in doc:
            pix = page.get_pixmap(dpi=dpi)
            img_bytes = pix.tobytes("png")
            # Конвертируем PNG bytes в PIL Image для pytesseract
            pil_image = Image.open(io.BytesIO(img_bytes))
            text = pytesseract.image_to_string(pil_image, lang=lang)
            texts.append(text)
    finally:
        doc.close()
    return texts


def ocr_pdf_with_paddle(
    pdf_bytes: bytes, lang: str, dpi: int = 200
) -> List[str]:
    """
    OCR PDF с использованием PaddleOCR.

    Поддерживает обе версии API (2.x и 3.x).
    """
    paddle = _get_paddle(lang)
    texts: List[str] = []
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")

    try:
        for page in doc:
            pix = page.get_pixmap(dpi=dpi)
            img_bytes = pix.tobytes("png")

            try:
                # Пробуем новый API (3.x) - predict()
                if hasattr(paddle, "predict"):
                    result = paddle.predict(img_bytes)
                else:
                    # Старый API (2.x) - ocr()
                    result = paddle.ocr(img_bytes, cls=True)

                # Извлекаем текст из результата
                page_lines = _extract_text_from_paddle_result(result)
                texts.append("\n".join(page_lines))

            except Exception as page_exc:
                logger.warning(f"PaddleOCR failed for page: {page_exc}")
                texts.append("")

    finally:
        doc.close()

    return texts
