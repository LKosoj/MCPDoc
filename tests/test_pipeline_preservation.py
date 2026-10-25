import base64
import io
import zipfile

import fitz
import pytest
from PIL import Image

from pdf_docx_mcp import server
from pdf_docx_mcp.llm_translate import (
    TextBlockForTranslation,
    TranslationConfig,
    _call_openai_chat,
    _call_openai_chat_blocks,
    translate_markdown,
)
from pdf_docx_mcp.markdown_select import choose_markdown


CFG = TranslationConfig("http://gateway/v1", "key", "model", concurrency=1)


def _pdf(*, image=False, pages=1, mixed=False):
    doc = fitz.open()
    for page_no in range(pages):
        page = doc.new_page(width=595, height=842)
        if image and (not mixed or page_no == pages - 1):
            page.insert_image(page.rect, stream=_png("white"))
        else:
            page.insert_textbox(
                fitz.Rect(50, 50, 540, 780),
                "Native selectable text with enough words for classification. " * 20,
                fontsize=11,
            )
    result = doc.tobytes()
    doc.close()
    return result


def _png(color):
    image = Image.new("RGB", (900, 1200), color)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


@pytest.mark.asyncio
async def test_best_auto_runs_docling_and_docx_keeps_table_and_image(monkeypatch):
    calls = []
    source_pdf = _pdf(image=True)

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr/ocr")
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source_pdf)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 1)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: True)
    monkeypatch.setattr(
        server,
        "ocr_pdf_with_deepseek",
        lambda *a, **k: "# Title\n\n## Section\n\n### Details\n\n" + "DeepSeek text. " * 120,
    )

    def fake_docling(*args, **kwargs):
        calls.append("docling")
        assert args[0] == source_pdf
        return "# Heading\n\n![logo](data:image/png;base64," + base64.b64encode(_png("red")).decode() + ")\n\n| A | B |\n|---|---|\n| 1 | 2 |"

    monkeypatch.setattr(server, "parse_with_docling", fake_docling)
    monkeypatch.setattr(server, "extract_images", lambda *a, **k: [])
    monkeypatch.setattr(server, "extract_tables", lambda *a, **k: [])

    result = await server.convert_pdf_to_docx(
        "ignored", {"ocr": "auto", "ocr_backend": "auto", "docx_engine": "python-docx"}
    )

    assert result["status"] == "ok"
    assert calls == ["docling"]
    assert result["docling_md"] == (
        "Heading\n\n![logo](data:image/png;base64,"
        + base64.b64encode(_png("red")).decode()
        + ")\n\nA\n\nB\n\n1\n\n2"
    )
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(result["docx"]))) as archive:
        names = archive.namelist()
        xml = archive.read("word/document.xml").decode()
    assert any(name.startswith("word/media/") for name in names)
    assert "<w:tbl" in xml
    assert xml.index("Heading") < xml.index("w:drawing") < xml.index("w:tbl")


@pytest.mark.parametrize(
    "docling",
    [
        "# Section\n\n![figure](data:image/png;base64,abc)",
        "# Section\n\n| A | B |\n|---|---|\n| 1 | 2 |",
    ],
)
def test_best_prefers_structured_docling_over_long_page_marked_deepseek(docling):
    deepseek = "## Page 1\n\n" + ("Long OCR prose. " * 100)
    choice = choose_markdown(deepseek, docling, mode="best")
    assert choice.markdown == docling


def test_best_retains_deepseek_for_text_only_candidates():
    deepseek = "## Page 1\n\n" + ("Accurate OCR prose. " * 30)
    docling = "Short Docling prose."
    choice = choose_markdown(deepseek, docling, mode="best")
    assert "Accurate OCR prose" in choice.markdown


@pytest.mark.parametrize("native_pages, scanned_pages", [(3, 2), (5, 2)])
def test_mixed_pdf_needs_ocr_without_preprocess(native_pages, scanned_pages):
    doc = fitz.open()
    for _ in range(native_pages):
        page = doc.new_page(width=595, height=842)
        page.insert_textbox(fitz.Rect(50, 50, 540, 780), "Native text. " * 80, fontsize=11)
    for _ in range(scanned_pages):
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, stream=_png("white"))
    data = doc.tobytes()
    doc.close()
    decision = server._pdf_ocr_decision(data)
    assert decision.needs_ocr is True
    assert decision.needs_preprocess is False
    assert decision.reason == "mixed_content"


@pytest.mark.parametrize("visual", ["logo", "grid"])
@pytest.mark.asyncio
async def test_native_pdf_with_small_visual_calls_docling(monkeypatch, visual):
    pdf = fitz.open()
    page = pdf.new_page(width=595, height=842)
    page.insert_text((60, 70), "Native document text")
    if visual == "logo":
        page.insert_image(fitz.Rect(60, 100, 130, 140), stream=_png("red"))
    else:
        for y in range(110, 180, 10):
            page.draw_line(fitz.Point(60, y), fitz.Point(220, y), color=(0, 0, 0))
        for x in range(60, 221, 20):
            page.draw_line(fitz.Point(x, 110), fitz.Point(x, 180), color=(0, 0, 0))
    data = pdf.tobytes()
    pdf.close()
    called = []
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: data)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 1)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: False)
    monkeypatch.setattr(server, "parse_with_docling", lambda *a, **k: called.append(True) or "# Docling")
    monkeypatch.setattr(server, "extract_native_text_blocks", lambda *a, **k: (_ for _ in ()).throw(AssertionError("native path used")))
    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "")
    monkeypatch.setattr(server.settings, "translation_base_url", "http://gateway/v1")
    monkeypatch.setattr(server, "translate_markdown", lambda markdown, *a, **k: markdown)
    monkeypatch.setattr(server, "extract_images", lambda *a, **k: [])
    monkeypatch.setattr(server, "extract_tables", lambda *a, **k: [])
    result = await server.convert_pdf_to_docx("ignored", {"target_language": "Russian", "ocr": "auto", "docx_engine": "python-docx"})
    assert result["status"] == "ok"
    assert called


