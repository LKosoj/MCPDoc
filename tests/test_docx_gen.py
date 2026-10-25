import base64
import zipfile
from io import BytesIO

import pytest

from pdf_docx_mcp import docx_gen
from pdf_docx_mcp.native_layout import NativeTextBlock


ONE_PIXEL_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


def _decode_docx(value: str) -> bytes:
    return base64.b64decode(value)


def test_python_docx_fallback_preserves_images_tables_and_markdown():
    markdown = f"""# Title

Paragraph with **bold**, *italic*, `code`, and [link](https://example.com).

![pixel](data:image/png;base64,{ONE_PIXEL_PNG})

| A | B |
|---|---|
| 1 | 2 |
"""

    docx = _decode_docx(
        docx_gen.build_docx_base64(
            text_pages=None,
            docling_md=markdown,
            math_latex="E = mc^2",
            engine="python-docx",
        )
    )

    with zipfile.ZipFile(BytesIO(docx)) as archive:
        names = archive.namelist()
        xml = archive.read("word/document.xml").decode("utf-8")

    assert any(name.startswith("word/media/") for name in names)
    assert "PDF to DOCX" not in xml
    assert "PDF\u2192DOCX" not in xml
    assert "Title" in xml
    assert "bold" in xml
    assert "italic" in xml
    assert "https://example.com" not in xml  # URL lives in rels, text is in document.xml.
    assert "link" in xml
    assert "Формулы" in xml
    assert "E = mc^2" in xml


def test_python_docx_fallback_does_not_crash_on_bad_data_uri_image():
    markdown = "# Title\n\n![broken](data:image/png;base64,не-base64)"

    docx = _decode_docx(
        docx_gen.build_docx_base64(
            text_pages=None,
            docling_md=markdown,
            engine="python-docx",
        )
    )

    with zipfile.ZipFile(BytesIO(docx)) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")

    assert "Title" in xml
    assert "Изображение" in xml


def test_pandoc_image_materialization_does_not_crash_on_bad_data_uri(tmp_path):
    markdown = "# Title\n\n![broken](data:image/png;base64,не-base64)"

    rewritten = docx_gen._extract_data_uri_images(markdown, tmp_path)

    assert "data:image" not in rewritten
    assert "Изображение" in rewritten


def test_auto_uses_layout_engine_for_native_pdf(monkeypatch):
    def fake_layout(pdf_bytes: bytes, password: str | None = None) -> bytes:
        assert pdf_bytes == b"%PDF fake"
        assert password == "secret"
        return b"layout-docx"

    def fail_pandoc(*args, **kwargs):
        raise AssertionError("pandoc should not run")

    monkeypatch.setattr(docx_gen, "_build_docx_with_pdf2docx", fake_layout)
    monkeypatch.setattr(docx_gen, "_build_docx_with_pandoc", fail_pandoc)

    result = _decode_docx(
        docx_gen.build_docx_base64(
            text_pages=None,
            docling_md="# ignored when layout succeeds",
            pdf_bytes=b"%PDF fake",
            password="secret",
            engine="auto",
        )
    )

    assert result == b"layout-docx"


def test_auto_skips_layout_when_editable_math_is_available(monkeypatch):
    def fail_layout(*args, **kwargs):
        raise AssertionError("layout engine would lose editable math")

    def fake_pandoc(markdown: str, title: str, reference_docx: str | None = None) -> bytes:
        assert "$$" in markdown
        assert "x^2" in markdown
        return b"semantic-docx"

    monkeypatch.setattr(docx_gen, "_build_docx_with_pdf2docx", fail_layout)
    monkeypatch.setattr(docx_gen, "_build_docx_with_pandoc", fake_pandoc)

    result = _decode_docx(
        docx_gen.build_docx_base64(
            text_pages=None,
            docling_md="# Formula doc",
            math_latex="x^2",
            pdf_bytes=b"%PDF fake",
            engine="auto",
        )
    )

    assert result == b"semantic-docx"


def test_layout_engine_is_strict_when_requested(monkeypatch):
    def fail_layout(*args, **kwargs):
        raise docx_gen.DocxBuildError("missing backend")

    monkeypatch.setattr(docx_gen, "_build_docx_with_pdf2docx", fail_layout)

    with pytest.raises(docx_gen.DocxBuildError):
        docx_gen.build_docx_base64(
            text_pages=None,
            docling_md="# fallback not allowed",
            pdf_bytes=b"%PDF fake",
            engine="layout",
        )


def test_native_layout_expands_single_line_width_before_height():
    block = NativeTextBlock(
        block_id="b1",
        page=1,
        bbox=(40, 40, 90, 54),
        text="A translated heading that needs more horizontal room",
        font_size=10,
        page_width=300,
        page_height=200,
    )

    laid_out = docx_gen._layout_native_blocks([block])

    assert laid_out[0].bbox[2] - laid_out[0].bbox[0] > 50
    assert laid_out[0].bbox[1] == 40


def test_auto_prefers_native_layout_blocks_over_pdf2docx(monkeypatch):
    block = NativeTextBlock(
        block_id="b1",
        page=1,
        bbox=(40, 40, 90, 54),
        text="Translated",
        font_size=10,
        page_width=300,
        page_height=200,
    )

    def fake_native_layout(blocks, pdf_bytes=None, password=None):
        assert blocks == [block]
        assert pdf_bytes == b"%PDF fake"
        return b"native-docx"

    def fail_pdf2docx(*args, **kwargs):
        raise AssertionError("pdf2docx should not run when translated layout blocks exist")

    monkeypatch.setattr(docx_gen, "_build_docx_with_native_layout", fake_native_layout)
    monkeypatch.setattr(docx_gen, "_build_docx_with_pdf2docx", fail_pdf2docx)

    result = _decode_docx(
        docx_gen.build_docx_base64(
            text_pages=None,
            docling_md="Translated",
            pdf_bytes=b"%PDF fake",
            engine="auto",
            layout_blocks=[block],
        )
    )

    assert result == b"native-docx"


def test_native_layout_builds_valid_docx_with_editable_textbox():
    block = NativeTextBlock(
        block_id="b1",
        page=1,
        bbox=(40, 40, 240, 80),
        text="Translated text",
        font_size=10,
        page_width=300,
        page_height=200,
    )

    docx = _decode_docx(
        docx_gen.build_docx_base64(
            text_pages=None,
            docling_md="Translated text",
            engine="auto",
            layout_blocks=[block],
        )
    )

    with zipfile.ZipFile(BytesIO(docx)) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")

    assert "Translated text" in xml
    assert "wordprocessingShape" in xml
    assert "wps:txbx" in xml


def test_docling_image_placeholder_is_not_a_visible_caption(tmp_path):
    markdown = f"![Image](data:image/png;base64,{ONE_PIXEL_PNG})\n\n![Architecture diagram](data:image/png;base64,{ONE_PIXEL_PNG})"
    converted = docx_gen._extract_data_uri_images(markdown, tmp_path)
    assert "![Image]" not in converted
    assert "![](" in converted
    assert "![Architecture diagram]" in converted
