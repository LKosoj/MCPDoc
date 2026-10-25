import base64
import io
import pytest
from unittest.mock import Mock, patch

from pdf_docx_mcp import server


DUMMY_B64 = base64.b64encode(b"dummy pdf bytes").decode("utf-8")


def test_pdf_needs_ocr_for_image_dominant_pdf():
    import fitz
    from PIL import Image

    image = Image.new("RGB", (900, 1200), "white")
    image_bytes = io.BytesIO()
    image.save(image_bytes, format="PNG")

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=image_bytes.getvalue())
    page.insert_textbox(
        fitz.Rect(40, 40, 555, 800),
        "This hidden OCR layer should not make the scan look native. " * 20,
    )
    pdf_bytes = doc.tobytes()
    doc.close()

    assert server._pdf_needs_ocr(pdf_bytes) is True
    assert server._pdf_needs_preprocess(pdf_bytes) is True


def test_pdf_does_not_need_ocr_for_normal_text_layer():
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_textbox(
        fitz.Rect(72, 72, 520, 760),
        "Normal selectable PDF text with regular spaces and paragraphs. " * 30,
        fontsize=11,
    )
    pdf_bytes = doc.tobytes()
    doc.close()

    decision = server._pdf_ocr_decision(pdf_bytes)

    assert decision.needs_ocr is False
    assert decision.needs_preprocess is False
    assert decision.reason == "native_text_ok"


def test_pdf_needs_ocr_but_not_preprocess_for_broken_text_layer():
    import fitz
    from PIL import Image

    tiny_image = Image.new("RGB", (2, 2), "white")
    tiny_image_bytes = io.BytesIO()
    tiny_image.save(tiny_image_bytes, format="PNG")

    words = (
        "Fragmented selectable text layer looks present but glues words and "
        "usually converts worse than OCR vision extraction "
    ).split() * 7

    doc = fitz.open()
    for page_no in range(3):
        page = doc.new_page(width=595, height=842)
        x = 72
        y = 80
        for index, word in enumerate(words):
            if x > 500:
                x = 72
                y += 18
            width = max(18, len(word) * 5)
            page.insert_image(
                fitz.Rect(x, y - 11, x + width, y + 3),
                stream=tiny_image_bytes.getvalue(),
            )
            page.insert_text((x, y), word, fontsize=9)
            x += width + (0 if index % 3 else 2)
        page.insert_text((72, 800), str(page_no + 1), fontsize=10)

    pdf_bytes = doc.tobytes()
    doc.close()

    decision = server._pdf_ocr_decision(pdf_bytes)

    assert decision.needs_ocr is True
    assert decision.needs_preprocess is False
    assert decision.reason == "broken_text_layer"
    assert server._pdf_needs_ocr(pdf_bytes) is True
    assert server._pdf_needs_preprocess(pdf_bytes) is False


def test_deepseek_ocr_prompt_is_free_for_text_only_and_full_page_scans():
    import fitz
    from PIL import Image

    text_doc = fitz.open()
    page = text_doc.new_page(width=595, height=842)
    page.insert_text((72, 72), "Plain text PDF")
    text_pdf = text_doc.tobytes()
    text_doc.close()

    image = Image.new("RGB", (900, 1200), "white")
    image_bytes = io.BytesIO()
    image.save(image_bytes, format="PNG")

    scan_doc = fitz.open()
    page = scan_doc.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=image_bytes.getvalue())
    scan_pdf = scan_doc.tobytes()
    scan_doc.close()

    assert server.deepseek_ocr_prompt_for_pdf(text_pdf) == (
        "<image>\nFree OCR.",
        "free",
    )
    assert server.deepseek_ocr_prompt_for_pdf(scan_pdf) == (
        "<image>\nFree OCR.",
        "free",
    )


def test_deepseek_ocr_prompt_uses_grounding_for_content_images():
    import fitz
    from PIL import Image

    image = Image.new("RGB", (320, 240), "red")
    image_bytes = io.BytesIO()
    image.save(image_bytes, format="PNG")

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 72), "Text with a figure below")
    page.insert_image(fitz.Rect(72, 160, 360, 376), stream=image_bytes.getvalue())
    pdf_bytes = doc.tobytes()
    doc.close()

    assert server.deepseek_ocr_prompt_for_pdf(pdf_bytes) == (
        "<image>\n<|grounding|>Convert the document to markdown.",
        "grounding",
    )


@pytest.mark.asyncio
async def test_health_structure():
    res = await server.health()
    assert "status" in res
    assert "version" in res
    assert "deps" in res
    assert "tesseract" in res["deps"]
    assert "translation" in res["deps"]
    assert "ok" in res["deps"]["translation"]


