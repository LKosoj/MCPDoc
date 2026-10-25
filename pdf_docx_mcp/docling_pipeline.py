from __future__ import annotations

import io
import logging
from typing import Optional, List

logger = logging.getLogger(__name__)

try:
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling.datamodel.pipeline_options import (
        EasyOcrOptions,
        PdfPipelineOptions,
        TableFormerMode,
        TableStructureOptions,
    )
    from docling_core.types.io import DocumentStream
except Exception:  # noqa: BLE001
    DocumentConverter = None  # type: ignore
    PdfFormatOption = None  # type: ignore
    PdfPipelineOptions = None  # type: ignore
    EasyOcrOptions = None  # type: ignore
    TableFormerMode = None  # type: ignore
    TableStructureOptions = None  # type: ignore
    DocumentStream = None  # type: ignore


def _set_option(options: object, name: str, value: object) -> None:
    if hasattr(options, name):
        setattr(options, name, value)


def _table_structure_options(high_quality: bool) -> object | None:
    if TableStructureOptions is None:
        return None

    try:
        if TableFormerMode is not None:
            mode = TableFormerMode.ACCURATE if high_quality else TableFormerMode.FAST
            return TableStructureOptions(do_cell_matching=True, mode=mode)
        return TableStructureOptions(do_cell_matching=True)
    except TypeError:
        return TableStructureOptions()


def parse_with_docling(
    pdf_bytes: bytes, 
    include_images: bool = True,
    ocr_languages: Optional[List[str]] = None,
    force_ocr: bool = False,
    high_quality: bool = True,
    use_gpu: bool = False,
) -> Optional[str]:
    """
    Парсит PDF с помощью Docling и возвращает markdown с изображениями.
    
    Изображения встраиваются в markdown как base64 data URLs в правильных позициях.
    
    Args:
        pdf_bytes: PDF файл в байтах
        include_images: Включить изображения в markdown (default: True)
        ocr_languages: Языки для OCR (default: ["ru", "en"])
        force_ocr: Принудительно применять OCR ко всем страницам (для сканов)
        high_quality: Использовать настройки высокого качества OCR
        use_gpu: Использовать GPU для EasyOCR, если CUDA доступна
    
    Returns:
        Markdown строка с изображениями или None при ошибке
    """
    if DocumentConverter is None or DocumentStream is None:
        return None
    
    # Языки по умолчанию: русский + английский
    if ocr_languages is None:
        ocr_languages = ["ru", "en"]
    
    try:
        # Настраиваем pipeline для извлечения изображений
        pipeline_options = PdfPipelineOptions()
        _set_option(pipeline_options, "do_ocr", True)
        _set_option(pipeline_options, "do_table_structure", True)
        _set_option(pipeline_options, "images_scale", 2.0 if high_quality else 1.5)
        table_options = _table_structure_options(high_quality)
        if table_options is not None:
            _set_option(pipeline_options, "table_structure_options", table_options)
        
        # Используем EasyOCR с русским языком (лучше качество для кириллицы)
        if EasyOcrOptions is not None:
            ocr_options = EasyOcrOptions(
                lang=ocr_languages,
                use_gpu=use_gpu,
                # Низкий порог = больше текста захватывается (0.1-0.5)
                confidence_threshold=0.15 if high_quality else 0.3,
                # Принудительный OCR для всех страниц (важно для сканов!)
                force_full_page_ocr=force_ocr,
                download_enabled=True
            )
            # В Docling 2.117 параметр удалён; на старых версиях сохраняем настройку.
            _set_option(
                ocr_options,
                "bitmap_area_threshold",
                0.02 if high_quality else 0.05,
            )
            pipeline_options.ocr_options = ocr_options
            logger.info(
                "Docling OCR: EasyOCR lang=%s force=%s hq=%s gpu=%s",
                ocr_languages,
                force_ocr,
                high_quality,
                use_gpu,
            )
        
        if include_images:
            _set_option(pipeline_options, "generate_picture_images", True)
        
        converter = DocumentConverter(
            format_options={
                "pdf": PdfFormatOption(pipeline_options=pipeline_options)
            }
        )
        
        stream = DocumentStream(
            name="document.pdf", stream=io.BytesIO(pdf_bytes)
        )
        result = converter.convert(stream)
        
        # Экспортируем markdown с встроенными изображениями
        if include_images:
            return result.document.export_to_markdown(image_mode="embedded")
        else:
            return result.document.export_to_markdown()
            
    except Exception:
        logger.exception("Docling conversion failed")
        return None
