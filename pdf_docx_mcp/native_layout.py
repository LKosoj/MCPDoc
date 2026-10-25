from __future__ import annotations

import re
import csv
import io
import subprocess
import tempfile
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Any, Iterable, Optional


@dataclass(frozen=True)
class NativeTextBlock:
    block_id: str
    page: int
    bbox: tuple[float, float, float, float]
    text: str
    role: str = "paragraph"
    level: int = 0
    font_size: float = 10.0
    page_width: float = 0.0
    page_height: float = 0.0
    kind: str = "text"
    math_latex: Optional[str] = None
    font_name: str = "Arial"
    font_color: int = 0
    bold: bool = False
    italic: bool = False
    background_color: Optional[int] = None
    link_page: Optional[int] = None
    link_position: Optional[tuple[float, float]] = None
    rotation: int = 0
    toc_number: Optional[str] = None
    toc_page_label: Optional[str] = None
    toc_indent: float = 0.0


MATH_SYMBOL_RE = re.compile(r"[∑∫√≈≠≤≥±∞πθλμσΩ∆∂∇]|\$[^$]+\$|\\\(|\\\[")
WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{2,}")


def _span_text(span: dict[str, Any]) -> str:
    return str(span.get("text") or "").replace("\u00a0", " ")


def _line_text(line: dict[str, Any]) -> str:
    parts = [_span_text(span) for span in line.get("spans", [])]
    return "".join(parts).strip()


def _line_bbox(line: dict[str, Any]) -> tuple[float, float, float, float]:
    bbox = line.get("bbox") or (0, 0, 0, 0)
    return tuple(float(value) for value in bbox[:4])  # type: ignore[return-value]


def _line_font_size(line: dict[str, Any]) -> float:
    sizes = [
        float(span.get("size") or 0)
        for span in line.get("spans", [])
        if float(span.get("size") or 0) > 0
    ]
    return max(sizes) if sizes else 10.0


def _block_text(block: dict[str, Any]) -> str:
    lines = []
    for line in block.get("lines", []):
        text = _line_text(line)
        if text:
            lines.append(text)
    return "\n".join(lines).strip()


def _block_font_size(block: dict[str, Any]) -> float:
    sizes: list[float] = []
    for line in block.get("lines", []):
        size = _line_font_size(line)
        if size > 0:
            sizes.append(size)
    return max(sizes) if sizes else 10.0


def _is_math_text(text: str) -> bool:
    if MATH_SYMBOL_RE.search(text):
        return True
    operators = len(re.findall(r"[=+\-*/^]", text))
    words = len(WORD_RE.findall(text))
    return operators >= 3 and words <= 8


def _body_font_size(sizes: Iterable[float]) -> float:
    rounded = [round(size) for size in sizes if size > 0]
    if not rounded:
        return 10.0
    return float(Counter(rounded).most_common(1)[0][0])


def _detect_role(
    text: str,
    bbox: tuple[float, float, float, float],
    font_size: float,
    body_font_size: float,
    page_height: float,
) -> tuple[str, int]:
    stripped = text.strip()
    y0 = bbox[1]
    y1 = bbox[3]

    if y1 <= page_height * 0.08 and font_size <= body_font_size * 1.05:
        return "header", 0
    if y0 >= page_height * 0.92 and font_size <= body_font_size * 1.05:
        return "footer", 0

    if len(stripped) <= 120 and font_size >= body_font_size * 1.35:
        return "heading", 1
    if len(stripped) <= 120 and font_size >= body_font_size * 1.18:
        return "heading", 2
    if re.match(r"^\s*(\d+[\.)]|[IVXLCDM]+[\.)])\s+\S+", stripped):
        return "list", 0
    return "paragraph", 0


def _reading_bbox(bbox, direction):
    dx, dy = direction
    corners = [(x * dx + y * dy, -x * dy + y * dx)
               for x in (bbox[0], bbox[2]) for y in (bbox[1], bbox[3])]
    return (min(p[0] for p in corners), min(p[1] for p in corners),
            max(p[0] for p in corners), max(p[1] for p in corners))


