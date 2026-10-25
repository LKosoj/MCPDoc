from __future__ import annotations

import base64
import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from lxml import etree
from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.enum.text import WD_BREAK
from docx.shared import Inches, Pt
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn

from pdf_docx_mcp.native_layout import NativeTextBlock


HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)")
BULLET_RE = re.compile(r"^[-*]\s+(.*)")
ORDERED_RE = re.compile(r"^\d+[.)]\s+(.*)")
BLOCKQUOTE_RE = re.compile(r"^>\s?(.*)")
FENCED_CODE_RE = re.compile(r"^```")
# Markdown image: ![alt](data:image/png;base64,...)
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((data:image/[^;]+;base64,[^)]+)\)")
IMAGE_URL_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
INLINE_RE = re.compile(
    r"(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\)|\*[^*]+\*)"
)
LINK_RE = re.compile(r"^\[([^\]]+)\]\(([^)]+)\)$")
PANDOC_FROM = (
    "markdown"
    "+pipe_tables"
    "+grid_tables"
    "+multiline_tables"
    "+simple_tables"
    "+tex_math_dollars"
    "+raw_html"
    "+smart"
)
VML_NAMESPACE = "urn:schemas-microsoft-com:vml"


class DocxBuildError(RuntimeError):
    """Raised when a requested DOCX conversion backend cannot build output."""


def _decode_image_data_url(data_url: str) -> tuple[str, bytes] | None:
    if not data_url.startswith("data:image/"):
        return None
    try:
        header, b64_data = data_url.split(",", 1)
        mime = header.split(";", 1)[0].split(":", 1)[1]
        image_bytes = base64.b64decode(b64_data.encode("ascii"), validate=True)
    except Exception:
        return None
    return mime, image_bytes


def _add_hyperlink(paragraph: Any, text: str, url: str) -> None:
    """
    Add a real Word hyperlink. python-docx does not expose this directly.
    """
    part = paragraph.part
    r_id = part.relate_to(
        url,
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )

    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)

    run = OxmlElement("w:r")
    r_pr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "0563C1")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    r_pr.append(color)
    r_pr.append(underline)
    run.append(r_pr)

    text_el = OxmlElement("w:t")
    text_el.text = text
    run.append(text_el)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _add_inline_markdown(paragraph: Any, text: str) -> None:
    """
    Small inline Markdown renderer for the python-docx fallback.

    The primary high-fidelity Markdown path is Pandoc. This parser is only for
    environments where Pandoc is not installed, so it intentionally supports the
    common inline constructs instead of trying to become a full Markdown engine.
    """
    pos = 0
    for match in INLINE_RE.finditer(text):
        if match.start() > pos:
            paragraph.add_run(text[pos:match.start()])

        token = match.group(0)
        link = LINK_RE.match(token)
        if link:
            _add_hyperlink(paragraph, link.group(1), link.group(2))
        elif token.startswith("**") and token.endswith("**"):
            run = paragraph.add_run(token[2:-2])
            run.bold = True
        elif token.startswith("*") and token.endswith("*"):
            run = paragraph.add_run(token[1:-1])
            run.italic = True
        elif token.startswith("`") and token.endswith("`"):
            run = paragraph.add_run(token[1:-1])
            run.style = "Default Paragraph Font"
            run.font.name = "Courier New"
        else:
            paragraph.add_run(token)
        pos = match.end()

    if pos < len(text):
        paragraph.add_run(text[pos:])


def _add_image_from_base64(doc: Any, data_url: str, alt: str = "") -> bool:
    """
    Вставляет изображение из base64 data URL в документ.
    Возвращает True если успешно.
    """
    try:
        decoded = _decode_image_data_url(data_url)
        if decoded is None:
            return False
        _mime, img_bytes = decoded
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
        paragraph = doc.add_paragraph(style="List Bullet")
        _add_inline_markdown(paragraph, m.group(1))
        return

    # Нумерованные списки
    m = ORDERED_RE.match(line)
    if m:
        paragraph = doc.add_paragraph(style="List Number")
        _add_inline_markdown(paragraph, m.group(1))
        return

    # Цитаты
    m = BLOCKQUOTE_RE.match(line)
    if m:
        paragraph = doc.add_paragraph(style="Intense Quote")
        _add_inline_markdown(paragraph, m.group(1))
        return
    
    paragraph = doc.add_paragraph()
    _add_inline_markdown(paragraph, line)


def _render_table(
    doc: Any, header: List[str], rows: List[List[str]]
) -> None:
    tbl = doc.add_table(rows=1, cols=len(header))
    tbl.style = "Table Grid"
    hdr = tbl.rows[0].cells
    for i, h in enumerate(header):
        hdr[i].text = h.strip()
    for row in rows:
        tr = tbl.add_row().cells
        for i, cell in enumerate(row):
            if i < len(tr):
                tr[i].text = cell.strip()


