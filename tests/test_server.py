import base64
import pytest
from unittest.mock import Mock, patch

from pdf_docx_mcp import server


DUMMY_B64 = base64.b64encode(b"dummy pdf bytes").decode("utf-8")


@pytest.mark.asyncio
async def test_health_structure():
    res = await server.health()
    assert "status" in res
    assert "version" in res
    assert "deps" in res
    assert "tesseract" in res["deps"]


@pytest.mark.asyncio
async def test_convert_stub_with_mocked_ocr(monkeypatch):
    def fake_tesseract(data: bytes, lang: str, dpi: int = 200):
        return ["fake text"]

    async def fake_mathpix(*args, **kwargs):
        return {"latex_simplified": "x=1"}

    def fake_decode_base64(source: str):
        return b"fake pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 1

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return False  # Текстовый PDF

    def fake_parse_docling(data: bytes, include_images: bool = True, ocr_languages=None, force_ocr=False, high_quality=True):
        return "# Fake Markdown\n\nThis is a test document."

    def fake_extract_images(data: bytes, max_images: int):
        return []

    def fake_extract_tables(data: bytes, flavor: str, max_tables: int):
        return []

    def fake_build_docx(*args, **kwargs):
        return "fake_base64_docx"

    monkeypatch.setattr(server, "ocr_pdf_with_tesseract", fake_tesseract)
    monkeypatch.setattr(server, "ocr_pdf_with_paddle", fake_tesseract)
    monkeypatch.setattr(server, "mathpix_ocr", fake_mathpix)
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "parse_with_docling", fake_parse_docling)
    monkeypatch.setattr(server, "extract_images", fake_extract_images)
    monkeypatch.setattr(server, "extract_tables", fake_extract_tables)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={"ocr": "on", "formulas": "image"},
    )

    assert res["status"] == "ok"
    assert res["docx"] == "fake_base64_docx"


@pytest.mark.asyncio
async def test_convert_with_url_source(monkeypatch):
    """Тест загрузки PDF по URL."""
    def fake_tesseract(data: bytes, lang: str, dpi: int = 200):
        return ["fake text from URL"]

    async def fake_mathpix(*args, **kwargs):
        return {"latex_simplified": "y=2"}

    def fake_get_page_count(data: bytes, password: str | None):
        return 1

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return False

    def fake_parse_docling(data: bytes, include_images: bool = True, ocr_languages=None, force_ocr=False, high_quality=True):
        return "# Fake Markdown from URL\n\nThis is a test document."

    def fake_extract_images(data: bytes, max_images: int):
        return []

    def fake_extract_tables(data: bytes, flavor: str, max_tables: int):
        return []

    def fake_build_docx(*args, **kwargs):
        return "fake_base64_docx_from_url"

    # Mock requests response
    mock_response = Mock()
    mock_response.content = b"fake pdf from url"
    mock_response.headers = {"content-type": "application/pdf"}
    mock_response.raise_for_status.return_value = None

    monkeypatch.setattr(server, "ocr_pdf_with_tesseract", fake_tesseract)
    monkeypatch.setattr(server, "ocr_pdf_with_paddle", fake_tesseract)
    monkeypatch.setattr(server, "mathpix_ocr", fake_mathpix)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "parse_with_docling", fake_parse_docling)
    monkeypatch.setattr(server, "extract_images", fake_extract_images)
    monkeypatch.setattr(server, "extract_tables", fake_extract_tables)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    with patch("requests.get", return_value=mock_response):
        res = await server.convert_pdf_to_docx(
            source="https://example.com/test.pdf",
            options={"ocr": "on", "formulas": "image"},
        )

    assert res["status"] == "ok"
    assert res["source_kind"] == "url"
    assert res["docx"] == "fake_base64_docx_from_url"