@pytest.mark.asyncio
async def test_mixed_pdf_docling_preserves_text_without_force_ocr(monkeypatch):
    source_pdf = _pdf(image=True, pages=6, mixed=True)
    parser_kwargs = {}
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source_pdf)
    monkeypatch.setattr(server, "_get_pdf_page_count", lambda *_: 6)
    monkeypatch.setattr(server, "_pdf_needs_ocr", lambda *_: True)
    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "")

    def fake_docling(*args, **kwargs):
        parser_kwargs.update(kwargs)
        return "# Native text retained"

    monkeypatch.setattr(server, "parse_with_docling", fake_docling)
    monkeypatch.setattr(server, "extract_images", lambda *a, **k: [])
    monkeypatch.setattr(server, "extract_tables", lambda *a, **k: [])
    result = await server.convert_pdf_to_docx(
        "ignored", {"ocr": "auto", "ocr_preprocess": "off", "docx_engine": "python-docx"}
    )
    assert result["status"] == "ok"
    assert parser_kwargs["force_ocr"] is False
    assert "Native text retained" in result["docling_md"]


def test_translate_keeps_table_rows_in_one_chunk_and_image_alt_change(monkeypatch):
    seen = []
    image = "![ORIGINAL](data:image/png;base64," + ("A" * 200) + ")"
    rows = "\n".join(f"| {index} | Repeated sentence {index}. |" for index in range(30))
    markdown = "| A | B |\n|---|---|\n" + rows + "\n\n" + image

    def fake(fragment, target, context, config):
        seen.append(fragment)
        return fragment.replace("ORIGINAL", "CHANGED")

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake)
    result = translate_markdown(markdown, "Russian", CFG)
    for index in range(30):
        assert result.count(f"| {index} | Repeated sentence {index}. |") == 1
    assert image in result
    assert any("| 0 | Repeated sentence 0. |" in fragment and "| 29 | Repeated sentence 29. |" in fragment for fragment in seen)


@pytest.mark.parametrize("content,finish", [(None, "stop"), ("", "stop"), ("ok", "length")])
def test_call_openai_chat_rejects_incomplete_response(monkeypatch, content, finish):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", lambda *a, **k: Response())
    with pytest.raises(RuntimeError):
        _call_openai_chat("text", "Russian", "", CFG)


def test_call_openai_chat_blocks_rejects_empty_requested_translation(monkeypatch):
    class Response:
        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": self.content},
                    }
                ]
            }
    responses = iter(['[{"id":"b1","text":""}]', ''])
    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", lambda *a, **k: Response(next(responses)))
    with pytest.raises(RuntimeError):
        _call_openai_chat_blocks([TextBlockForTranslation("b1", "Непустой текст")], "Russian", "", CFG)


def test_translate_raises_when_protected_image_is_missing_or_duplicated(monkeypatch):
    image = "![old](data:image/png;base64,AAA)"
    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", lambda *a: "текст")
    with pytest.raises(RuntimeError):
        translate_markdown("текст " + image + " продолжение.", "Russian", CFG)

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", lambda *a: "текст\n\n![PDFDOCX_IMAGE_0000](pdfdocx-image-0000)\n\n![PDFDOCX_IMAGE_0000](pdfdocx-image-0000)")
    with pytest.raises(RuntimeError):
        translate_markdown("текст " + image + " продолжение.", "Russian", CFG)


def test_standalone_images_are_preserved_in_order_without_llm_placeholders(monkeypatch):
    first = "![first](data:image/png;base64,AAA)"
    second = "![second](data:image/png;base64,BBB)"
    monkeypatch.setattr(
        "pdf_docx_mcp.llm_translate._call_openai_chat",
        lambda *a: "Переведённый текст без изображений",
    )
    markdown = first + "\n\nАбзац.\n\n" + second
    result = translate_markdown(markdown, "Russian", CFG)
    assert result.index(first) < result.index("Переведённый текст") < result.index(second)

@pytest.mark.asyncio
async def test_docling_missing_picture_uses_original_pdf_image(monkeypatch):
    doc = fitz.open(stream=_pdf(), filetype="pdf")
    doc[0].insert_image(fitz.Rect(50, 100, 300, 300), stream=_png("red"))
    source_pdf = doc.tobytes()
    doc.close()
    monkeypatch.setattr(server, "_decode_base64_pdf", lambda _: source_pdf)
    monkeypatch.setattr(server, "parse_with_docling", lambda *a, **k: "# Title\n\nText only")
    monkeypatch.setattr(server, "extract_tables", lambda *a, **k: [])
    result = await server.convert_pdf_to_docx("ignored", {"ocr": "off", "docx_engine": "python-docx"})
    assert result["status"] == "ok"
    assert "data:image/png;base64," in result["docling_md"]
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(result["docx"]))) as archive:
        assert any(name.startswith("word/media/") for name in archive.namelist())