def _split_independent_lines(
    block: dict[str, Any],
    page_width: float,
) -> list[tuple[tuple[float, float, float, float], str, float]]:
    lines = []
    for line in block.get("lines", []):
        text = _line_text(line)
        if not text:
            continue
        bbox = _line_bbox(line)
        dx, dy = line.get("dir", (1, 0))
        reading_bbox = _reading_bbox(bbox, (dx, dy))
        lines.append((bbox, text, _line_font_size(line), reading_bbox, (dx, dy)))
    if len(lines) <= 1:
        return [item[:3] for item in lines]

    groups = []
    ocr_lines = any(
        span.get("font") == "GlyphLessFont"
        for line in block.get("lines", []) for span in line.get("spans", [])
    )
    for line in lines:
        bbox = line[3]
        for group in groups:
            if line[4] != group[0][4]:
                continue
            left = min(item[3][0] for item in group)
            right = max(item[3][2] for item in group)
            overlap = min(right, bbox[2]) - max(left, bbox[0])
            same_line = (
                any(abs(item[3][1] - bbox[1]) < 1 for item in group)
                and 0 <= max(left, bbox[0]) - min(right, bbox[2]) < line[2] * (2 if ocr_lines else 1)
            )
            if same_line or (overlap > 0 and overlap / max(1, min(right-left, bbox[2]-bbox[0])) > 0.2):
                group.append(line)
                break
        else:
            groups.append([line])
    result = []
    for group in groups:
        text = ""
        previous = None
        for item in group:
            separator = " " if previous is not None and abs(previous[3][1] - item[3][1]) < 1 else "\n"
            text += (separator if text else "") + item[1]
            previous = item
        result.append((
            (min(item[0][0] for item in group), min(item[0][1] for item in group),
             max(item[0][2] for item in group), max(item[0][3] for item in group)),
            text, max(item[2] for item in group),
        ))
    return result



def _normalize_furniture_text(text: str) -> str:
    text = re.sub(r"\d+", "#", text.lower())
    text = re.sub(r"\W+", " ", text, flags=re.UNICODE)
    return text.strip()


def _filter_page_furniture(blocks: list[NativeTextBlock]) -> list[NativeTextBlock]:
    pages = {block.page for block in blocks}
    if len(pages) <= 1:
        return [
            replace(block, role="paragraph") if block.role in {"header", "footer"} else block
            for block in blocks
            if not (block.role == "footer" and re.fullmatch(r"\s*\d+\s*", block.text))
        ]

    candidate_counts: Counter[tuple[str, str]] = Counter()
    for block in blocks:
        if block.role not in {"header", "footer"}:
            continue
        norm = _normalize_furniture_text(block.text)
        if norm:
            candidate_counts[(block.role, norm)] += 1

    min_repeats = 2 if len(pages) < 5 else max(2, int(len(pages) * 0.35))
    filtered: list[NativeTextBlock] = []
    for block in blocks:
        if block.role not in {"header", "footer"}:
            filtered.append(block)
            continue
        norm = _normalize_furniture_text(block.text)
        repeated = bool(norm and candidate_counts[(block.role, norm)] >= min_repeats)
        page_number = bool(re.fullmatch(r"\s*\d+\s*", block.text))
        if repeated or page_number:
            continue
        filtered.append(replace(block, role="paragraph"))
    return filtered


def _horizontal_overlap_ratio(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
) -> float:
    overlap = max(0.0, min(left[2], right[2]) - max(left[0], right[0]))
    width = max(1.0, min(left[2] - left[0], right[2] - right[0]))
    return overlap / width


