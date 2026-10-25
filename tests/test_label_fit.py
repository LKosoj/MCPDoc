import io
import zipfile

import fitz
import pytest
from lxml import etree

from pdf_docx_mcp.docx_gen import _build_docx_with_native_layout
from pdf_docx_mcp.native_layout import NativeTextBlock


@pytest.mark.parametrize("translation", ["ЖИВОТНОЕ", "ПАРНОКОПЫТНОЕ"])
def test_translated_trait_uses_cell_width_despite_overlapping_paragraph_bounds(translation):
    pdf = fitz.open()
    page = pdf.new_page(width=603, height=783)
    page.draw_rect((374.446, 640.661, 400.446, 651.06), fill=(.367, 0, 0), color=None)
    blocks = [
        NativeTextBlock('stats', 1, (326.25, 642.672, 489.202, 709.872),
                        'N\nPerception +8; low-light vision\nSkills Acrobatics +5, Athletics +8, Survival +8',
                        font_size=9, font_name='Times New Roman'),
        NativeTextBlock('p0010_b00261', 1, (377.7727, 642.672, 397.1208, 650.393),
                        translation, font_size=7, font_name='Times New Roman', bold=True, font_color=0xFFFFFF),
    ]
    result = _build_docx_with_native_layout(blocks, pdf.tobytes())
    with zipfile.ZipFile(io.BytesIO(result)) as archive:
        root = etree.fromstring(archive.read('word/document.xml'))
    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
          'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing'}
    label = root.xpath('//wp:anchor[.//w:t[text()=$translation]]', namespaces=ns, translation=translation)[0]
    width = int(label.find('wp:extent', ns).get('cx')) / 12700
    left = int(label.find('wp:positionH/wp:posOffset', ns).text) / 12700
    assert width > 19.349
    assert 374.446 <= left and left + width <= 400.446


def test_long_translated_label_can_shrink_below_three_points():
    from pdf_docx_mcp.docx_gen import _fit_native_block

    block = NativeTextBlock('label', 1, (10, 10, 29.35, 17.72), 'ЖИВОТНОЕ',
                            font_size=7, font_name='Times New Roman', bold=True)
    fitted = _fit_native_block(block)
    assert 1 <= fitted.font_size < 3
    assert fitted.text == block.text and fitted.bbox == block.bbox


def test_tight_label_uses_full_text_at_one_point():
    from pdf_docx_mcp.docx_gen import _fit_native_block

    block = NativeTextBlock('label', 1, (10, 10, 18, 17), 'ЖИВОТНОЕ',
                            font_size=7, font_name='Times New Roman', bold=True)
    fitted = _fit_native_block(block)
    assert fitted.font_size == 1.0
    assert fitted.text == block.text
