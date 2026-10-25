import base64
import io
import zipfile

import fitz
import pytest
from PIL import Image, ImageDraw
from lxml import etree

from pdf_docx_mcp import server
from pdf_docx_mcp.docx_gen import DocxBuildError, build_docx_base64, _build_docx_with_native_layout
from pdf_docx_mcp.native_layout import NativeTextBlock, extract_native_text_blocks
from pdf_docx_mcp.llm_translate import TextBlockForTranslation, TranslationConfig, translate_text_blocks


def _pdf(*, blank=False, image=False):
    doc = fitz.open()
    page = doc.new_page(width=400, height=500)
    if not blank:
        page.insert_text((30, 60), "Native text", fontsize=12)
    if image:
        image_data = io.BytesIO()
        Image.new("RGB", (80, 60), "red").save(image_data, format="PNG")
        page.insert_image(fitz.Rect(40, 100, 120, 160), stream=image_data.getvalue())
    data = doc.tobytes()
    doc.close()
    return data


def _xml(docx):
    with zipfile.ZipFile(io.BytesIO(docx)) as archive:
        return archive.read("word/document.xml").decode()


def test_native_extraction_api_keeps_native_background_none():
    blocks = extract_native_text_blocks(
        _pdf(), ocr=False, force_ocr=False, language="eng+rus", dpi=200
    )
    assert blocks
    assert blocks[0].background_color is None


def test_ocr_extraction_uses_worker_result_and_captures_background(monkeypatch):
    from unittest.mock import MagicMock

    source = _pdf(blank=True, image=True)
    fake_dict = {
        "blocks": [
            {
                "type": 0,
                "bbox": (40, 100, 180, 130),
                "lines": [
                    {
                        "bbox": (40, 100, 180, 130),
                        "spans": [
                            {
                                "text": "Распознанный текст",
                                "bbox": (40, 100, 180, 130),
                                "size": 12,
                                "font": "GlyphLessFont",
                                "color": 0,
                                "flags": 0,
                            }
                        ],
                    }
                ],
            }
        ]
    }
    executor = MagicMock()

    def worker_results(worker, tasks):
        assert worker.__name__ == "_ocr_page"
        assert list(tasks) == [(0, "eng+rus", 200, False, False)]
        return [(0, fake_dict, {})]

    executor.return_value.__enter__.return_value.map.side_effect = worker_results
    monkeypatch.setattr("pdf_docx_mcp.native_layout.ProcessPoolExecutor", executor)
    blocks = extract_native_text_blocks(
        source, ocr=True, force_ocr=False, language="eng+rus", dpi=200
    )
    executor.return_value.__enter__.return_value.map.assert_called_once()
    assert blocks[0].font_name == "Arial"
    assert blocks[0].background_color == 0xFF0000
    assert blocks[0].font_color == 0xFFFFFF
    assert blocks[0].bbox == (40.0, 100.0, 180.0, 130.0)


def test_native_docx_keeps_blank_and_image_only_pages_and_erases_ocr_text():
    doc = fitz.open()
    doc.new_page(width=400, height=500)
    page = doc.new_page(width=400, height=500)
    image_data = io.BytesIO()
    Image.new("RGB", (80, 60), "white").save(image_data, format="PNG")
    page.insert_image(fitz.Rect(40, 100, 120, 160), stream=image_data.getvalue())
    source = doc.tobytes()
    doc.close()
    block = NativeTextBlock(
        "ocr", 2, (40, 100, 120, 125), "Новый текст",
        page_width=400, page_height=500, background_color=0xFFFFFF,
    )
    xml = _xml(base64.b64decode(build_docx_base64(None, pdf_bytes=source, engine="auto", layout_blocks=[block])))
    assert xml.count("<w:sectPr") >= 2
    assert "_image_" in xml
    assert "Новый текст" in xml
    root = etree.fromstring(xml.encode())
    ns = {"wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"}
    assert root.xpath('//wp:anchor[@behindDoc="1"]', namespaces=ns)


def test_layout_build_error_does_not_fallback_to_original_pdf(monkeypatch):
    block = NativeTextBlock("b", 1, (10, 10, 100, 40), "Перевод")

    def fail_layout(*args, **kwargs):
        raise DocxBuildError("translated block does not fit")

    monkeypatch.setattr("pdf_docx_mcp.docx_gen._build_docx_with_native_layout", fail_layout)
    monkeypatch.setattr("pdf_docx_mcp.docx_gen._build_docx_with_pdf2docx", lambda *a, **k: pytest.fail("pdf2docx fallback"))
    with pytest.raises(DocxBuildError):
        build_docx_base64(None, docling_md="English original", pdf_bytes=b"pdf", engine="auto", layout_blocks=[block])


def test_block_translation_keeps_legitimate_source_repetition(monkeypatch):
    translated = "Повторяющаяся строка исходного документа. " * 8
    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat_blocks", lambda *a, **k: {"b": translated})
    result = translate_text_blocks(
        [TextBlockForTranslation("b", "Repeated source document sentence. " * 8)],
        "Russian", TranslationConfig("http://gateway/v1", "key", "model"),
    )
    assert result["b"] == translated