def _cluster_columns(blocks: list[NativeTextBlock], page_width: float) -> list[list[NativeTextBlock]]:
    if len(blocks) <= 2:
        return [sorted(blocks, key=lambda item: (item.bbox[1], item.bbox[0]))]

    columns: list[list[NativeTextBlock]] = []
    for block in sorted(blocks, key=lambda item: item.bbox[0]):
        assigned = False
        for column in columns:
            column_left = min(item.bbox[0] for item in column)
            column_right = max(item.bbox[2] for item in column)
            column_bbox = (column_left, 0.0, column_right, 1.0)
            if (
                _horizontal_overlap_ratio(block.bbox, column_bbox) >= 0.20
                or abs(block.bbox[0] - column_left) <= 18
            ):
                column.append(block)
                assigned = True
                break
        if not assigned:
            columns.append([block])

    if len(columns) <= 1:
        return [sorted(blocks, key=lambda item: (item.bbox[1], item.bbox[0]))]

    spread = max(block.bbox[2] for block in blocks) - min(block.bbox[0] for block in blocks)
    widest = max(block.bbox[2] - block.bbox[0] for block in blocks)
    if spread < page_width * 0.55 or widest > page_width * 0.72:
        return [sorted(blocks, key=lambda item: (item.bbox[1], item.bbox[0]))]

    return [
        sorted(column, key=lambda item: (item.bbox[1], item.bbox[0]))
        for column in sorted(columns, key=lambda column: min(item.bbox[0] for item in column))
    ]


def _sort_page_blocks(blocks: list[NativeTextBlock]) -> list[NativeTextBlock]:
    if not blocks:
        return []
    page_width = max(block.page_width for block in blocks) or 1.0
    ordered: list[NativeTextBlock] = []
    pending: list[NativeTextBlock] = []

    def flush_pending() -> None:
        if not pending:
            return
        for column in _cluster_columns(pending, page_width):
            ordered.extend(column)
        pending.clear()

    for block in sorted(blocks, key=lambda item: (item.bbox[1], item.bbox[0])):
        width = block.bbox[2] - block.bbox[0]
        is_cross_layout = width >= page_width * 0.62 or block.role == "heading"
        if is_cross_layout:
            flush_pending()
            ordered.append(block)
        else:
            pending.append(block)
    flush_pending()
    return ordered


def _sort_reading_order(blocks: list[NativeTextBlock]) -> list[NativeTextBlock]:
    by_page: dict[int, list[NativeTextBlock]] = defaultdict(list)
    for block in blocks:
        by_page[block.page].append(block)
    ordered: list[NativeTextBlock] = []
    for page in sorted(by_page):
        ordered.extend(_sort_page_blocks(by_page[page]))
    return ordered


def _split_toc_entries(blocks, links):
    import fitz

    rows = []
    for line in sorted((line for block in blocks for line in block.get("lines", [])
                        if tuple(line.get("dir", (1, 0))) == (1, 0) and _line_text(line)),
                       key=lambda line: (_line_bbox(line)[1], _line_bbox(line)[0])):
        if rows and abs(_line_bbox(rows[-1][0])[1] - _line_bbox(line)[1]) < 1.2:
            rows[-1].append(line)
        else:
            rows.append([line])
    for row in rows:
        row.sort(key=lambda line: _line_bbox(line)[0])
    leader = re.compile(r"(?:[.·…]\s*){3,}([0-9]+|[ivxlcdm]+)\s*$", re.IGNORECASE)
    endings = [(index, match) for index, row in enumerate(rows)
               if (match := leader.search(" ".join(_line_text(line) for line in row)))]
    if len(endings) < 2:
        return blocks
    right_edges = [max(_line_bbox(line)[2] for line in rows[index]) for index, _ in endings]
    if max(right_edges) - min(right_edges) > max(_line_font_size(line) for index, _ in endings for line in rows[index]) * 0.5:
        return blocks
    consumed = set()
    entries = []
    previous_end = -1
    for end, match in endings:
        start = end
        size = max(_line_font_size(line) for line in rows[end])
        while start > previous_end + 1:
            gap = min(_line_bbox(line)[1] for line in rows[start]) - max(_line_bbox(line)[3] for line in rows[start-1])
            if not -size * 0.3 <= gap < size * 0.8:
                break
            start -= 1
        lines = [line for row in rows[start:end+1] for line in row]
        full_text = " ".join(_line_text(line) for line in lines)
        match = leader.search(full_text)
        title = full_text[:match.start()].strip()
        prefix = re.match(r"^(\d+(?:\.\d+)*|[IVXLCDM]+)[.)]?\s+", title)
        number = prefix[0].strip() if prefix else None
        if prefix:
            title = title[prefix.end():].strip()
        if not title:
            continue
        bounds = fitz.Rect(_line_bbox(lines[0]))
        for line in lines[1:]:
            bounds |= fitz.Rect(_line_bbox(line))
        indent = 0.0
        if number:
            first = rows[start]
            flags = int(first[0]["spans"][0].get("flags", 0))
            family = "cour" if flags & 8 else "tiro" if flags & 4 else "helv"
            indent = (_line_bbox(first[1])[0] - bounds.x0 if len(first) > 1 and _line_text(first[0]) == number
                      else fitz.get_text_length(prefix[0], fontsize=size, fontname=family))
        link = next((link for link in links if any(fitz.Rect(_line_bbox(line)).intersects(link["from"]) for line in lines)), None)
        entries.append({"type": 0, "bbox": tuple(bounds), "lines": lines,
                        "toc_text": title, "toc_number": number, "toc_page_label": match[1], "toc_indent": indent,
                        "link_page": link["page"] + 1 if link else None,
                        "link_position": tuple(link.get("to", fitz.Point(0, 0))) if link and link["kind"] == fitz.LINK_GOTO else None})
        consumed.update(id(line) for line in lines)
        previous_end = end
    remaining = []
    for block in blocks:
        lines = [line for line in block.get("lines", []) if id(line) not in consumed]
        if not lines:
            continue
        if len(lines) == len(block.get("lines", [])):
            remaining.append(block)
            continue
        bounds = fitz.Rect(_line_bbox(lines[0]))
        for line in lines[1:]:
            bounds |= fitz.Rect(_line_bbox(line))
        remaining.append({**block, "bbox": tuple(bounds), "lines": lines})
    return remaining + entries