def test_translation_health_checks_model_and_https(monkeypatch):
    class Response:
        ok = True
        status_code = 200

        def json(self):
            return {"data": [{"id": "translation-model"}]}

    monkeypatch.setattr(server.settings, "translation_base_url", "https://gateway/v1")
    monkeypatch.setattr(server.settings, "translation_api_key", "secret")
    monkeypatch.setattr(server.settings, "translation_model", "translation-model")
    monkeypatch.setattr(server.requests, "get", lambda *args, **kwargs: Response())

    result = server._translation_backend_health()

    assert result["ok"] is True
    assert result["transport_secure"] is True
    assert result["model_available"] is True


def test_translation_health_warns_for_insecure_transport(monkeypatch):
    class Response:
        ok = True
        status_code = 200

        def json(self):
            return {"data": [{"id": "translation-model"}]}

    monkeypatch.setattr(server.settings, "translation_base_url", "http://gateway/v1")
    monkeypatch.setattr(server.settings, "translation_model", "translation-model")
    monkeypatch.setattr(server.requests, "get", lambda *args, **kwargs: Response())

    result = server._translation_backend_health()

    assert result["model_available"] is True
    assert result["transport_secure"] is False
    assert result["ok"] is False
    assert result["warning"] == "insecure_transport"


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

    def fake_parse_docling(data: bytes, include_images: bool = True, ocr_languages=None, force_ocr=False, high_quality=True, **kwargs):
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
async def test_docx_only_scan_still_uses_semantic_ocr(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake scanned pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 1

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_deepseek(*args, **kwargs):
        return "# DeepSeek\n\nRecognized scanned text from vision OCR."

    def fake_docling(*args, **kwargs):
        return "# Docling"

    def fail_tesseract(*args, **kwargs):
        raise AssertionError("Tesseract should not run while semantic OCR works")

    def fake_extract_tables(data: bytes, flavor: str, max_tables: int):
        return []

    def fake_build_docx(*args, **kwargs):
        assert "DeepSeek" in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "parse_with_docling", fake_docling)
    monkeypatch.setattr(server, "ocr_pdf_with_tesseract", fail_tesseract)
    monkeypatch.setattr(server, "ocr_pdf_with_paddle", fail_tesseract)
    monkeypatch.setattr(server, "extract_tables", fake_extract_tables)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "return_docx": True,
            "return_docling_md": False,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert res["docx"] == "fake_base64_docx"


@pytest.mark.asyncio
async def test_text_pdf_translation_uses_native_layout_blocks(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake native pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 1

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return False

    def fake_native_blocks(data: bytes, password: str | None = None, max_pages=None, **kwargs):
        return [
            server.NativeTextBlock(
                block_id="p0001_b00001",
                page=1,
                bbox=(40, 60, 240, 80),
                text="Original text",
                font_size=10,
                page_width=600,
                page_height=800,
            )
        ]

    def fake_translate_text_blocks(blocks, target_language, config, progress_callback=None):
        assert [block.block_id for block in blocks] == ["p0001_b00001"]
        return {"p0001_b00001": "Translated text"}

    def fail_docling(*args, **kwargs):
        raise AssertionError("Docling should not be used as text source for native PDF translation")

    def fake_build_docx(*args, **kwargs):
        layout_blocks = kwargs["layout_blocks"]
        assert layout_blocks[0].text == "Translated text"
        assert kwargs["engine"] == "auto"
        assert "Translated text" in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "translation_base_url", "http://gateway/v1")
    monkeypatch.setattr(server.settings, "translation_api_key", "key")
    monkeypatch.setattr(server.settings, "translation_model", "model")
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "extract_native_text_blocks", fake_native_blocks)
    monkeypatch.setattr(server, "translate_text_blocks", fake_translate_text_blocks)
    monkeypatch.setattr(server, "parse_with_docling", fail_docling)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "target_language": "English",
            "return_docx": True,
            "return_docling_md": True,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert res["docx"] == "fake_base64_docx"
    assert "Translated text" in res["docling_md"]


