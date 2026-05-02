from __future__ import annotations

import base64
import io
import re
from typing import Any, List, Optional, Tuple

from docx import Document
from docx.shared import Inches


HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)")
BULLET_RE = re.compile(r"^[-*]\s+(.*)")
# Markdown image: ![alt](data:image/png;base64,...)
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((data:image/[^;]+;base64,[^)]+)\)")
IMAGE_URL_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


def _add_image_from_base64(doc: Any, data_url: str, alt: str = "") -> bool:
    """
    Вставляет изображение из base64 data URL в документ.
    Возвращает True если успешно.
    """
    try:
        # Парсим data URL: data:image/png;base64,iVBORw0KGgo...
        if not data_url.startswith("data:image/"):
            return False
        
        # Извлекаем base64 часть
        header, b64_data = data_url.split(",", 1)
        img_bytes = base64.b64decode(b64_data)
        
        # Вставляем изображение
        doc.add_picture(io.BytesIO(img_bytes), width=Inches(5.5))
        return True
    except Exception:
        return False


def _add_markdown_block(doc: Any, line: str) -> None:
    """
    Разбор markdown строк: заголовки, буллиты и изображения.
    """
    if not line.strip():
        doc.add_paragraph("")
        return
    
    # Проверяем изображение
    img_match = IMAGE_RE.search(line)
    if img_match:
        alt_text = img_match.group(1)
        data_url = img_match.group(2)
        
        # Текст до изображения
        before = line[:img_match.start()].strip()
        if before:
            doc.add_paragraph(before)
        
        # Само изображение
        if not _add_image_from_base64(doc, data_url, alt_text):
            doc.add_paragraph(f"[Изображение: {alt_text}]")
        
        # Текст после изображения
        after = line[img_match.end():].strip()
        if after:
            doc.add_paragraph(after)
        return
    
    # Заголовки
    m = HEADING_RE.match(line)
    if m:
        level = min(len(m.group(1)), 6)
        doc.add_heading(m.group(2), level=level)
        return
    
    # Буллиты
    m = BULLET_RE.match(line)
    if m:
        doc.add_paragraph(m.group(1), style="List Bullet")
        return
    
    doc.add_paragraph(line)


def _render_table(
    doc: Any, header: List[str], rows: List[List[str]]
) -> None:
    tbl = doc.add_table(rows=1, cols=len(header))
    hdr = tbl.rows[0].cells
    for i, h in enumerate(header):
        hdr[i].text = h.strip()
    for row in rows:
        tr = tbl.add_row().cells
        for i, cell in enumerate(row):
            if i < len(tr):
                tr[i].text = cell.strip()


def build_docx_base64(
    text_pages: Optional[List[str]],
    title: str = "PDF to DOCX",
    docling_md: Optional[str] = None,
    images: Optional[List[Tuple[bytes, str]]] = None,
    math_latex: Optional[str] = None,
    tables: Optional[List[List[List[str]]]] = None,
) -> str:
    """
    Создает DOCX из markdown (с изображениями) или OCR текста.
    
    Если docling_md содержит изображения (base64 data URLs), они будут
    вставлены в правильных позициях в документе.
    """
    doc = Document()
    doc.add_heading(title, level=1)

    if docling_md:
        lines = docling_md.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i].rstrip("\n")
            
            # Простой парс markdown-таблиц
            if "|" in line and i + 1 < len(lines) and re.match(
                r"^\s*\|?\s*:?-{3,}.*", lines[i + 1]
            ):
                header = [
                    c.strip() for c in line.strip().strip("|").split("|")
                ]
                i += 2
                rows: List[List[str]] = []
                while i < len(lines) and "|" in lines[i]:
                    rows.append([
                        c.strip()
                        for c in lines[i].strip().strip("|").split("|")
                    ])
                    i += 1
                _render_table(doc, header, rows)
                continue
            
            _add_markdown_block(doc, line)
            i += 1
            
    elif text_pages:
        for idx, page_text in enumerate(text_pages, start=1):
            doc.add_heading(f"Страница {idx}", level=2)
            doc.add_paragraph(page_text or "")
    else:
        doc.add_paragraph(
            "Нет распознанного текста (OCR/Docling не выполнены)."
        )

    # Дополнительные таблицы (из Camelot)
    if tables:
        doc.add_heading("Таблицы (Camelot)", level=2)
        for t_idx, tbl in enumerate(tables, start=1):
            if not tbl:
                continue
            header = tbl[0]
            rows = tbl[1:] if len(tbl) > 1 else []
            doc.add_paragraph(f"Таблица {t_idx}")
            _render_table(doc, header, rows)

    if math_latex:
        doc.add_heading("Формулы (LaTeX)", level=2)
        doc.add_paragraph(math_latex)

    # Дополнительные изображения (если не из Docling)
    if images and not docling_md:
        doc.add_heading("Изображения", level=2)
        for img_bytes, label in images:
            doc.add_paragraph(label)
            try:
                doc.add_picture(io.BytesIO(img_bytes), width=Inches(4.5))
            except Exception:
                doc.add_paragraph("[не удалось вставить изображение]")

    buffer = io.BytesIO()
    doc.save(buffer)
    return base64.b64encode(buffer.getvalue()).decode("utf-8")