def test_ocr_erases_ink_between_fragments_of_the_same_line():
    image = Image.new("RGB", (100, 100), "white")
    ImageDraw.Draw(image).rectangle((64, 23, 66, 32), fill="black")
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    pdf = fitz.open()
    page = pdf.new_page(width=100, height=100)
    page.insert_image(page.rect, stream=stream.getvalue())
    source = pdf.tobytes()
    pdf.close()
    blocks = [
        NativeTextBlock("left", 1, (20, 20, 60, 35), "Первый", font_size=8, background_color=0xFFFFFF),
        NativeTextBlock("right", 1, (70, 20, 100, 35), "Второй", font_size=8, background_color=0xFFFFFF),
    ]
    raw = _build_docx_with_native_layout(blocks, source)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        name = next(name for name in archive.namelist() if name.startswith("word/media/"))
        picture = Image.open(io.BytesIO(archive.read(name)))
        assert picture.getpixel((65, 25))[:3] == (255, 255, 255)


def test_graphics_keep_group_transparency_and_skip_clipped_objects(monkeypatch):
    doc = fitz.open()
    page = doc.new_page(width=400, height=500)
    page.draw_rect(fitz.Rect(40, 100, 100, 160), fill=(1, 0, 0), color=None)
    page.draw_rect(fitz.Rect(200, 100, 300, 160), fill=(0, 1, 0), color=None)
    source = doc.tobytes()
    doc.close()
    original = fitz.Page.get_drawings

    def grouped_drawings(self, **kwargs):
        drawings = original(self)
        return [
            {"type": "group", "level": 0, "opacity": 0.1},
            {"type": "clip", "level": 1, "scissor": fitz.Rect(30, 90, 110, 170)},
            *[dict(drawing, level=2) for drawing in drawings],
        ]

    monkeypatch.setattr(fitz.Page, "get_drawings", grouped_drawings)
    xml = _xml(_build_docx_with_native_layout([], source))
    assert 'opacity="10.00%"' in xml
    assert xml.count("_vector_") == 1


@pytest.mark.asyncio
async def test_translated_layout_cannot_return_original_when_coordinates_unavailable(monkeypatch):
    source = _pdf()
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 1)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: False)
    monkeypatch.setattr(server.settings, "translation_base_url", "http://gateway/v1")
    monkeypatch.setattr(server, "parse_with_docling", lambda *a, **k: "# Original")
    monkeypatch.setattr(server, "translate_markdown", lambda *a, **k: "# Перевод")
    monkeypatch.setattr(server, "build_docx_base64", lambda *a, **k: pytest.fail("original layout export"))
    result = await server.convert_pdf_to_docx(
        "ignored", {"docx_engine": "layout", "preserve_layout": False, "target_language": "Russian"}
    )
    assert result["error"] == "CONVERSION"


@pytest.mark.asyncio
async def test_server_digital_pdf_with_image_selects_native_layout(monkeypatch):
    source = _pdf(image=True)
    captured = {}
    block = NativeTextBlock("b", 1, (30, 40, 150, 70), "Native text", page_width=400, page_height=500)
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 1)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: False)

    def fake_extract(*args, **kwargs):
        captured.update(kwargs)
        return [block]

    monkeypatch.setattr(server, "extract_native_text_blocks", fake_extract)
    monkeypatch.setattr(server, "build_docx_base64", lambda *a, **k: "ZG9jeA==")
    result = await server.convert_pdf_to_docx("ignored", {"ocr": "auto", "preserve_layout": True})
    assert result["status"] == "ok"
    assert captured["ocr"] is False


@pytest.mark.asyncio
async def test_server_mixed_tesseract_passes_ocr_to_positioned_extractor(monkeypatch):
    source = _pdf(image=True)
    captured = {}
    block = NativeTextBlock("b", 1, (30, 40, 150, 70), "OCR text", page_width=400, page_height=500)
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 1)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: True)
    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "")

    def fake_extract(*args, **kwargs):
        captured.update(kwargs)
        return [block]

    monkeypatch.setattr(server, "extract_native_text_blocks", fake_extract)
    monkeypatch.setattr(server, "build_docx_base64", lambda *a, **k: "ZG9jeA==")
    result = await server.convert_pdf_to_docx(
        "ignored", {"ocr": "auto", "ocr_backend": "tesseract", "preserve_layout": True}
    )
    assert result["status"] == "ok"
    assert captured["ocr"] is True


@pytest.mark.asyncio
async def test_native_translation_keeps_markdown_images(monkeypatch):
    source = _pdf(image=True)
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 1)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: False)
    monkeypatch.setattr(server.settings, "translation_base_url", "http://gateway/v1")
    monkeypatch.setattr(server, "translate_text_blocks", lambda blocks, *a, **k: {block.block_id: "Перевод" for block in blocks})
    monkeypatch.setattr(server, "build_docx_base64", lambda *a, **k: "ZG9jeA==")
    result = await server.convert_pdf_to_docx("ignored", {"target_language": "Russian"})
    assert "Перевод" in result["docling_md"]
    assert "data:image/" in result["docling_md"]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["semantic", "python-docx"])
