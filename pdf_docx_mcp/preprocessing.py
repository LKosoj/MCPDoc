"""
Предобработка изображений PDF для улучшения качества OCR.

Особенно полезно для:
- Сканов документов
- Фотографий документов
- PDF с низким качеством изображений
"""
from __future__ import annotations

import io
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, Tuple
from typing import Any, Callable

import fitz  # type: ignore  # PyMuPDF
import numpy as np  # type: ignore
from PIL import Image, ImageEnhance, ImageFilter  # type: ignore

from pdf_docx_mcp.page_rendering import adaptive_render_dpi

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]


def analyze_image(img: Image.Image) -> dict:
    """
    Анализирует изображение и возвращает рекомендуемые параметры предобработки.
    
    Returns:
        dict с ключами:
        - needs_binarize: bool — нужна ли бинаризация
        - binarize_threshold: int — оптимальный порог (метод Отсу)
        - contrast_factor: float — рекомендуемое усиление контраста
        - is_low_contrast: bool — низкий контраст
        - is_colorful: bool — есть цветные элементы (рисунки)
        - mean_brightness: float — средняя яркость (0-255)
    """
    # Конвертируем в градации серого для анализа яркости
    gray = img.convert("L")
    pixels = np.array(gray)
    
    # Статистика яркости
    mean_brightness = float(np.mean(pixels))
    std_brightness = float(np.std(pixels))
    
    # Определяем контрастность
    is_low_contrast = std_brightness < 50  # Низкий контраст если σ < 50
    
    # Проверяем цветность — есть ли полезные цветные элементы (рисунки/печати),
    # а не просто равномерный оттенок старой бумаги.
    is_colorful = _check_colorfulness(img)
    
    # Метод Отсу для автоматического порога бинаризации
    otsu_threshold = _otsu_threshold(pixels)
    
    # Нужна ли бинаризация?
    # НЕТ если: есть цветные элементы (рисунки испортятся!)
    # ДА если: чёрно-белый документ с низким контрастом или много серых пикселей
    gray_ratio = np.sum((pixels > 50) & (pixels < 200)) / pixels.size
    
    if is_colorful:
        needs_binarize = False  # Сохраняем цветные рисунки!
    else:
        needs_binarize = is_low_contrast or gray_ratio > 0.7
    
    # Рекомендуемый контраст
    if std_brightness < 30:
        contrast_factor = 2.5  # Очень низкий контраст
    elif std_brightness < 50:
        contrast_factor = 2.0  # Низкий контраст
    elif std_brightness < 70:
        contrast_factor = 1.5  # Средний контраст
    else:
        contrast_factor = 1.2  # Хороший контраст
    
    result = {
        "needs_binarize": needs_binarize,
        "binarize_threshold": otsu_threshold,
        "contrast_factor": contrast_factor,
        "is_low_contrast": is_low_contrast,
        "is_colorful": is_colorful,
        "mean_brightness": mean_brightness,
        "std_brightness": std_brightness,
    }
    
    logger.info(f"Image analysis: brightness={mean_brightness:.0f}, std={std_brightness:.0f}, "
                f"colorful={is_colorful}, otsu={otsu_threshold}, needs_binarize={needs_binarize}")
    
    return result


def _colorfulness_metrics(img: Image.Image) -> dict[str, float]:
    if img.mode != "RGB":
        img = img.convert("RGB")

    rgb = np.array(img).astype(float)
    max_rgb = np.max(rgb, axis=2)
    min_rgb = np.min(rgb, axis=2)
    chroma = max_rgb - min_rgb
    safe_max = np.where(max_rgb == 0, 1, max_rgb)
    saturation = (max_rgb - min_rgb) / safe_max
    luminance = (
        0.299 * rgb[:, :, 0]
        + 0.587 * rgb[:, :, 1]
        + 0.114 * rgb[:, :, 2]
    )

    saturated = saturation > 0.2
    # Желтая/бежевая бумага обычно яркая и равномерно насыщенная. Такой цвет
    # не надо сохранять ради OCR: его можно смело убирать бинаризацией.
    meaningful_color = saturated & (chroma > 40) & (luminance < 210)

    return {
        "saturated_ratio": float(np.sum(saturated) / saturation.size),
        "meaningful_color_ratio": float(
            np.sum(meaningful_color) / saturation.size
        ),
    }


def _check_colorfulness(img: Image.Image, threshold: float = 0.05) -> bool:
    """
    Определяет, есть ли в изображении значимые цветные элементы.
    
    Анализирует насыщенность и яркость. Равномерный желтый/бежевый оттенок
    старой бумаги не считается полезным цветом.
    
    Args:
        img: PIL Image в RGB
        threshold: Доля насыщенных пикселей для признания цветным (0.05 = 5%)
    
    Returns:
        True если есть цветные элементы (рисунки, фото)
    """
    metrics = _colorfulness_metrics(img)
    colorful_pixels = metrics["meaningful_color_ratio"]
    is_colorful = colorful_pixels > threshold
    
    if is_colorful:
        logger.debug(
            "Colorful document detected: "
            f"{colorful_pixels * 100:.1f}% meaningful color pixels"
        )
    
    return is_colorful