def _extract_data_uri_images(markdown: str, media_dir: Path) -> str:
    """
    Pandoc handles ordinary image paths more reliably than large data URIs.
    Materialize embedded Docling images to temporary files and rewrite links.
    """
    media_dir.mkdir(parents=True, exist_ok=True)
    counter = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal counter
        alt = match.group(1)
        if alt.strip() == "Image":
            alt = ""
        data_url = match.group(2)
        decoded = _decode_image_data_url(data_url)
        if decoded is None:
            return f"[Изображение: {alt}]" if alt else ""
        mime, image_bytes = decoded
        ext = {
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(mime.lower(), ".png")
        counter += 1
        image_path = media_dir / f"image_{counter:04d}{ext}"
        image_path.write_bytes(image_bytes)
        return f"![{alt}]({image_path.as_posix()})"

    return IMAGE_RE.sub(replace, markdown)


def _append_math_to_markdown(markdown: str, math_latex: Optional[str]) -> str:
    if not math_latex:
        return markdown

    latex = math_latex.strip()
    if not latex:
        return markdown

    # If Mathpix already returned Markdown/LaTeX delimiters, keep them.
    if "$" in latex or "\\[" in latex or "\\(" in latex:
        math_block = latex
    else:
        math_block = f"$$\n{latex}\n$$"

    return f"{markdown.rstrip()}\n\n## Формулы\n\n{math_block}\n"


def _build_docx_with_pandoc(
    markdown: str,
    title: Optional[str],
    reference_docx: Optional[str] = None,
) -> bytes:
    pandoc = shutil.which(os.getenv("PANDOC_BINARY", "pandoc"))
    if not pandoc:
        raise DocxBuildError("pandoc binary is not installed")

    with tempfile.TemporaryDirectory(prefix="pdfdocx_pandoc_") as tmp:
        tmp_dir = Path(tmp)
        media_dir = tmp_dir / "media"
        markdown = _extract_data_uri_images(markdown, media_dir)

        md_path = tmp_dir / "document.md"
        docx_path = tmp_dir / "document.docx"
        md_path.write_text(markdown, encoding="utf-8")

        cmd = [
            pandoc,
            "--from",
            PANDOC_FROM,
            "--to",
            "docx",
            "--standalone",
        ]
        if title:
            cmd.extend(["--metadata", f"title={title}"])
        cmd.extend([
            "--resource-path",
            str(tmp_dir),
            "--output",
            str(docx_path),
            str(md_path),
        ])
        if reference_docx:
            cmd.extend(["--reference-doc", reference_docx])

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            text=True,
        )
        if result.returncode != 0:
            raise DocxBuildError(
                f"pandoc failed with code {result.returncode}: {result.stderr.strip()}"
            )
        return docx_path.read_bytes()


def _build_docx_with_pdf2docx(
    pdf_bytes: bytes,
    password: Optional[str] = None,
) -> bytes:
    try:
        from pdf2docx import Converter  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise DocxBuildError("pdf2docx is not installed") from exc

    with tempfile.TemporaryDirectory(prefix="pdfdocx_layout_") as tmp:
        tmp_dir = Path(tmp)
        pdf_path = tmp_dir / "input.pdf"
        docx_path = tmp_dir / "output.docx"
        pdf_path.write_bytes(pdf_bytes)

        converter = Converter(str(pdf_path), password)
        try:
            converter.convert(str(docx_path))
        finally:
            converter.close()

        return docx_path.read_bytes()