@pytest.mark.asyncio
async def test_auto_ocr_can_skip_preprocess_for_bad_native_text_layer(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake digital pdf with broken text layer"

    def fake_get_page_count(data: bytes, password: str | None):
        return 3

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_pdf_needs_preprocess(data: bytes, password: str | None = None):
        return False

    def fail_preprocess(*args, **kwargs):
        raise AssertionError("Preprocessing should not run for clean broken text layer PDFs")

    def fake_deepseek(data: bytes, *args, **kwargs):
        assert data == b"fake digital pdf with broken text layer"
        return "# DeepSeek\n\nRecognized text from vision OCR."

    def fake_build_docx(*args, **kwargs):
        assert "Recognized text" in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "_pdf_needs_preprocess", fake_pdf_needs_preprocess)
    monkeypatch.setattr(server, "preprocess_pdf_for_ocr", fail_preprocess)
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "ocr_backend": "deepseek",
            "return_docx": True,
            "return_docling_md": False,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert any(
        item["stage"] == "detect_preprocess"
        and item["detail"] == "needs_preprocess=False"
        for item in res["progress"]
    )


@pytest.mark.asyncio
async def test_deepseek_prompt_is_selected_automatically(monkeypatch):
    seen_prompt = None

    def fake_decode_base64(source: str):
        return b"fake scanned pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 1

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_deepseek(*args, **kwargs):
        nonlocal seen_prompt
        seen_prompt = kwargs["prompt"]
        return "# DeepSeek\n\nRecognized scanned text from vision OCR."

    def fake_build_docx(*args, **kwargs):
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(
        server,
        "deepseek_ocr_prompt_for_pdf",
        lambda *args, **kwargs: ("<image>\nFree OCR.", "free"),
    )
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "ocr_backend": "deepseek",
            "return_docx": True,
            "return_docling_md": False,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert seen_prompt == "<image>\nFree OCR."


@pytest.mark.asyncio
async def test_auto_ocr_keeps_docling_table_structure(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake scanned pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 3

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_deepseek(*args, **kwargs):
        return "\n\n".join(
            f"## Page {page}\n\n"
            + " ".join(
                f"Распознанный текст страницы {page}, строка {index}."
                for index in range(80)
            )
            for page in range(1, 4)
        )

    def fake_docling(*args, **kwargs):
        return "\n\n".join(
            f"## Page {page}\n\n"
            f"# Раздел {page}\n\n"
            "Ошибочный тхт.\n\n"
            "| A | B |\n"
            "|---|---|\n"
            f"| {page} | ok |"
            for page in range(1, 4)
        )

    def fake_build_docx(*args, **kwargs):
        assert "Ошибочный тхт." in kwargs["docling_md"]
        assert "# Раздел 1" in kwargs["docling_md"]
        assert "| A | B |" in kwargs["docling_md"]
        assert "## Page" not in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server.settings, "deepseek_skip_docling_min_score", 1.0)
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "parse_with_docling", fake_docling)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "return_docx": True,
            "return_docling_md": True,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert res["docx"] == "fake_base64_docx"
    assert res["docling_md"] == "\n\n".join(
        f"Раздел {page}\n\nОшибочный тхт.\n\nA\n\nB\n\n{page}\n\nok"
        for page in range(1, 4)
    )
    assert any(
        item["stage"] == "deepseek_quality"
        and "accepted=True" in str(item.get("detail"))
        for item in res["progress"]
    )
    assert any(
        item["stage"] == "deepseek_structure"
        and "skip_docling=False" in str(item.get("detail"))
        for item in res["progress"]
    )


@pytest.mark.asyncio
async def test_text_only_ocr_can_skip_docling_when_deepseek_is_structured(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake scanned pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 3

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_deepseek(*args, **kwargs):
        return "\n\n".join(
            f"## Page {page}\n\n"
            f"# Раздел {page}\n\n"
            + " ".join(
                f"Распознанный текст страницы {page}, строка {index}."
                for index in range(80)
            )
            + "\n\n| A | B |\n|---|---|\n"
            f"| {page} | ok |"
            for page in range(1, 4)
        )

    def fail_docling(*args, **kwargs):
        raise AssertionError("Docling should be skipped for structured DeepSeek Markdown")

    def fake_build_docx(*args, **kwargs):
        assert "Распознанный текст страницы" in kwargs["docling_md"]
        assert "# Раздел 1" in kwargs["docling_md"]
        assert "| A | B |" in kwargs["docling_md"]
        assert "## Page" not in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server.settings, "deepseek_skip_docling_min_score", 1.0)
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "parse_with_docling", fail_docling)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "return_docx": False,
            "return_docling_md": True,
            "preserve_layout": False,
            "images": "drop",
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert res["docling_md"] == "\n\n".join(
        f"Раздел {page}\n\n"
        + " ".join(
            f"Распознанный текст страницы {page}, строка {index}."
            for index in range(80)
        )
        + f"\n\nA\n\nB\n\n{page}\n\nok"
        for page in range(1, 4)
    )
    assert any(
        item["stage"] == "deepseek_structure"
        and "skip_docling=True" in str(item.get("detail"))
        for item in res["progress"]
    )
    assert any(
        item["stage"] == "docling" and "skipped" in str(item.get("detail"))
        for item in res["progress"]
    )