def _otsu_threshold(pixels: np.ndarray) -> int:
    """
    Вычисляет оптимальный порог бинаризации методом Отсу.
    
    Находит порог, который минимизирует внутриклассовую дисперсию.
    """
    # Гистограмма
    hist, _ = np.histogram(pixels.flatten(), bins=256, range=(0, 256))
    hist = hist.astype(float)
    
    # Нормализуем
    total = hist.sum()
    if total == 0:
        return 128
    
    hist = hist / total
    
    # Вычисляем оптимальный порог
    best_threshold = 128
    best_variance = 0
    
    cumsum = np.cumsum(hist)
    cumsum_val = np.cumsum(hist * np.arange(256))
    
    for t in range(1, 255):
        w0 = cumsum[t]
        w1 = 1 - w0
        
        if w0 == 0 or w1 == 0:
            continue
        
        mu0 = cumsum_val[t] / w0
        mu1 = (cumsum_val[255] - cumsum_val[t]) / w1
        
        variance = w0 * w1 * (mu0 - mu1) ** 2
        
        if variance > best_variance:
            best_variance = variance
            best_threshold = t
    
    return best_threshold


def preprocess_image(
    img: Image.Image,
    enhance_contrast: Optional[float] = None,  # None = auto
    enhance_sharpness: float = 1.5,
    denoise: bool = True,
    binarize: Optional[bool] = None,  # None = auto
    binarize_threshold: Optional[int] = None,  # None = auto (Otsu)
    auto_mode: bool = True,
) -> Image.Image:
    """
    Предобработка изображения для улучшения OCR.
    
    Args:
        img: PIL Image
        enhance_contrast: Усиление контраста (None = auto, 1.0 = без изменений)
        enhance_sharpness: Усиление резкости (1.0 = без изменений, >1 = резче)
        denoise: Применить медианный фильтр для удаления шума
        binarize: Преобразовать в чёрно-белое (None = auto)
        binarize_threshold: Порог бинаризации (None = auto Otsu, или 0-255)
        auto_mode: Автоматически определять параметры
    
    Returns:
        Обработанное изображение
    """
    # Конвертируем в RGB если нужно
    if img.mode != "RGB":
        img = img.convert("RGB")
    
    # 1. Удаление шума (медианный фильтр) — ПЕРВЫМ!
    if denoise:
        img = img.filter(ImageFilter.MedianFilter(size=3))
    
    # 2. Автоматический анализ — ПОСЛЕ денойза, до контраста
    # Так статистика точнее (шум убран, контраст ещё не изменён)
    if auto_mode and (enhance_contrast is None or binarize is None or binarize_threshold is None):
        analysis = analyze_image(img)
        
        if enhance_contrast is None:
            enhance_contrast = analysis["contrast_factor"]
        if binarize is None:
            binarize = analysis["needs_binarize"]
        if binarize_threshold is None:
            binarize_threshold = analysis["binarize_threshold"]
    
    # Значения по умолчанию если auto выключен
    if enhance_contrast is None:
        enhance_contrast = 1.5
    if binarize is None:
        binarize = False
    if binarize_threshold is None:
        binarize_threshold = 128
    
    # 4. Усиление контраста
    if enhance_contrast != 1.0:
        enhancer = ImageEnhance.Contrast(img)
        img = enhancer.enhance(enhance_contrast)
    
    # 5. Усиление резкости
    if enhance_sharpness != 1.0:
        enhancer = ImageEnhance.Sharpness(img)
        img = enhancer.enhance(enhance_sharpness)
    
    # 6. Бинаризация (опционально, в самом конце)
    if binarize:
        img = img.convert("L")  # В градации серого
        img = img.point(lambda x: 255 if x > binarize_threshold else 0, mode="1")
        img = img.convert("RGB")
        logger.info(f"Applied binarization with threshold={binarize_threshold}")
    
    return img


def _render_and_preprocess_page(
    pdf_bytes: bytes,
    page_index: int,
    dpi: int,
    enhance_contrast: Optional[float],
    enhance_sharpness: float,
    denoise: bool,
    binarize: Optional[bool],
    auto_mode: bool,
    password: Optional[str],
) -> tuple[int, bytes, float, float]:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if password and doc.is_encrypted:
            doc.authenticate(password)

        page = doc[page_index]
        render_dpi = adaptive_render_dpi(
            page.rect.width,
            page.rect.height,
            requested_dpi=dpi,
            min_long_side=1600,
            max_long_side=3200,
        )
        pix = page.get_pixmap(dpi=render_dpi)
        img_bytes = pix.tobytes("png")
        pil_img = Image.open(io.BytesIO(img_bytes))

        processed_img = preprocess_image(
            pil_img,
            enhance_contrast=enhance_contrast,
            enhance_sharpness=enhance_sharpness,
            denoise=denoise,
            binarize=binarize,
            auto_mode=auto_mode,
        )

        img_buffer = io.BytesIO()
        processed_img.save(img_buffer, format="PNG", optimize=True)
        return (
            page_index,
            img_buffer.getvalue(),
            float(page.rect.width),
            float(page.rect.height),
        )
    finally:
        doc.close()