def _latex_to_omml(latex: str, *, font_size: float = 11, inline: bool = False) -> Optional[str]:
    pandoc = shutil.which(os.getenv("PANDOC_BINARY", "pandoc"))
    if not pandoc:
        return None

    with tempfile.TemporaryDirectory(prefix="pdfdocx_omml_") as tmp:
        tmp_dir = Path(tmp)
        md_path = tmp_dir / "formula.md"
        docx_path = tmp_dir / "formula.docx"
        latex = re.sub(r"(\\begin\{array\})\{([lcr\s]+)\}",
                       lambda match: match[1] + "{" + "".join(match[2].split()) + "}", latex)
        latex = re.sub(r"\\mathchar\s*`\\?-", lambda _: r"\text{-}", latex)
        md_path.write_text(f"$$\n{latex.strip()}\n$$\n", encoding="utf-8")
        result = subprocess.run(
            [
                pandoc,
                "--from",
                "markdown+tex_math_dollars",
                "--to",
                "docx",
                "--output",
                str(docx_path),
                str(md_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            text=True,
        )
        if result.returncode != 0:
            return None
        try:
            with zipfile.ZipFile(docx_path) as archive:
                xml = archive.read("word/document.xml").decode("utf-8")
        except Exception:
            return None

    xml = re.sub(r"(<m:r>(?:<m:rPr>[\s\S]*?</m:rPr>)?)",
                 lambda match: match[0] + f'<w:rPr><w:sz w:val="{round(font_size * 2)}"/></w:rPr>', xml)
    root = etree.fromstring(xml.encode('utf-8'))
    for tag in ('f', 'rad', 'nary', 'sSub', 'sSup', 'sSubSup', 'd', 'limLow', 'limUpp', 'acc', 'bar', 'groupChr', 'eqArr', 'm'):
        for node in root.iter(qn('m:'+tag)):
            properties = node.find(qn('m:'+tag+'Pr'))
            if properties is None:
                properties = OxmlElement('m:'+tag+'Pr')
                node.insert(0, properties)
            control = properties.find(qn('m:ctrlPr'))
            if control is None:
                control = OxmlElement('m:ctrlPr')
                properties.append(control)
            run = control.find(qn('w:rPr'))
            if run is None:
                run = OxmlElement('w:rPr')
                control.append(run)
            size = run.find(qn('w:sz'))
            if size is None:
                size = OxmlElement('w:sz')
                run.append(size)
            size.set(qn('w:val'), str(round(font_size * 2)))
    if not inline:
        for justification in root.iter(qn('m:jc')):
            justification.set(qn('m:val'), 'left')
    xml = etree.tostring(root, encoding='unicode')
    match = None if inline else re.search(r"(<m:oMathPara[\s\S]*?</m:oMathPara>)", xml)
    if match:
        return match.group(1)
    match = re.search(r"(<m:oMath(?:\s[^>]*)?>[\s\S]*?</m:oMath>)", xml)
    return match.group(1) if match else None


def _estimate_wrapped_lines(text: str, width: float, font_size: float) -> int:
    if width <= 1:
        return 1
    avg_char_width = max(font_size * 0.48, 4.0)
    chars_per_line = max(1, int(width / avg_char_width))
    lines = text.splitlines() or [""]
    return sum(max(1, (len(line) + chars_per_line - 1) // chars_per_line) for line in lines)


def _expand_single_line_width(block: NativeTextBlock) -> NativeTextBlock:
    x0, y0, x1, y1 = block.bbox
    width = max(1.0, x1 - x0)
    height = max(1.0, y1 - y0)
    if "\n" in block.text or height > block.font_size * 1.8:
        return block

    avg_char_width = max(block.font_size * 0.48, 4.0)
    required_width = min(
        max(width, len(block.text) * avg_char_width + 8),
        max(width, block.page_width - x0 - 24),
    )
    if required_width <= width + 1:
        return block
    return replace(block, bbox=(x0, y0, x0 + required_width, y1))


def _h_overlap(left: NativeTextBlock, right: NativeTextBlock) -> float:
    overlap = max(0.0, min(left.bbox[2], right.bbox[2]) - max(left.bbox[0], right.bbox[0]))
    width = max(1.0, min(left.bbox[2] - left.bbox[0], right.bbox[2] - right.bbox[0]))
    return overlap / width


def _layout_native_blocks(blocks: list[NativeTextBlock]) -> list[NativeTextBlock]:
    laid_out: list[NativeTextBlock] = []
    by_page: dict[int, list[NativeTextBlock]] = {}
    for block in blocks:
        by_page.setdefault(block.page, []).append(block)

    for page in sorted(by_page):
        placed: list[NativeTextBlock] = []
        for original in sorted(by_page[page], key=lambda item: (item.bbox[1], item.bbox[0])):
            block = _expand_single_line_width(original)
            x0, y0, x1, y1 = block.bbox
            width = max(1.0, x1 - x0)
            required_lines = _estimate_wrapped_lines(block.text, width, block.font_size)
            required_height = max(y1 - y0, required_lines * block.font_size * 1.35 + 4)
            y1 = y0 + required_height

            for previous in placed:
                if _h_overlap(block, previous) < 0.12:
                    continue
                if y0 < previous.bbox[3] + 2 and y1 > previous.bbox[1]:
                    shift = previous.bbox[3] + 2 - y0
                    y0 += shift
                    y1 += shift

            block = replace(
                block,
                bbox=(x0, y0, x1, y1),
                page_height=max(block.page_height, y1 + 24),
            )
            placed.append(block)
        laid_out.extend(placed)
    return laid_out


def _textbox_paragraphs_xml(block: NativeTextBlock, link_anchor: Optional[str] = None, outline_level: Optional[int] = None, bookmark_name: Optional[str] = None, bookmark_id: int = 0, centered: bool = False) -> str:
    if block.kind == "math" and block.math_latex:
        omml = _latex_to_omml(block.math_latex, font_size=block.font_size)
        if omml:
            return (f'<w:p><w:pPr><w:spacing w:before="0" w:after="0"/>'
                    f'<w:rPr><w:sz w:val="{round(block.font_size * 2)}"/></w:rPr></w:pPr>{omml}</w:p>')
        raise DocxBuildError(f"Cannot build editable formula: {block.block_id}")

    paragraphs = []
    font_half_points = max(2, int(round(block.font_size * 2)))
    run_properties = (
        '<w:rPr>'
        f'<w:rFonts w:ascii="{xml_escape(block.font_name)}" w:hAnsi="{xml_escape(block.font_name)}"/>'
        f'<w:color w:val="{block.font_color:06X}"/><w:sz w:val="{font_half_points}"/>'
        f'{"<w:b/>" if block.bold else ""}{"<w:i/>" if block.italic else ""}'
        '</w:rPr>'
    )
    outline_xml = f'<w:outlineLvl w:val="{outline_level}"/>' if outline_level is not None else ""
    alignment_xml = '<w:jc w:val="center"/>' if centered else ""
    link_start = f'<w:hyperlink w:anchor="{link_anchor}" w:history="1">' if link_anchor else ""
    link_end = '</w:hyperlink>' if link_anchor else ""
    bookmark_start = f'<w:bookmarkStart w:id="{bookmark_id}" w:name="{bookmark_name}"/>' if bookmark_name else ""
    bookmark_end = f'<w:bookmarkEnd w:id="{bookmark_id}"/>' if bookmark_name else ""
    toc_format = toc_prefix = toc_suffix = ""
    if block.toc_page_label is not None:
        width = block.bbox[2] - block.bbox[0]
        tabs = (f'<w:tab w:val="left" w:pos="{round(block.toc_indent * 20)}"/>' if block.toc_number else "")
        tabs += f'<w:tab w:val="right" w:leader="dot" w:pos="{round(width * 20)}"/>'
        indentation = (f'<w:ind w:left="{round(block.toc_indent * 20)}" w:hanging="{round(block.toc_indent * 20)}"/>'
                       if block.toc_number else "")
        toc_format = f'<w:tabs>{tabs}</w:tabs>{indentation}'
        toc_prefix = (f'<w:r>{run_properties}<w:t>{xml_escape(block.toc_number)}</w:t><w:tab/></w:r>'
                      if block.toc_number else "")
        toc_suffix = f'<w:tab/><w:t>{xml_escape(block.toc_page_label)}</w:t>'
    lines = [block.text] if outline_level is not None or block.toc_page_label is not None else (block.text.splitlines() or [""])
    for line_index, raw_line in enumerate(lines):
        text = xml_escape(raw_line).replace("\n", '</w:t><w:br/><w:t xml:space="preserve">')
        for match in re.finditer(r"\\\((.*?)\\\)", raw_line):
            omml = _latex_to_omml(match[1], font_size=block.font_size, inline=True)
            if not omml:
                raise DocxBuildError(f"Cannot build editable inline formula: {block.block_id}: {match[1]}")
            text = text.replace(xml_escape(match[0]),
                                f'</w:t></w:r>{omml}<w:r>{run_properties}<w:t xml:space="preserve">', 1)
        paragraphs.append(
            "<w:p>"
            f"<w:pPr><w:spacing w:before=\"0\" w:after=\"0\" w:line=\"{round(block.font_size * 1.2 * 20)}\" w:lineRule=\"exact\"/>"
            f"{outline_xml if line_index == 0 else ''}{alignment_xml}{toc_format}</w:pPr>{bookmark_start if line_index == 0 else ''}{link_start}{toc_prefix}"
            "<w:r>"
            f"{run_properties}"
            f"<w:t xml:space=\"preserve\">{text}</w:t>{toc_suffix}"
            "</w:r>"
            f"{link_end}{bookmark_end if line_index == 0 else ''}"
            "</w:p>"
        )
    return "".join(paragraphs)


def _textbox_xml(block: NativeTextBlock, index: int, link_anchor: Optional[str] = None, outline_level: Optional[int] = None, bookmark_name: Optional[str] = None, centered: bool = False) -> Any:
    x0, y0, x1, y1 = block.bbox
    width = max(1.0, x1 - x0)
    height = max(1.0, y1 - y0)
    rotation_xml = ' rot="10800000"' if block.rotation == 180 else ""
    rotation_style = "rotation:180;" if block.rotation == 180 else ""
    direction_xml = {90: ' vert="vert"', 270: ' vert="vert270"'}.get(block.rotation, "")
    direction_style = {90: "layout-flow:vertical;", 270: "layout-flow:vertical;mso-layout-flow-alt:bottom-to-top;"}.get(block.rotation, "")
    paragraphs_xml = _textbox_paragraphs_xml(block, link_anchor, outline_level, bookmark_name, index, centered)
    cx, cy = round(width * 12700), round(height * 12700)
    xml = (
        f'<w:drawing {nsdecls("w", "m", "wp", "a")} '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
        f'<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
        f'relativeHeight="{index}" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
        '<wp:simplePos x="0" y="0"/>'
        f'<wp:positionH relativeFrom="page"><wp:posOffset>{round(x0*12700)}</wp:posOffset></wp:positionH>'
        f'<wp:positionV relativeFrom="page"><wp:posOffset>{round(y0*12700)}</wp:posOffset></wp:positionV>'
        f'<wp:extent cx="{cx}" cy="{cy}"/><wp:wrapNone/>'
        f'<wp:docPr id="{index}" name="pdfdocx_block_{index}"/><wp:cNvGraphicFramePr/>'
        '<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
        '<wps:wsp><wps:cNvSpPr txBox="1"/><wps:spPr>'
        f'<a:xfrm{rotation_xml}><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln>'
        '</wps:spPr><wps:txbx><w:txbxContent>'
        f"{paragraphs_xml}"
        '</w:txbxContent></wps:txbx>'
        f'<wps:bodyPr{direction_xml} lIns="0" tIns="0" rIns="0" bIns="0" anchor="t"><a:noAutofit/></wps:bodyPr>'
        '</wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing>'
    )
    fallback = (
        f'<w:pict {nsdecls("w", "m")} xmlns:v="{VML_NAMESPACE}">'
        f'<v:rect id="pdfdocx_block_{index}_fallback" '
        f'style="{_native_shape_style(block.bbox, index)}{rotation_style}" filled="f" stroked="f">'
        f'<v:textbox inset="0,0,0,0" style="mso-fit-shape-to-text:f;{direction_style}">'
        f'<w:txbxContent>{paragraphs_xml}</w:txbxContent>'
        '</v:textbox></v:rect></w:pict>'
    )
    return parse_xml(
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
        f'<mc:Choice Requires="wps">{xml}</mc:Choice>'
        f'<mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>'
    )


def _math_dimensions(omml: str, font_size: float) -> tuple[float, float]:
    from PIL import ImageFont

    font = ImageFont.truetype('DejaVuSerif.ttf', size=100)
    root = parse_xml(f'<root {nsdecls("m", "w")}>{omml}</root>')

    def measure(node, size):
        tag = node.tag.rsplit('}', 1)[-1]
        if tag.endswith('Pr'):
            return 0, 0
        if tag == 'r':
            text = ''.join(node.itertext())
            return font.getlength(text) / 100 * size, size
        if tag == 'f':
            numerator = measure(node.find(qn('m:num')), size)
            denominator = measure(node.find(qn('m:den')), size)
            return max(numerator[0], denominator[0]) + size * .3, numerator[1] + denominator[1] + size * .3
        if tag in ('sSub', 'sSup', 'sSubSup', 'sPre'):
            base = measure(node.find(qn('m:e')), size)
            scripts = [measure(child, size * .7) for child in node if child.tag in (qn('m:sub'), qn('m:sup'))]
            return base[0] + max(w for w, _ in scripts), base[1] + sum(h for _, h in scripts) * .65
        if tag == 'rad':
            base = measure(node.find(qn('m:e')), size)
            degree = measure(node.find(qn('m:deg')), size * .5)
            return base[0] + size + degree[0], max(base[1] + size * .25, degree[1])
        if tag == 'nary':
            base = measure(node.find(qn('m:e')), size)
            limits = [measure(child, size * .7) for child in node if child.tag in (qn('m:sub'), qn('m:sup'))]
            return base[0] + max([size] + [w for w, _ in limits]) + size * .5, max(base[1], size * 1.8 + sum(h for _, h in limits))
        if tag == 'm':
            rows = [[measure(cell, size) for cell in row.findall(qn('m:e'))] for row in node.findall(qn('m:mr'))]
            columns = max(len(row) for row in rows)
            width = sum(max(row[col][0] if col < len(row) else 0 for row in rows) for col in range(columns))
            return width + size * .6 * (columns-1), sum(max(h for _, h in row) for row in rows) + size * .3 * (len(rows)-1)
        if tag in ('limLow', 'limUpp', 'eqArr'):
            parts = [measure(child, size * .7 if child.tag == qn('m:lim') else size)
                     for child in node if not child.tag.endswith('Pr')]
            return max(w for w, _ in parts), sum(h for _, h in parts) + size * .2
        parts = [measure(child, size) for child in node if not child.tag.endswith('Pr')]
        width, height = sum(w for w, _ in parts), max((h for _, h in parts), default=0)
        if tag == 'd':
            return width + size * 1.2, height * 1.1
        if tag in ('acc', 'bar', 'groupChr', 'borderBox'):
            return width + size * .2, height + size * .3
        return width, height

    width, height = measure(root[0], font_size)
    return max(1, width * 1.1), max(1, height * 1.05)


def _fit_native_block(block: NativeTextBlock) -> NativeTextBlock:
    from PIL import ImageFont

    if block.kind == "math" and block.math_latex:
        omml = _latex_to_omml(block.math_latex, font_size=block.font_size)
        if not omml:
            raise DocxBuildError(f"Cannot build editable formula: {block.block_id}")
        width, height = _math_dimensions(omml, block.font_size)
        scale = min(1, max(1, block.bbox[2]-block.bbox[0]-2) / width,
                    max(1, block.bbox[3]-block.bbox[1]-2) / height)
        size = max(min(block.font_size, 3), math.floor(block.font_size * scale * 2) / 2)
        return replace(block, font_size=size)
    family = {
        "Arial": "DejaVuSans",
        "Times New Roman": "DejaVuSerif",
        "Courier New": "DejaVuSansMono",
    }[block.font_name]
    if block.bold:
        family += "-Bold"
    width = max(1.0, block.bbox[2] - block.bbox[0])
    height = max(1.0, block.bbox[3] - block.bbox[1])
    if block.rotation in (90, 270):
        width, height = height, width
    if block.kind != "code":
        block = replace(block, text=" ".join(block.text.splitlines()))
    measure_text = re.sub(r"\\\((.*?)\\\)", lambda match: re.sub(r"\\[A-Za-z]+", "", match[1]).translate(str.maketrans("", "", "{}_^")), block.text)
    size = round(block.font_size * 2) / 2
    minimum = min(size, 1)
    while size >= minimum:
        font = ImageFont.truetype(f"{family}.ttf", size=max(1, round(size * 10)))
        if block.kind == "code":
            code_lines = block.text.splitlines() or [""]
            if len(code_lines) * size * 1.2 <= height and max(font.getlength(line) / 10 for line in code_lines) <= width:
                return replace(block, font_size=size)
            size -= 0.5
            continue
        text_width = width
        if block.toc_page_label is not None:
            text_width -= block.toc_indent + font.getlength(block.toc_page_label) / 10 + size + 2
        lines = 0
        for paragraph in measure_text.splitlines() or [""]:
            current = ""
            for word in paragraph.split():
                candidate = f"{current} {word}".strip()
                if current and font.getlength(candidate) / 10 > text_width:
                    lines += 1
                    current = word
                else:
                    current = candidate
            lines += 1
        if lines * size * 1.2 <= height and all(
            font.getlength(word) / 10 <= text_width for word in measure_text.split()
        ):
            return replace(block, font_size=size)
        size -= 0.5
    raise DocxBuildError(f"Translated text does not fit its page block: {block.block_id}")


def _native_shape_style(bbox: tuple, index: int, *, behind_text: bool = False) -> str:
    x0, y0, x1, y1 = bbox
    return (
        f"position:absolute;margin-left:{x0:.2f}pt;margin-top:{y0:.2f}pt;"
        f"width:{x1-x0:.2f}pt;height:{y1-y0:.2f}pt;z-index:{index - 2147483647 if behind_text else index};"
        "mso-position-horizontal-relative:page;mso-position-vertical-relative:page"
    )


def _add_native_graphics(doc: Any, anchor: Any, page: Any, blocks: list[NativeTextBlock]) -> None:
    import fitz
    def point(p: Any) -> str:
        return f"{round((p.x - rect.x0) * 100)},{round((p.y - rect.y0) * 100)}"

    def color(value: Any) -> str:
        return "#" + "".join(f"{round(component * 255):02X}" for component in value)

    namespace = f'{nsdecls("w", "r")} xmlns:v="{VML_NAMESPACE}"'
    groups = {}
    clips = {}
    for index, drawing in enumerate(page.get_drawings(extended=True)):
        level = drawing["level"]
        groups = {key: value for key, value in groups.items() if key < level}
        clips = {key: value for key, value in clips.items() if key < level}
        if drawing["type"] == "group":
            groups[level] = drawing["opacity"]
            continue
        if drawing["type"] == "clip":
            clips[level] = drawing["scissor"]
            continue
        if any(item.kind == "math" and (fitz.Rect(item.bbox) + (-0.1, -0.1, 0.1, 0.1)).contains(drawing["rect"]) for item in blocks):
            continue
        rect = drawing["rect"]
        rect = fitz.Rect(rect.x0, rect.y0, max(rect.x1, rect.x0 + 0.01), max(rect.y1, rect.y0 + 0.01))
        clip = fitz.Rect(page.rect)
        for value in clips.values():
            clip &= value
        if not rect.intersects(clip):
            continue
        opacity = math.prod(groups.values())
        paths = []
        last_point = None
        for item in drawing["items"]:
            if item[0] == "l":
                if last_point != item[1]:
                    if last_point is not None and drawing.get("fill") is not None:
                        paths.append("x")
                    paths.append(f"m {point(item[1])}")
                paths.append(f"l {point(item[2])}")
                last_point = item[2]
            elif item[0] == "c":
                if last_point != item[1]:
                    if last_point is not None and drawing.get("fill") is not None:
                        paths.append("x")
                    paths.append(f"m {point(item[1])}")
                paths.append(f"c {point(item[2])},{point(item[3])},{point(item[4])}")
                last_point = item[4]
            elif item[0] in ("re", "qu"):
                rect = item[1] if item[0] == "re" else item[1].rect
                vertices = (rect.tl, rect.tr, rect.br, rect.bl) if item[0] == "re" else (item[1].ul, item[1].ur, item[1].lr, item[1].ll)
                paths.append(f"m {point(vertices[0])} l " + ",".join(point(p) for p in vertices[1:]) + " x")
                last_point = None
        if not paths:
            continue
        path = " ".join(paths) + (" x" if drawing.get("closePath") or drawing.get("fill") is not None else "") + " e"
        path = re.sub(r"\s+", "", path)
        fill = drawing.get("fill")
        stroke = drawing.get("color")
        style = _native_shape_style(tuple(rect), drawing["seqno"] + 1, behind_text=True)
        xml = (
            f'<w:pict {namespace}><v:shape id="pdfdocx_p{page.number}_vector_{index}" '
            f'style="{style}" coordsize="{max(1,round(rect.width*100))},{max(1,round(rect.height*100))}" '
            f'path="{path}" filled="{"t" if fill else "f"}" stroked="{"t" if stroke else "f"}" '
            f'fillcolor="{color(fill) if fill else "#FFFFFF"}" '
            f'strokecolor="{color(stroke) if stroke else "#000000"}" strokeweight="{drawing.get("width", 1)}pt">'
            f'<v:fill opacity="{(drawing.get("fill_opacity") or 0) * opacity * 100:.2f}%"/>'
            f'<v:stroke opacity="{(drawing.get("stroke_opacity") or 0) * opacity * 100:.2f}%"/>'
            '</v:shape></w:pict>'
        )
        anchor.add_run()._r.append(parse_xml(xml))

    image_order = iter(index + 1 for index, (kind, _) in enumerate(page.get_bboxlog()) if kind in ("fill-image", "fill-shade"))
    for index, block in enumerate(page.get_text("dict", clip=fitz.INFINITE_RECT())["blocks"]):
        if block.get("type") != 1:
            continue
        order = next(image_order)
        if not fitz.Rect(block["bbox"]).intersects(page.rect):
            continue
        pixmap = fitz.Pixmap(block["image"])
        if block.get("mask"):
            pixmap = fitz.Pixmap(pixmap, fitz.Pixmap(block["mask"]))
        if pixmap.n - pixmap.alpha > 3:
            pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
        image_bytes = pixmap.tobytes("png")
        ocr_blocks = [item for item in blocks if item.background_color is not None]
        if ocr_blocks:
            from PIL import Image, ImageDraw

            image = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
            painter = ImageDraw.Draw(image)
            inverse = ~fitz.Matrix(block["transform"])
            regions = []
            for item in ocr_blocks:
                region = fitz.Rect(item.bbox)
                for index, (previous, background) in enumerate(regions):
                    if (
                        background == item.background_color
                        and abs(previous.y0 - region.y0) < 1
                        and abs(previous.y1 - region.y1) < 1
                        and 0 <= region.x0 - previous.x1 < item.font_size * 2
                    ):
                        regions[index] = (previous | region, background)
                        break
                else:
                    regions.append((region, item.background_color))
            for region, background in regions:
                region = (region + (-2, -2, 2, 2)) & fitz.Rect(block["bbox"])
                if region.is_empty:
                    continue
                region = region * inverse
                painter.rectangle(
                    (max(0, region.x0 * image.width), max(0, region.y0 * image.height),
                     min(image.width, region.x1 * image.width), min(image.height, region.y1 * image.height)),
                    fill=f"#{background:06X}",
                )
            stream = io.BytesIO()
            image.save(stream, format="PNG")
            image_bytes = stream.getvalue()
        if not pixmap.alpha:
            from PIL import Image

            stream = io.BytesIO()
            Image.open(io.BytesIO(image_bytes)).convert("RGB").save(
                stream, format="JPEG", quality=95, subsampling=0,
            )
            image_bytes = stream.getvalue()
        relationship, _ = doc.part.get_or_add_image(io.BytesIO(image_bytes))
        x0, y0, x1, y1 = block["bbox"]
        cx, cy = round((x1 - x0) * 12700), round((y1 - y0) * 12700)
        anchor.add_run()._r.append(parse_xml(
            f'<w:drawing {nsdecls("w", "r", "wp", "a", "pic")}>'
            f'<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
            f'relativeHeight="{order}" behindDoc="1" locked="0" layoutInCell="1" allowOverlap="1">'
            '<wp:simplePos x="0" y="0"/>'
            f'<wp:positionH relativeFrom="page"><wp:posOffset>{round(x0 * 12700)}</wp:posOffset></wp:positionH>'
            f'<wp:positionV relativeFrom="page"><wp:posOffset>{round(y0 * 12700)}</wp:posOffset></wp:positionV>'
            f'<wp:extent cx="{cx}" cy="{cy}"/><wp:wrapNone/>'
            f'<wp:docPr id="{doc.part.next_id}" name="pdfdocx_p{page.number}_image_{index}"/>'
            '<wp:cNvGraphicFramePr/><a:graphic>'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic><pic:nvPicPr><pic:cNvPr id="0" name="image"/><pic:cNvPicPr/></pic:nvPicPr>'
            f'<pic:blipFill><a:blip r:embed="{relationship}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
            f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
            '</a:graphicData></a:graphic></wp:anchor></w:drawing>'
        ))


def _build_docx_with_native_layout(
    blocks: list[NativeTextBlock],
    pdf_bytes: Optional[bytes] = None,
    password: Optional[str] = None,
) -> bytes:
    if not blocks and not pdf_bytes:
        raise DocxBuildError("native layout has no text blocks")

    layout_blocks = blocks if pdf_bytes else _layout_native_blocks(blocks)
    page_width = max((block.page_width for block in layout_blocks), default=595.0)
    page_height = max((block.page_height for block in layout_blocks), default=842.0)

    doc = Document()
    section = doc.sections[0]
    section.page_width = Pt(page_width)
    section.page_height = Pt(page_height)
    section.top_margin = Pt(0)
    section.bottom_margin = Pt(0)
    section.left_margin = Pt(0)
    section.right_margin = Pt(0)

    by_page: dict[int, list[NativeTextBlock]] = {}
    for block in layout_blocks:
        by_page.setdefault(block.page, []).append(block)

    for page, page_blocks in by_page.items():
        merged = []
        for block in sorted(page_blocks, key=lambda item: (item.bbox[1], item.bbox[0])):
            if block.background_color is not None and block.kind == "text" and not block.rotation:
                while True:
                    previous = next((item for item in merged
                                     if item.background_color is not None and item.kind == "text" and not item.rotation
                                     and min(item.bbox[2], block.bbox[2]) > max(item.bbox[0], block.bbox[0])
                                     and min(item.bbox[3], block.bbox[3]) > max(item.bbox[1], block.bbox[1])), None)
                    if previous is None:
                        break
                    merged.remove(previous)
                    block = replace(previous,
                                    bbox=(min(previous.bbox[0], block.bbox[0]), min(previous.bbox[1], block.bbox[1]),
                                          max(previous.bbox[2], block.bbox[2]), max(previous.bbox[3], block.bbox[3])),
                                    text=previous.text + "\n" + block.text)
            merged.append(block)
        by_page[page] = merged

    pdf = None
    if pdf_bytes:
        import fitz
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        if password and pdf.needs_pass:
            if not pdf.authenticate(password):
                raise ValueError("Invalid PDF password")
    shape_index = 10000
    navigation_pages = set()
    link_anchors = {}
    target_bookmarks = {}
    for block in layout_blocks:
        if block.link_page:
            candidates = [item for item in by_page.get(block.link_page, []) if item.role not in ("header", "footer")]
            x, y = block.link_position or (0, 0)
            if candidates and (x or y):
                target = min(candidates, key=lambda item: math.hypot(max(item.bbox[0]-x, 0, x-item.bbox[2]), max(item.bbox[1]-y, 0, y-item.bbox[3])))
                name = f"pdfdocx_{target.block_id}"
                target_bookmarks[target.block_id] = name
            else:
                name = f"pdfdocx_page_{block.link_page}"
                navigation_pages.add(block.link_page)
            link_anchors[block.block_id] = name
    outline_levels = {}
    if pdf:
        for level, _title, target_page, destination in pdf.get_toc(simple=False):
            candidates = [block for block in by_page.get(target_page, []) if block.role not in ("header", "footer")]
            headings = [block for block in candidates if block.role == "heading"]
            candidates = headings or candidates
            if candidates:
                target_y = destination.get("to", fitz.Point(0, 0)).y
                target = min(candidates, key=lambda item: abs(item.bbox[1] - target_y))
                outline_levels[target.block_id] = max(0, min(8, level - 1))
    first_page = True
    for page in range(1, len(pdf) + 1) if pdf else sorted(by_page):
        if not first_page:
            section = doc.add_section(WD_SECTION_START.NEW_PAGE)
        first_page = False
        page_scale = 1.0
        anchor = doc.add_paragraph()
        anchor.paragraph_format.space_after = Pt(0)
        anchor.paragraph_format.space_before = Pt(0)
        anchor.paragraph_format.line_spacing = Pt(1)
        if page in navigation_pages:
            anchor._p.append(parse_xml(f'<w:bookmarkStart {nsdecls("w")} w:id="{page}" w:name="pdfdocx_page_{page}"/>'))
            anchor._p.append(parse_xml(f'<w:bookmarkEnd {nsdecls("w")} w:id="{page}"/>'))
        if pdf:
            source_page = pdf[page - 1]
            page_scale = min(1.0, 1584 / max(source_page.rect.width, source_page.rect.height))
            section.page_width = Pt(source_page.rect.width * page_scale)
            section.page_height = Pt(source_page.rect.height * page_scale)
            _add_native_graphics(doc, anchor, source_page, by_page.get(page, []))
            label_cells = {}
            drawings = source_page.get_drawings()
            for drawing in drawings:
                items = drawing.get("items", [])
                if len(items) != 1 or items[0][0] not in ("re", "qu"):
                    continue
                cell = items[0][1]
                if items[0][0] == "qu":
                    if len({point.x for point in cell}) != 2 or len({point.y for point in cell}) != 2:
                        continue
                    cell = cell.rect
                members = [item for item in by_page.get(page, []) if cell.contains(fitz.Rect(item.bbox))]
                for label in members:
                    if label.kind != "text" or label.rotation or not cell.contains(fitz.Rect(label.bbox)):
                        continue
                    previous = label_cells.get(label.block_id)
                    if previous is None or cell.get_area() < previous[0].get_area():
                        label_cells[label.block_id] = (cell, members)
        placed_blocks = []
        for block in sorted(by_page.get(page, []), key=lambda item: (item.bbox[1], item.bbox[0])):
            centered = False
            if pdf:
                cell_data = label_cells.get(block.block_id)
                if cell_data is not None and len(cell_data[1]) == 1:
                    x0, y0, x1, y1 = block.bbox
                    block = replace(block, bbox=(x0, y0, max(x1, cell_data[0].x1 - 1), y1))
                try:
                    block = _fit_native_block(block)
                except DocxBuildError:
                    x0, y0, x1, y1 = block.bbox
                    if cell_data is None:
                        if block.kind != "text" or block.rotation:
                            raise
                        edges = [drawing["rect"].x0 - 1 for drawing in drawings if "rect" in drawing
                                 and drawing["rect"].x0 >= x1 and drawing["rect"].y0 < y1 and drawing["rect"].y1 > y0]
                        columns = [item for item in by_page.get(page, []) if item.kind == "text"
                                   and item.role not in ("header", "footer")
                                   and item.block_id != block.block_id and item.block_id not in label_cells
                                   and item.bbox[0] <= x0 + 1 and item.bbox[2] >= x1]
                        column_right = min(columns, key=lambda item: max(item.bbox[1] - y1, y0 - item.bbox[3], 0)).bbox[2] if columns else source_page.rect.width - 1
                        edges.append(column_right)
                        edges.extend(image["bbox"][0] - 1 for image in source_page.get_image_info()
                                     if image["bbox"][0] >= x1 and image["bbox"][1] < y1 and image["bbox"][3] > y0)
                        right = min(edges + [item.bbox[0] - 1 for item in by_page.get(page, [])
                                    if item.bbox[0] >= x1 and item.bbox[1] < y1 and item.bbox[3] > y0])
                        x1, bottom = max(x1, right), y1
                    else:
                        original = cell_data[1][0]
                        if len(cell_data[1]) == 1 and abs((original.bbox[0] + original.bbox[2]) / 2 - (cell_data[0].x0 + cell_data[0].x1) / 2) < block.font_size:
                            x0, x1 = cell_data[0].x0 + 1, cell_data[0].x1 - 1
                            centered = True
                        bottom = min([cell_data[0].y1 - 1] + [item.bbox[1] - 1 for item in cell_data[1]
                                     if item.bbox[1] >= y1 and item.bbox[0] < x1 and item.bbox[2] > x0])
                    try:
                        block = _fit_native_block(replace(block, bbox=(x0, y0, x1, max(y1, bottom))))
                    except DocxBuildError:
                        if cell_data is not None:
                            edges = [cell_data[0].x1 - 1]
                            edges.extend(item.bbox[0] - 1 for item in cell_data[1]
                                         if item.bbox[0] >= x1 and item.bbox[1] < max(y1, bottom) and item.bbox[3] > y0)
                            edges.extend(drawing["rect"].x0 - 1 for drawing in drawings if "rect" in drawing
                                         and drawing["rect"].x0 >= x1 and drawing["rect"].y0 < max(y1, bottom) and drawing["rect"].y1 > y0)
                            edges.extend(image["bbox"][0] - 1 for image in source_page.get_image_info()
                                         if image["bbox"][0] >= x1 and image["bbox"][1] < max(y1, bottom) and image["bbox"][3] > y0)
                            right = min(edges)
                            if right <= x1:
                                raise
                            block = _fit_native_block(replace(block, bbox=(x0, y0, right, max(y1, bottom))))
                        elif y1 - y0 > block.font_size * 1.5:
                            raise
                        else:
                            obstacles = [fitz.Rect(item.bbox) for item in by_page.get(page, []) + placed_blocks]
                            obstacles.extend(drawing["rect"] for drawing in drawings if "rect" in drawing)
                            obstacles.extend(fitz.Rect(image["bbox"]) for image in source_page.get_image_info())
                            top = max([1] + [rect.y1 + 1 for rect in obstacles
                                             if rect.y1 <= y0 and rect.x0 < x1 and rect.x1 > x0])
                            if top >= y0:
                                raise
                            while y0 > top:
                                y0 = max(top, y0 - block.font_size)
                                try:
                                    block = _fit_native_block(replace(block, bbox=(x0, y0, x1, y1)))
                                    break
                                except DocxBuildError:
                                    if y0 == top:
                                        raise
            placed_blocks.append(block)
            shape_index += 1
            anchor.add_run()._r.append(_textbox_xml(block, shape_index, link_anchors.get(block.block_id), outline_levels.get(block.block_id), target_bookmarks.get(block.block_id), centered=centered))

        if page_scale < 1:
            for node in anchor._p.iter():
                if node.tag == qn("wp:posOffset"):
                    node.text = str(round(int(node.text) * page_scale))
                elif node.tag in (qn("wp:extent"), qn("a:ext")):
                    for attribute in ("cx", "cy"):
                        node.set(attribute, str(round(int(node.get(attribute)) * page_scale)))
                elif node.tag in (qn("w:sz"), qn("w:szCs")):
                    node.set(qn("w:val"), str(max(2, round(int(node.get(qn("w:val"))) * page_scale))))
                elif node.tag in (qn("w:spacing"), qn("w:ind"), qn("w:tab")):
                    for attribute in ("line", "before", "after", "left", "hanging", "pos"):
                        value = node.get(qn(f"w:{attribute}"))
                        if value is not None:
                            node.set(qn(f"w:{attribute}"), str(round(int(value) * page_scale)))
                for attribute in ("style", "strokeweight"):
                    value = node.get(attribute)
                    if value:
                        node.set(attribute, re.sub(r"(-?\d+(?:\.\d+)?)pt",
                                 lambda match: f"{float(match[1]) * page_scale:.2f}pt", value))

    if pdf:
        pdf.close()

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _build_docx_with_python_docx(
    text_pages: Optional[List[str]],
    title: Optional[str],
    docling_md: Optional[str],
    images: Optional[List[Tuple[bytes, str]]],
    math_latex: Optional[str],
    tables: Optional[List[List[List[str]]]],
) -> bytes:
    doc = Document()
    if title:
        doc.add_heading(title, level=1)

    if docling_md:
        lines = docling_md.splitlines()
        i = 0
        in_code_block = False
        code_lines: List[str] = []
        while i < len(lines):
            line = lines[i].rstrip("\n")

            if FENCED_CODE_RE.match(line):
                if in_code_block:
                    paragraph = doc.add_paragraph()
                    run = paragraph.add_run("\n".join(code_lines))
                    run.font.name = "Courier New"
                    in_code_block = False
                    code_lines = []
                else:
                    in_code_block = True
                    code_lines = []
                i += 1
                continue

            if in_code_block:
                code_lines.append(line)
                i += 1
                continue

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

        if in_code_block and code_lines:
            paragraph = doc.add_paragraph()
            run = paragraph.add_run("\n".join(code_lines))
            run.font.name = "Courier New"

    elif text_pages:
        for idx, page_text in enumerate(text_pages, start=1):
            doc.add_heading(f"Страница {idx}", level=2)
            paragraph = doc.add_paragraph(page_text or "")
            if idx < len(text_pages):
                paragraph.add_run().add_break(WD_BREAK.PAGE)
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
    return buffer.getvalue()


def build_docx_base64(
    text_pages: Optional[List[str]],
    title: Optional[str] = None,
    docling_md: Optional[str] = None,
    images: Optional[List[Tuple[bytes, str]]] = None,
    math_latex: Optional[str] = None,
    tables: Optional[List[List[List[str]]]] = None,
    pdf_bytes: Optional[bytes] = None,
    password: Optional[str] = None,
    engine: str = "auto",
    reference_docx: Optional[str] = None,
    layout_blocks: Optional[List[NativeTextBlock]] = None,
) -> str:
    """
    Создает DOCX из PDF bytes, Docling Markdown или OCR текста.

    Engines:
    - auto: pdf2docx for native PDFs, then Pandoc Markdown, then python-docx.
    - layout: pdf2docx only, best visual fidelity for text PDFs.
    - semantic: Pandoc Markdown, then python-docx fallback.
    - python-docx: always use the internal fallback renderer.
    """
    normalized_engine = engine.lower().strip()
    if normalized_engine not in {"auto", "layout", "semantic", "python-docx"}:
        raise ValueError(
            "engine must be one of: auto, layout, semantic, python-docx"
        )

    if normalized_engine in {"auto", "layout"} and layout_blocks is not None:
        return base64.b64encode(
            _build_docx_with_native_layout(layout_blocks, pdf_bytes, password)
        ).decode("utf-8")

    has_editable_math = bool(math_latex and math_latex.strip())
    if normalized_engine in {"auto", "layout"} and pdf_bytes and not has_editable_math:
        try:
            return base64.b64encode(
                _build_docx_with_pdf2docx(pdf_bytes, password=password)
            ).decode("utf-8")
        except DocxBuildError:
            if normalized_engine == "layout":
                raise

    if normalized_engine in {"auto", "semantic"} and docling_md:
        try:
            return base64.b64encode(
                _build_docx_with_pandoc(
                    _append_math_to_markdown(docling_md, math_latex),
                    title=title,
                    reference_docx=reference_docx,
                )
            ).decode("utf-8")
        except DocxBuildError:
            pass

    docx_bytes = _build_docx_with_python_docx(
        text_pages=text_pages,
        title=title,
        docling_md=docling_md,
        images=images,
        math_latex=math_latex,
        tables=tables,
    )
    return base64.b64encode(docx_bytes).decode("utf-8")