@pytest.mark.asyncio
async def test_auto_ocr_runs_docling_when_deepseek_is_weak(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake scanned pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 5

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_deepseek(*args, **kwargs):
        return "## Page 1\n\nСлишком коротко."

    def fake_docling(*args, **kwargs):
        return "\n\n".join(
            f"## Page {page}\n\n"
            + (f"Полный распознанный текст документа, страница {page}. " * 20)
            for page in range(1, 6)
        )

    def fake_build_docx(*args, **kwargs):
        assert "Полный распознанный текст" in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server.settings, "deepseek_skip_docling_min_score", 8.0)
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "parse_with_docling", fake_docling)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "return_docx": True,
            "return_docling_md": True,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert any(
        item["stage"] == "deepseek_quality"
        and "accepted=False" in str(item.get("detail"))
        for item in res["progress"]
    )
    assert any(
        item["stage"] == "progress"
        and item.get("message") == "🔄 Docling: анализ структуры документа..."
        and item.get("percent") == 56
        for item in res["progress"]
    )


@pytest.mark.asyncio
async def test_auto_ocr_keeps_deepseek_when_repetition_is_collapsible(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake scanned pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 1

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_deepseek(*args, **kwargs):
        return (
            "## Page 1\n\n"
            "Точный deepseek текст до повтора. "
            + ("в том числе: " * 40)
        )

    def fake_docling(*args, **kwargs):
        return (
            "## Page 1\n\n"
            "# Раздел\n\n"
            "Плохой текст доклинга."
        )

    def fake_build_docx(*args, **kwargs):
        assert "Точный deepseek текст" in kwargs["docling_md"]
        assert kwargs["docling_md"].count("в том числе") <= 1
        assert "# Раздел" in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server.settings, "deepseek_skip_docling_min_score", 8.0)
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "parse_with_docling", fake_docling)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "return_docx": True,
            "return_docling_md": True,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert "Точный deepseek текст" in res["docling_md"]
    assert res["docling_md"].count("в том числе") <= 1
    assert any(
        item["stage"] == "deepseek_quality"
        and "accepted=False" in str(item.get("detail"))
        for item in res["progress"]
    )
    assert any(
        item["stage"] == "select_markdown"
        and "deepseek_text" in str(item.get("detail"))
        for item in res["progress"]
    )


@pytest.mark.asyncio
async def test_auto_ocr_runs_docling_when_deepseek_is_empty(monkeypatch):
    def fake_decode_base64(source: str):
        return b"fake scanned pdf bytes"

    def fake_get_page_count(data: bytes, password: str | None):
        return 2

    def fake_pdf_needs_ocr(data: bytes, password: str | None = None):
        return True

    def fake_deepseek(*args, **kwargs):
        return ""

    def fake_docling(*args, **kwargs):
        return "## Page 1\n\nDocling fallback text.\n\n## Page 2\n\nDocling fallback text."

    def fake_build_docx(*args, **kwargs):
        assert "Docling fallback text" in kwargs["docling_md"]
        return "fake_base64_docx"

    monkeypatch.setattr(server.settings, "deepseek_ocr_url", "http://ocr:8000/ocr")
    monkeypatch.setattr(server.settings, "deepseek_skip_docling_min_score", 8.0)
    monkeypatch.setattr(server, "_decode_base64_pdf", fake_decode_base64)
    monkeypatch.setattr(server, "_get_pdf_page_count", fake_get_page_count)
    monkeypatch.setattr(server, "_pdf_needs_ocr", fake_pdf_needs_ocr)
    monkeypatch.setattr(server, "ocr_pdf_with_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "parse_with_docling", fake_docling)
    monkeypatch.setattr(server, "build_docx_base64", fake_build_docx)

    res = await server.convert_pdf_to_docx(
        source=DUMMY_B64,
        options={
            "ocr": "auto",
            "return_docx": True,
            "return_docling_md": True,
            "formulas": "image",
        },
    )

    assert res["status"] == "ok"
    assert any(
        item["stage"] == "deepseek_quality"
        and "accepted=False" in str(item.get("detail"))
        and "empty" in str(item.get("detail"))
        for item in res["progress"]
    )
    assert any(
        item["stage"] == "progress"
        and item.get("message") == "🔄 Docling: анализ структуры документа..."
        for item in res["progress"]
    )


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

    def fake_parse_docling(data: bytes, include_images: bool = True, ocr_languages=None, force_ocr=False, high_quality=True, **kwargs):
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