def preprocess_pdf_for_ocr(
    pdf_bytes: bytes,
    dpi: int = 300,
    enhance_contrast: Optional[float] = None,  # None = auto
    enhance_sharpness: float = 1.5,
    denoise: bool = True,
    binarize: Optional[bool] = None,  # None = auto
    auto_mode: bool = True,
    password: Optional[str] = None,
    workers: int = 1,
    progress_callback: Optional[ProgressCallback] = None,
) -> bytes:
    """
    Создаёт предобработанный PDF для улучшения OCR.
    
    Рендерит каждую страницу, применяет фильтры и создаёт новый PDF.
    
    Args:
        pdf_bytes: Исходный PDF
        dpi: DPI для рендеринга (выше = лучше качество, но медленнее)
        enhance_contrast: Усиление контраста (None = auto)
        enhance_sharpness: Усиление резкости
        denoise: Удалить шум
        binarize: Бинаризация (None = auto)
        auto_mode: Автоматически подбирать параметры для каждой страницы
        password: Пароль PDF
    
    Returns:
        Предобработанный PDF в байтах
    """
    mode_str = "AUTO" if auto_mode else "MANUAL"
    logger.info(f"Preprocessing PDF: dpi={dpi}, mode={mode_str}, contrast={enhance_contrast}, sharpness={enhance_sharpness}")
    
    src_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if password and src_doc.is_encrypted:
        src_doc.authenticate(password)

    page_count = len(src_doc)
    # Создаём новый PDF
    new_doc = fitz.open()
    
    try:
        max_workers = max(1, min(int(workers or 1), page_count or 1))
        processed_pages: list[tuple[int, bytes, float, float] | None] = [
            None
        ] * page_count

        if progress_callback:
            progress_callback(
                {
                    "stage": "preprocess",
                    "event": "start",
                    "current": 0,
                    "total": page_count,
                    "detail": f"workers={max_workers}",
                }
            )

        if max_workers == 1:
            for page_index in range(page_count):
                processed_pages[page_index] = _render_and_preprocess_page(
                    pdf_bytes,
                    page_index,
                    dpi,
                    enhance_contrast,
                    enhance_sharpness,
                    denoise,
                    binarize,
                    auto_mode,
                    password,
                )
                if progress_callback:
                    progress_callback(
                        {
                            "stage": "preprocess",
                            "event": "page_done",
                            "current": page_index + 1,
                            "total": page_count,
                            "detail": f"pages={page_index + 1}/{page_count}",
                        }
                    )
        else:
            completed = 0
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [
                    executor.submit(
                        _render_and_preprocess_page,
                        pdf_bytes,
                        page_index,
                        dpi,
                        enhance_contrast,
                        enhance_sharpness,
                        denoise,
                        binarize,
                        auto_mode,
                        password,
                    )
                    for page_index in range(page_count)
                ]
                for future in as_completed(futures):
                    page_index, img_bytes, page_width, page_height = future.result()
                    processed_pages[page_index] = (
                        page_index,
                        img_bytes,
                        page_width,
                        page_height,
                    )
                    completed += 1
                    if progress_callback:
                        progress_callback(
                            {
                                "stage": "preprocess",
                                "event": "page_done",
                                "current": completed,
                                "total": page_count,
                                "detail": f"pages={completed}/{page_count}",
                            }
                        )

        for processed_page in processed_pages:
            if processed_page is None:
                raise RuntimeError("preprocessing did not return all pages")
            _page_index, img_bytes, page_width, page_height = processed_page

            new_page = new_doc.new_page(width=page_width, height=page_height)
            new_page.insert_image(
                fitz.Rect(0, 0, page_width, page_height),
                stream=img_bytes,
            )
            
            logger.debug(f"Processed page {_page_index + 1}/{page_count}")
        
        # Сохраняем новый PDF
        output_buffer = io.BytesIO()
        new_doc.save(output_buffer)
        output_buffer.seek(0)
        
        logger.info(f"PDF preprocessing complete: {page_count} pages")
        return output_buffer.getvalue()
        
    finally:
        src_doc.close()
        new_doc.close()


def should_preprocess(pdf_bytes: bytes, password: Optional[str] = None) -> bool:
    """
    Определяет, нужна ли предобработка PDF.
    
    Возвращает True для:
    - PDF без текстового слоя (сканы)
    - PDF с изображениями низкого качества
    """
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if password and doc.is_encrypted:
            doc.authenticate(password)
        
        # Проверяем первые несколько страниц
        pages_to_check = min(3, len(doc))
        total_text = 0
        
        for i in range(pages_to_check):
            page = doc[i]
            text = page.get_text().strip()
            total_text += len(text)
        
        doc.close()
        
        # Если текста мало — скорее всего скан, нужна предобработка
        avg_text_per_page = total_text / pages_to_check if pages_to_check > 0 else 0
        return avg_text_per_page < 100  # Меньше 100 символов на страницу
        
    except Exception:
        return True  # При ошибке лучше сделать предобработку