async def test_server_semantic_engines_do_not_call_positioned_extractor(monkeypatch, engine):
    source = _pdf()
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 1)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: False)
    monkeypatch.setattr(server, "extract_native_text_blocks", lambda *a, **k: pytest.fail("native extractor called"))
    monkeypatch.setattr(server, "parse_with_docling", lambda *a, **k: "# Semantic text")
    monkeypatch.setattr(server, "build_docx_base64", lambda *a, **k: "ZG9jeA==")
    result = await server.convert_pdf_to_docx("ignored", {"ocr": "auto", "docx_engine": engine})
    assert result["status"] == "ok"


def test_formula_rules_are_not_duplicated_after_coordinate_rounding():
    doc = fitz.open()
    page = doc.new_page(width=400, height=500)
    page.draw_line((100, 115), (120.00002, 115))
    page.draw_line((200, 115), (220, 115))
    source = doc.tobytes()
    doc.close()
    formula = NativeTextBlock(
        block_id='formula', page=1, bbox=(80, 100, 120, 130),
        text=r'x=\frac{2}{3}', kind='math', math_latex=r'x=\frac{2}{3}',
        font_size=10, page_width=400, page_height=500,
    )
    xml = _xml(_build_docx_with_native_layout([formula], source))
    assert xml.count('_vector_') == 1


def test_code_docx_keeps_separate_lines_and_indentation():
    code = '# Training rounds\nnum_epochs = 5\nif num_epochs:\n    save_dir = "./checkpoints"'
    block = NativeTextBlock(
        block_id='code', page=1, bbox=(50, 70, 300, 160), text=code,
        kind='code', font_name='Courier New', font_size=10, page_width=400, page_height=500,
    )
    doc = fitz.open()
    doc.new_page(width=400, height=500)
    source = doc.tobytes()
    doc.close()
    root = etree.fromstring(_xml(_build_docx_with_native_layout([block], source)).encode())
    ns = {'mc': 'http://schemas.openxmlformats.org/markup-compatibility/2006',
          'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    for fallback in root.findall('.//mc:Fallback', ns):
        fallback.getparent().remove(fallback)
    assert root.xpath('.//w:t/text()', namespaces=ns) == code.splitlines()


@pytest.mark.asyncio
@pytest.mark.parametrize('recovers', [True, False])
async def test_nonfitting_translation_retries_only_failed_source_block(monkeypatch, recovers):
    source = _pdf()
    blocks = [
        NativeTextBlock('bad', 1, (30, 40, 150, 70), 'Original sentence', page_width=400, page_height=500),
        NativeTextBlock('good', 1, (30, 100, 150, 130), 'Another sentence', page_width=400, page_height=500),
        NativeTextBlock('code', 1, (30, 160, 150, 190), 'epochs = 5', kind='code', page_width=400, page_height=500),
    ]
    calls = []
    invalid = 'Б' * 1000
    monkeypatch.setattr(server, '_decode_base64_pdf', lambda _: source)
    monkeypatch.setattr(server, '_get_pdf_page_count', lambda *_: 1)
    monkeypatch.setattr(server, '_pdf_needs_ocr', lambda *_: False)
    monkeypatch.setattr(server, 'extract_native_text_blocks', lambda *a, **k: blocks)
    monkeypatch.setattr(server.settings, 'deepseek_ocr_url', '')
    monkeypatch.setattr(server.settings, 'translation_base_url', 'http://gateway/v1')

    def translate(items, *args):
        calls.append([(item.block_id, item.text) for item in items])
        if len(calls) == 1:
            return {'bad': invalid, 'good': 'Другой текст'}
        return {'bad': 'Перевод предложения' if recovers else invalid}

    monkeypatch.setattr(server, 'translate_text_blocks', translate)
    options = {'preserve_layout': True, 'target_language': 'Russian', 'images': 'drop', 'tables': 'off'}
    if recovers:
        result = await server.convert_pdf_to_docx('ignored', options)
        xml = _xml(base64.b64decode(result['docx']))
        assert 'Перевод предложения' in xml
        assert 'Другой текст' in xml
        assert 'epochs = 5' in xml
        assert invalid not in xml
        assert 'margin-left:30.00pt;margin-top:40.00pt;width:120.00pt;height:30.00pt' in xml
        assert len(calls) == 2
    else:
        with pytest.raises(DocxBuildError, match='page block: bad'):
            await server.convert_pdf_to_docx('ignored', options)
        assert len(calls) == 4
    assert calls[0] == [('bad', 'Original sentence'), ('good', 'Another sentence')]
    assert all(call == [('bad', 'Original sentence')] for call in calls[1:])