def _physical_ocr_workers() -> int:
    cores = {
        (topology.joinpath("physical_package_id").read_text().strip(),
         topology.joinpath("core_id").read_text().strip())
        for topology in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/topology")
    }
    return max(1, (len(cores) + 1) // 2)


_OCR_DOCUMENT = None


def _init_ocr_document(pdf_bytes: bytes, password: Optional[str]) -> None:
    import fitz

    global _OCR_DOCUMENT
    _OCR_DOCUMENT = fitz.open(stream=pdf_bytes, filetype="pdf")
    if password and _OCR_DOCUMENT.needs_pass:
        if not _OCR_DOCUMENT.authenticate(password):
            raise ValueError("Invalid PDF password")


def _tesseract_confidence(page, language: str, dpi: int) -> dict[str, Any]:
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", language, "--dpi", str(dpi), "tsv"],
        input=page.get_pixmap(dpi=dpi, alpha=False).tobytes("png"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    return _tsv_confidence(result.stdout.decode("utf-8"))


def _tsv_confidence(tsv: str) -> dict[str, Any]:
    rows = csv.DictReader(io.StringIO(tsv), delimiter="\t")
    confidences = [float(row["conf"]) for row in rows
                   if row["level"] == "5" and float(row["conf"]) >= 0
                   and re.search(r"\w", row["text"], re.UNICODE)]
    return {
        "words": len(confidences),
        "mean_confidence": sum(confidences) / len(confidences) if confidences else 0.0,
        "low_confidence_ratio": sum(value < 60 for value in confidences) / len(confidences) if confidences else 0.0,
    }


def _tesseract_scan_page(page, language: str, dpi: int) -> tuple[dict[str, Any], dict[str, Any]]:
    import fitz

    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "ocr"
        subprocess.run(
            ["tesseract", "stdin", str(output), "-l", language, "--dpi", str(dpi), "pdf", "tsv"],
            input=page.get_pixmap(dpi=dpi, alpha=False).tobytes("png"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        quality = _tsv_confidence(output.with_suffix(".tsv").read_text(encoding="utf-8"))
        with fitz.open(output.with_suffix(".pdf")) as recognized:
            page_dict = recognized[0].get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
        return page_dict, quality


def _ocr_page(args: tuple[int, str, int, bool, bool]) -> tuple[int, dict[str, Any], dict[str, Any]]:
    page_index, language, dpi, force_ocr, measure_confidence = args
    page = _OCR_DOCUMENT[page_index]
    if not page.get_text().strip():
        page_dict, quality = _tesseract_scan_page(page, language, dpi)
        return page_index, page_dict, quality if measure_confidence else {}
    textpage = page.get_textpage_ocr(language=language, dpi=dpi, full=force_ocr)
    page_dict = page.get_text("dict", textpage=textpage)
    quality = {}
    if measure_confidence:
        try:
            quality = _tesseract_confidence(page, language, dpi)
        except (subprocess.SubprocessError, OSError) as exc:
            quality = {"error": str(exc)}
    return page_index, page_dict, quality


def extract_native_text_blocks(
    pdf_bytes: bytes,
    password: Optional[str] = None,
    max_pages: Optional[int] = None,
    *,
    ocr: bool = False,
    force_ocr: bool = False,
    language: str = "eng+rus",
    dpi: int = 200,
    ocr_quality: Optional[dict[int, dict[str, Any]]] = None,
) -> list[NativeTextBlock]:
    import fitz  # type: ignore

    blocks: list[NativeTextBlock] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        if password and doc.needs_pass:
            if not doc.authenticate(password):
                raise ValueError("Invalid PDF password")
        page_limit = min(doc.page_count, max_pages or doc.page_count)

        ocr_pages = {}
        if ocr or force_ocr:
            page_indices = []
            for page_index in range(page_limit):
                page_dict = doc[page_index].get_text("dict", flags=fitz.TEXTFLAGS_DICT | fitz.TEXT_IGNORE_ACTUALTEXT)
                native_chars = sum(len(_block_text(block)) for block in page_dict.get("blocks", []) if block.get("type") == 0)
                if force_ocr or native_chars < 100:
                    page_indices.append(page_index)
            if page_indices:
                with ProcessPoolExecutor(
                    max_workers=_physical_ocr_workers(),
                    mp_context=multiprocessing.get_context("spawn"),
                    initializer=_init_ocr_document,
                    initargs=(pdf_bytes, password),
                ) as executor:
                    for index, page_dict, quality in executor.map(
                        _ocr_page,
                        ((index, language, dpi, force_ocr, ocr_quality is not None) for index in page_indices),
                    ):
                        ocr_pages[index] = page_dict
                        if ocr_quality is not None:
                            ocr_quality[index + 1] = quality

        raw_pages: list[tuple[int, float, float, list[dict[str, Any]]]] = []
        font_sizes: list[float] = []
        for page_index in range(page_limit):
            page = doc[page_index]
            page_dict = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT | fitz.TEXT_IGNORE_ACTUALTEXT)
            if page_index in ocr_pages:
                page_dict = ocr_pages[page_index]
            page_blocks = [
                block
                for block in page_dict.get("blocks", [])
                if block.get("type") == 0 and _block_text(block)
            ]
            links = [link for link in page.get_links() if link.get("kind") in (fitz.LINK_GOTO, fitz.LINK_NAMED) and 0 <= link.get("page", -1) < page_limit]
            page_blocks = _split_toc_entries(page_blocks, links)
            links = [link for link in links if link["kind"] == fitz.LINK_GOTO]
            if links:
                linked_blocks = []
                for block in page_blocks:
                    if block.get("toc_page_label"):
                        linked_blocks.append(block)
                        continue
                    for target, lines in groupby(block.get("lines", []), lambda line: next(((link["page"] + 1, *tuple(link.get("to", fitz.Point(0, 0)))) for link in links if fitz.Rect(_line_bbox(line)).intersects(link["from"])), None)):
                        lines = list(lines)
                        bbox = fitz.Rect(_line_bbox(lines[0]))
                        for line in lines[1:]:
                            bbox |= fitz.Rect(_line_bbox(line))
                        linked_blocks.append({**block, "lines": lines, "bbox": tuple(bbox), "link_page": target[0] if target else None, "link_position": target[1:] if target else None})
                page_blocks = linked_blocks
            for block in page_blocks:
                font_sizes.append(_block_font_size(block))
            raw_pages.append((page_index + 1, float(page.rect.width), float(page.rect.height), page_blocks))

        body_size = _body_font_size(font_sizes)
        block_counter = 0
        for page_no, page_width, page_height, page_blocks in raw_pages:
            for block in page_blocks:
                code_lines = []
                previous = None
                for line in block.get("lines", []):
                    value = "".join(_span_text(span) for span in line.get("spans", [])).rstrip()
                    bbox = _line_bbox(line)
                    same_line = previous is not None and line.get("dir", (1, 0)) == previous.get("dir", (1, 0))
                    same_line = same_line and abs(bbox[1] - _line_bbox(previous)[1]) < 1 and 0 <= bbox[0] - _line_bbox(previous)[2] < _line_font_size(line)
                    if same_line:
                        code_lines[-1] += " " + value.lstrip()
                    else:
                        code_lines.append(value)
                    previous = line
                code_text = "\n".join(code_lines).rstrip()
                is_code = any(
                    (int(span.get("flags", 0)) & 8 or any(name in span.get("font", "").lower()
                     for name in ("consolas", "courier", "monaco", "menlo", "mono")))
                    for line in block.get("lines", []) for span in line.get("spans", [])
                ) and bool(re.search(r"(?m)^\s*(?:[#]|//|import\s|from\s.+\simport\s|def\s|class\s|\w+(?:\.\w+)*\s*=(?!=))", code_text))
                split_lines = [] if is_code or block.get("toc_page_label") else _split_independent_lines(block, page_width)
                candidates = split_lines or [
                    (
                        tuple(float(value) for value in (block.get("bbox") or (0, 0, 0, 0))[:4]),
                        block.get("toc_text", code_text if is_code else _block_text(block)),
                        _block_font_size(block),
                    )
                ]
                for bbox, text, font_size in candidates:
                    cleaned = text if is_code else re.sub(r"[ \t]+", " ", text).strip()
                    if not cleaned:
                        continue
                    role, level = _detect_role(
                        cleaned,
                        bbox,
                        font_size,
                        body_size,
                        page_height,
                    )
                    if block.get("toc_page_label"):
                        role, level = "toc", 0
                    kind = "code" if is_code else "math" if _is_math_text(cleaned) else "text"
                    spans = [
                        span
                        for line in block.get("lines", [])
                        for span in line.get("spans", [])
                        if span.get("text", "").strip()
                        and _horizontal_overlap_ratio(tuple(span["bbox"]), bbox) > 0
                        and float(span["bbox"][1]) < bbox[3]
                        and float(span["bbox"][3]) > bbox[1]
                    ]
                    span = max(spans, key=lambda item: len(item["text"]))
                    direction = next(line.get("dir", (1, 0)) for line in block["lines"] if span in line.get("spans", []))
                    rotation = {(1, 0): 0, (0, 1): 90, (-1, 0): 180, (0, -1): 270}.get(tuple(direction), 0)
                    flags = int(span.get("flags", 0))
                    name = str(span.get("font", "")).lower()
                    is_ocr = name == "glyphlessfont"
                    font_name = (
                        "Courier New" if is_code
                        else "Arial" if is_ocr
                        else "Courier New" if flags & 8
                        else "Times New Roman" if flags & 4 and "sans" not in name
                        else "Arial"
                    )
                    block_counter += 1
                    font_color = int(span.get("color", 0))
                    background_color = None
                    if is_ocr:
                        from PIL import Image

                        pixmap = doc[page_no - 1].get_pixmap(
                            clip=fitz.Rect(bbox), matrix=fitz.Matrix(2, 2), alpha=False
                        )
                        pixels = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
                        colors = pixels.getcolors(pixmap.width * pixmap.height)
                        background = max(colors, key=lambda item: item[0])[1]
                        foreground = max(
                            colors,
                            key=lambda item: sum((a-b)**2 for a, b in zip(item[1], background)),
                        )[1]
                        background_color = int.from_bytes(bytes(background), "big")
                        font_color = int.from_bytes(bytes(foreground), "big")
                    blocks.append(
                        NativeTextBlock(
                            block_id=f"p{page_no:04d}_b{block_counter:05d}",
                            page=page_no,
                            bbox=bbox,
                            text=cleaned,
                            role=role,
                            level=level,
                            font_size=font_size,
                            page_width=page_width,
                            page_height=page_height,
                            kind=kind,
                            math_latex=cleaned if kind == "math" else None,
                            font_name=font_name,
                            font_color=font_color,
                            bold=bool(flags & 16),
                            italic=bool(flags & 2),
                            background_color=background_color,
                            link_page=block.get("link_page"),
                            link_position=block.get("link_position"),
                            rotation=rotation,
                            toc_number=block.get("toc_number"),
                            toc_page_label=block.get("toc_page_label"),
                            toc_indent=block.get("toc_indent", 0.0),
                        )
                    )

    merged: list[NativeTextBlock] = []
    directions = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}
    for block in sorted(blocks, key=lambda item: (item.page, _reading_bbox(item.bbox, directions[item.rotation])[1],
                                                  _reading_bbox(item.bbox, directions[item.rotation])[0])):
        bounds = _reading_bbox(block.bbox, directions[block.rotation])
        for index, previous in enumerate(merged):
            if previous.page != block.page or previous.rotation != block.rotation or block.role == "toc":
                continue
            previous_bounds = _reading_bbox(previous.bbox, directions[previous.rotation])
            if (
                previous.role == block.role
                and previous.kind == block.kind == "text"
                and abs(previous.font_size - block.font_size) < 0.5
                and (previous.font_name, previous.font_color, previous.bold, previous.italic)
                == (block.font_name, block.font_color, block.bold, block.italic)
                and previous.background_color == block.background_color
                and previous.link_page == block.link_page
                and previous.link_position == block.link_position
                and 0 <= bounds[1] - previous_bounds[3] < block.font_size * 0.3
                and _horizontal_overlap_ratio(previous_bounds, bounds) >= 0.5
                and (
                    min(abs(previous_bounds[0] - bounds[0]),
                        abs(previous_bounds[0] + previous_bounds[2] - bounds[0] - bounds[2]) / 2) < block.font_size
                    or (0 <= bounds[0] - previous_bounds[0] < block.font_size * 3
                        and bounds[2] - bounds[0] < block.font_size * 3
                        and previous_bounds[2] - previous_bounds[0] > block.font_size * 6
                        and not previous.text.rstrip().endswith(tuple(".!?:;"))
                        and block.text[:1].islower())
                )
            ):
                merged[index] = replace(
                    previous,
                    bbox=(min(previous.bbox[0], block.bbox[0]), min(previous.bbox[1], block.bbox[1]),
                          max(previous.bbox[2], block.bbox[2]), max(previous.bbox[3], block.bbox[3])),
                    text=previous.text + "\n" + block.text,
                )
                break
        else:
            merged.append(block)
    return _sort_reading_order(merged)


def native_blocks_to_markdown(blocks: list[NativeTextBlock]) -> str:
    parts: list[str] = []
    current_page: Optional[int] = None
    for block in _sort_reading_order(blocks):
        if current_page != block.page:
            current_page = block.page
            parts.append(f"## Page {current_page}")
        text = block.text.strip()
        if not text:
            continue
        if block.role == "heading":
            level = min(max(block.level or 1, 1), 6)
            parts.append(f"{'#' * level} {text}")
        elif block.kind == "code":
            parts.append(f"```\n{block.text}\n```")
        elif block.kind == "math":
            parts.append(f"$$\n{text}\n$$")
        elif block.toc_page_label is not None:
            number = f"{block.toc_number} " if block.toc_number else ""
            parts.append(f"{number}{text} — {block.toc_page_label}")
        else:
            parts.append(text)
    return "\n\n".join(parts).strip()


def apply_block_translations(
    blocks: list[NativeTextBlock],
    translations: dict[str, str],
) -> list[NativeTextBlock]:
    translated: list[NativeTextBlock] = []
    for block in blocks:
        text = translations.get(block.block_id)
        page_number = bool(block.text.strip() and re.fullmatch(
            r"(?:\d+|M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))",
            block.text.strip(), re.IGNORECASE,
        )) and (block.bbox[3] <= block.page_height * 0.08 or block.bbox[1] >= block.page_height * 0.92)
        if text is None or block.kind == "code" or page_number:
            translated.append(block)
            continue
        translated.append(replace(block, text=text.strip()))
    return translated
