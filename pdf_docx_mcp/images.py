from __future__ import annotations

from typing import List, Tuple


def extract_images(
    pdf_bytes: bytes, max_images: int = 5000
) -> List[Tuple[bytes, str]]:
    """
    Извлекает до max_images изображений из PDF (PyMuPDF) и возвращает
    список (png_bytes, label).
    """
    try:
        import fitz  # type: ignore
    except Exception:
        return []

    images: List[Tuple[bytes, str]] = []
    doc = None
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        for page_index, page in enumerate(doc):
            for img_index, img in enumerate(page.get_images(full=True)):
                if len(images) >= max_images:
                    return images
                xref = img[0]
                try:
                    pix = fitz.Pixmap(doc, xref)
                    # Конвертируем RGBA в RGB если есть альфа-канал
                    if pix.alpha:
                        pix = fitz.Pixmap(fitz.csRGB, pix)
                    images.append((
                        pix.tobytes("png"),
                        f"page_{page_index+1}_img_{img_index+1}"
                    ))
                    # PyMuPDF 1.26+ не имеет pix.close(), используем del
                    del pix
                except Exception:
                    # Пропускаем проблемные изображения
                    continue
    except Exception:
        pass
    finally:
        if doc:
            doc.close()
    return images
