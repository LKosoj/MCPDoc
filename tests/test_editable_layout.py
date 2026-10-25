import io
import re
import zipfile

import fitz
from PIL import Image

from pdf_docx_mcp.docx_gen import _build_docx_with_native_layout, _fit_native_block
from pdf_docx_mcp.native_layout import (
    NativeTextBlock,
    _sort_reading_order,
    _split_independent_lines,
    extract_native_text_blocks,
)


def _png(color="red"):
    image = Image.new("RGB", (80, 50), color)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def _styled_pdf():
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    page.insert_text((40, 30), "Running header", fontname="helv", fontsize=9)
    page.insert_text((40, 70), "Bold red", fontname="hebo", fontsize=16, color=(1, 0, 0))
    page.insert_text((40, 105), "Italic blue", fontname="heit", fontsize=12, color=(0, 0, 1))
    page.insert_text((40, 760), "Figure 1: genuine caption", fontsize=10)
    page.insert_textbox(fitz.Rect(40, 170, 270, 250), "Left column text", fontsize=11)
    page.insert_textbox(fitz.Rect(330, 170, 560, 250), "Right column text", fontsize=11)
    page.draw_rect(fitz.Rect(300, 300, 500, 400), color=(0, 1, 0), fill=(0.8, 0.9, 0.8))
    page.insert_image(fitz.Rect(60, 300, 140, 350), stream=_png())
    page2 = doc.new_page(width=420, height=560)
    page2.insert_text((30, 40), "Second sheet", fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


def _xml(docx):
    with zipfile.ZipFile(io.BytesIO(docx)) as archive:
        return archive.read("word/document.xml").decode("utf-8")


def test_extract_keeps_styles_headers_footers_columns_and_page_sizes():
    blocks = extract_native_text_blocks(_styled_pdf())
    texts = [block.text for block in blocks]
    assert "Running header" in texts
    assert "Figure 1: genuine caption" in texts
    assert "Left column text" in texts and "Right column text" in texts
    assert any(block.bold and block.font_color == 0xFF0000 for block in blocks)
    assert any(block.italic and block.font_color == 0x0000FF for block in blocks)
    pages = {block.page: (block.page_width, block.page_height) for block in blocks}
    assert pages[1] == (600.0, 800.0)
    assert pages[2] == (420.0, 560.0)


def test_reading_order_groups_two_columns_before_next_page():
    blocks = [
        NativeTextBlock("right", 1, (330, 100, 560, 130), "Right"),
        NativeTextBlock("left", 1, (40, 100, 270, 130), "Left"),
        NativeTextBlock("next", 2, (30, 40, 300, 70), "Next page"),
    ]
    assert [block.block_id for block in _sort_reading_order(blocks)] == ["left", "right", "next"]


def test_ocr_fragments_join_within_a_line_but_keep_columns_separate():
    lines = []
    for bbox, text in [
        ((40, 90, 85, 105), "This is"),
        ((95, 90, 240, 105), "a scanned document."),
        ((335, 90, 500, 105), "Right column."),
    ]:
        lines.append({"bbox": bbox, "spans": [{"bbox": bbox, "text": text, "font": "GlyphLessFont", "size": 12}]})
    result = _split_independent_lines({"lines": lines}, 600)
    assert len(result) == 2
    assert result[0][1] == "This is\na scanned document."
    assert result[1][1] == "Right column."


def test_native_docx_contains_independent_textboxes_vector_and_png_inside_runs():
    pdf = _styled_pdf()
    blocks = extract_native_text_blocks(pdf)
    xml = _xml(_build_docx_with_native_layout(blocks, pdf))
    assert xml.count("<wps:txbx") >= 6
    assert "pic:blipFill" in xml
    assert "_vector_" in xml
    assert "_image_" in xml
    assert xml.count("<w:r><w:pict") >= 1
    assert xml.count("<w:r><w:drawing") >= 1
    assert "Image" not in xml


def test_native_docx_writes_font_family_color_bold_italic_and_bbox_style():
    block = NativeTextBlock(
        "styled", 1, (40, 60, 240, 100), "Жирный курсив",
        font_name="Times New Roman", font_color=0x123456, bold=True, italic=True,
        font_size=14, page_width=600, page_height=800,
    )
    xml = _xml(_build_docx_with_native_layout([block]))
    assert 'w:ascii="Times New Roman"' in xml
    assert 'w:color w:val="123456"' in xml
    assert "<w:b/>" in xml and "<w:i/>" in xml
    assert '<wp:posOffset>508000</wp:posOffset>' in xml
    assert '<wp:posOffset>762000</wp:posOffset>' in xml


def test_rotated_text_keeps_direction_dimensions_and_editable_text():
    from dataclasses import replace
    from lxml import etree

    for pdf_rotation in (0, 90, 180, 270):
        doc = fitz.open()
        page = doc.new_page(width=400, height=400)
        page.insert_text((200, 200), '(continued)', fontsize=8, rotate=pdf_rotation)
        source = doc.tobytes()
        blocks = extract_native_text_blocks(source)
        assert len(blocks) == 1
        block = replace(blocks[0], text='(продолжение)')
        assert block.rotation == (-pdf_rotation) % 360
        fitted = _fit_native_block(block)
        assert fitted.bbox == block.bbox and fitted.font_size >= 4
        root = etree.fromstring(_xml(_build_docx_with_native_layout([block], source)).encode())
        ns = {'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
              'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
              'v': 'urn:schemas-microsoft-com:vml',
              'wps': 'http://schemas.microsoft.com/office/word/2010/wordprocessingShape'}
        transform = root.find('.//a:xfrm', ns)
        assert int(transform.get('rot', '0')) == (10800000 if block.rotation == 180 else 0)
        fallback = root.find('.//v:rect', ns)
        if block.rotation in (90, 270):
            assert root.find('.//wps:bodyPr', ns).get('vert') == ('vert' if block.rotation == 90 else 'vert270')
            assert 'layout-flow:vertical;' in fallback.find('v:textbox', ns).get('style')
        elif block.rotation == 180:
            assert 'rotation:180;' in fallback.get('style')
        assert root.xpath('count(//w:t[text()="(продолжение)"])', namespaces=ns) == 2


def test_rotated_text_direction_survives_pdf_export(tmp_path):
    import shutil
    import subprocess
    import pytest

    libreoffice = shutil.which('libreoffice')
    if not libreoffice:
        pytest.skip('LibreOffice is required for PDF export')
    doc = fitz.open()
    page = doc.new_page(width=400, height=400)
    page.insert_text((100, 200), 'continued', fontsize=8, rotate=90)
    page.insert_text((250, 100), 'continuation', fontsize=8, rotate=270)
    source = doc.tobytes()
    path = tmp_path / 'rotated.docx'
    path.write_bytes(_build_docx_with_native_layout(extract_native_text_blocks(source), source))
    subprocess.run([libreoffice, f'-env:UserInstallation={(tmp_path / "profile").as_uri()}',
                    '--headless', '--convert-to', 'pdf', '--outdir', str(tmp_path), str(path)],
                   check=True, capture_output=True, timeout=60)
    with fitz.open(tmp_path / 'rotated.pdf') as exported:
        assert len(exported) == 1
        lines = [line for block in exported[0].get_text('dict')['blocks'] if block['type'] == 0
                 for line in block['lines']]
        directions = {''.join(span['text'] for span in line['spans']): line['dir'] for line in lines}
        assert directions['continued'] == (0, -1)
        assert directions['continuation'] == (0, 1)


def test_fit_long_russian_translation_only_reduces_font_size():
    block = NativeTextBlock(
        "long", 1, (40, 60, 180, 110), "Очень длинный русский перевод, который должен уместиться",
        font_size=14, page_width=600, page_height=800,
    )
    fitted = _fit_native_block(block)
    assert fitted.font_size < block.font_size
    assert fitted.bbox == block.bbox
    assert fitted.page_width == block.page_width and fitted.page_height == block.page_height


def test_caption_remains_text_and_graphics_have_no_service_label():
    pdf = _styled_pdf()
    blocks = extract_native_text_blocks(pdf)
    xml = _xml(_build_docx_with_native_layout(blocks, pdf))
    assert "Figure 1: genuine caption" in xml
    assert "Изображение" not in xml
    assert not re.search(r">\s*Image\s*<", xml)


def test_second_page_size_is_written_as_separate_section():
    pdf = _styled_pdf()
    blocks = extract_native_text_blocks(pdf)
    xml = _xml(_build_docx_with_native_layout(blocks, pdf))
    assert xml.count("<w:sectPr") >= 2
    assert 'w:w="12000" w:h="16000"' in xml
    assert 'w:w="8400" w:h="11200"' in xml


def test_word_compatibility_keeps_text_in_both_supported_shape_formats():
    from lxml import etree

    source = _styled_pdf()
    root = etree.fromstring(_xml(_build_docx_with_native_layout(extract_native_text_blocks(source), source)).encode())
    ns = {
        'mc': 'http://schemas.openxmlformats.org/markup-compatibility/2006',
        'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
        'v': 'urn:schemas-microsoft-com:vml',
    }
    alternatives = root.findall('.//mc:AlternateContent', ns)
    assert alternatives
    for alternative in alternatives:
        choice = alternative.find('mc:Choice', ns)
        fallback = alternative.find('mc:Fallback', ns)
        modern_text = ''.join(choice.find('.//w:txbxContent', ns).itertext())
        legacy_text = ''.join(fallback.find('.//w:txbxContent', ns).itertext())
        assert modern_text and modern_text == legacy_text
        assert choice.get('Requires') == 'wps'
        assert fallback.find('.//v:textbox/w:txbxContent', ns) is not None
    graphics = root.xpath('//v:shape | //v:rect[not(v:textbox)]', namespaces=ns)
    assert graphics
    for graphic in graphics:
        assert int(re.search(r'z-index:(-?\d+)', graphic.get('style'))[1]) < 0


def test_quadrilateral_exports_as_editable_shape():
    from lxml import etree

    doc = fitz.open()
    page = doc.new_page(width=200, height=200)
    page.draw_quad(fitz.Quad((20, 20), (20, 120), (120, 20), (120, 120)), color=(1, 0, 0))
    assert page.get_drawings()[0]['items'][0][0] == 'qu'
    root = etree.fromstring(_xml(_build_docx_with_native_layout([], doc.tobytes())).encode())
    shapes = root.xpath('//v:shape[@path]', namespaces={'v': 'urn:schemas-microsoft-com:vml'})
    assert len(shapes) == 1
    assert shapes[0].get('path') == 'm0,0l0,10000,10000,10000,10000,0xe'


def test_gradient_and_photo_keep_source_paint_order():
    from lxml import etree

    doc = fitz.open()
    page = doc.new_page(width=200, height=200)
    shade = doc.get_new_xref()
    doc.update_object(shade,
        '<< /ShadingType 2 /ColorSpace /DeviceRGB /Coords [0 0 200 0] '
        '/Function << /FunctionType 2 /Domain [0 1] /C0 [1 0 0] '
        '/C1 [0 0 1] /N 1 >> /Extend [true true] >>')
    resources = int(doc.xref_get_key(page.xref, 'Resources')[1].split()[0])
    doc.xref_set_key(resources, 'Shading', f'<< /Sh0 {shade} 0 R >>')
    page.insert_image(fitz.Rect(20, 20, 120, 120), stream=_png('green'))
    content = page.get_contents()[0]
    doc.update_stream(content, b'q 0 0 200 200 re W n /Sh0 sh Q\n' + doc.xref_stream(content))
    assert [kind for kind, _ in page.get_bboxlog()] == ['fill-shade', 'fill-image']
    root = etree.fromstring(_xml(_build_docx_with_native_layout([], doc.tobytes())).encode())
    images = root.xpath('//wp:anchor[@behindDoc="1"]', namespaces={'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing'})
    assert len(images) == 2
    orders = [int(image.get('relativeHeight')) for image in images]
    assert orders[0] < orders[1]


def test_transparent_photo_stays_above_background_with_expanded_paint_bounds(monkeypatch):
    from lxml import etree

    doc = fitz.open()
    page = doc.new_page(width=200, height=200)
    page.insert_image(fitz.Rect(20, 20, 120, 120), stream=_png('red'))
    photo = Image.new('RGBA', (80, 50), (0, 0, 0, 0))
    photo.paste('green', (20, 10, 60, 40))
    stream = io.BytesIO()
    photo.save(stream, format='PNG')
    page.insert_image(fitz.Rect(20, 20, 120, 120), stream=stream.getvalue())
    source = doc.tobytes()
    original = fitz.Page.get_bboxlog

    def expanded_background_bounds(self, *args, **kwargs):
        entries = original(self, *args, **kwargs)
        first_image = next(i for i, item in enumerate(entries) if item[0] == 'fill-image')
        kind, bounds = entries[first_image]
        x0, y0, x1, y1 = bounds
        entries[first_image] = (kind, (x0-1, y0-1, x1+1, y1+1))
        return entries

    monkeypatch.setattr(fitz.Page, 'get_bboxlog', expanded_background_bounds)
    root = etree.fromstring(_xml(_build_docx_with_native_layout([], source)).encode())
    ns = {'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing'}
    images = root.xpath('//wp:anchor[@behindDoc="1"]', namespaces=ns)
    assert len(images) == 2
    orders = [int(image.get('relativeHeight')) for image in images]
    assert orders[0] < orders[1]


def test_scan_background_is_explicitly_behind_editable_text():
    from lxml import etree
    from pdf_docx_mcp.native_layout import NativeTextBlock

    doc = fitz.open()
    page = doc.new_page(width=200, height=200)
    page.insert_image(page.rect, stream=_png('white'))
    blocks = [NativeTextBlock('text', 1, (20, 20, 120, 50), 'Visible text',
                             page_width=200, page_height=200, background_color=0xFFFFFF)]
    root = etree.fromstring(_xml(_build_docx_with_native_layout(blocks, doc.tobytes())).encode())
    ns = {'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing',
          'pic': 'http://schemas.openxmlformats.org/drawingml/2006/picture'}
    images = root.xpath('//wp:anchor[.//pic:pic]', namespaces=ns)
    texts = root.xpath('//wp:anchor[not(.//pic:pic)]', namespaces=ns)
    assert len(images) == len(texts) == 1
    assert images[0].get('behindDoc') == '1'
    assert texts[0].get('behindDoc') == '0'
    assert images[0].find('wp:extent', ns).get('cx') == str(200 * 12700)
    assert images[0].find('wp:extent', ns).get('cy') == str(125 * 12700)
    assert all(node.find('wp:positionH', ns).get('relativeFrom') == 'page' for node in images + texts)
    assert all(node.find('wp:positionV', ns).get('relativeFrom') == 'page' for node in images + texts)


def test_overlapping_ocr_heading_fragments_share_one_textbox():
    from lxml import etree

    doc = fitz.open()
    doc.new_page(width=900, height=1200)
    blocks = [NativeTextBlock('label', 1, (650, 400, 850, 444), 'СУЩЕСТВО', font_size=40, background_color=0xFFFFFF),
              NativeTextBlock('number', 1, (815, 402, 846, 444), '3', font_size=40, background_color=0xFFFFFF)]
    root = etree.fromstring(_xml(_build_docx_with_native_layout(blocks, doc.tobytes())).encode())
    ns = {'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing',
          'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    anchors = root.findall('.//wp:anchor', ns)
    assert len(anchors) == 1
    assert ''.join(anchors[0].xpath('.//w:t/text()', namespaces=ns)) == 'СУЩЕСТВО 3'


def test_oversized_pdf_is_scaled_to_word_page_limit_with_text_and_images():
    from lxml import etree

    doc = fitz.open()
    page = doc.new_page(width=1912, height=2612)
    page.insert_image(page.rect, stream=_png('white'))
    blocks = [NativeTextBlock('text', 1, (100, 2300, 600, 2400), 'Bottom text',
                             font_size=30, page_width=1912, page_height=2612)]
    root = etree.fromstring(_xml(_build_docx_with_native_layout(blocks, doc.tobytes())).encode())
    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
          'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing'}
    size = root.find('.//w:pgSz', ns)
    width = int(size.get('{%s}w' % ns['w']))
    height = int(size.get('{%s}h' % ns['w']))
    assert max(width, height) <= 31680
    assert abs(width / height - 1912 / 2612) < 0.001
    for anchor in root.findall('.//wp:anchor', ns):
        y = int(anchor.find('wp:positionV/wp:posOffset', ns).text)
        cy = int(anchor.find('wp:extent', ns).get('cy'))
        assert y + cy <= height * 635


def test_ocr_fragments_at_same_left_edge_do_not_create_zero_width_box():
    doc = fitz.open()
    doc.new_page(width=1929, height=2617)
    blocks = [NativeTextBlock('dash', 1, (917.18634, 327.4, 972, 356.6), '—', font_size=39.8, background_color=0xFFFFFF),
              NativeTextBlock('paragraph', 1, (917.18646, 325.2, 1605, 397),
                              'А до этого какие-то проблемы с чудовищами случались? — Бывали иногда!', font_size=39.8, background_color=0xFFFFFF)]
    assert _xml(_build_docx_with_native_layout(blocks, doc.tobytes())).count('<wps:txbx>') == 1
