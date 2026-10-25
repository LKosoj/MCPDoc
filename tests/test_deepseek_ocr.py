import fitz

from pdf_docx_mcp import deepseek_ocr


class FakeResponse:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self):
        return None

    def json(self):
        return {"markdown": self.text}


def test_deepseek_batches_can_run_concurrently_and_keep_page_order(monkeypatch):
    pdf = fitz.open()
    for page_no in range(1, 5):
        page = pdf.new_page()
        page.insert_text((72, 72), f"Page {page_no}")
    pdf_bytes = pdf.tobytes()
    pdf.close()

    calls: list[list[str]] = []

    def fake_post(url, data, files, timeout):
        del url, data, timeout
        names = [item[1][0] for item in files]
        calls.append(names)
        first_page = names[0].removeprefix("page_").removesuffix(".png")
        return FakeResponse(f"## Page {first_page}\n\nText {first_page}")

    progress_events = []
    monkeypatch.setattr(deepseek_ocr.requests, "post", fake_post)

    result = deepseek_ocr.ocr_pdf_with_deepseek(
        pdf_bytes,
        endpoint_url="http://ocr:8000/ocr",
        prompt="<image>\\n<|grounding|>Convert the document to markdown.",
        batch_pages=1,
        max_pages=4,
        concurrency=2,
        progress_callback=progress_events.append,
    )

    assert result.splitlines()[0] == "## Page 1"
    assert "## Page 4" in result
    assert len(calls) == 4
    assert progress_events[-1]["current"] == 4


def test_deepseek_batch_page_headers_are_renumbered(monkeypatch):
    pdf = fitz.open()
    for page_no in range(1, 6):
        page = pdf.new_page()
        page.insert_text((72, 72), f"Page {page_no}")
    pdf_bytes = pdf.tobytes()
    pdf.close()

    def fake_post(url, data, files, timeout):
        del url, data, timeout
        names = [item[1][0] for item in files]
        if names == ["page_5.png"]:
            return FakeResponse("### Page 1\n\nLast page")
        return FakeResponse(
            "### Page 1\n\nFirst page\n\n"
            "### Page 2\n\nSecond page\n\n"
            "### Page 3\n\nThird page\n\n"
            "### Page 4\n\nFourth page"
        )

    monkeypatch.setattr(deepseek_ocr.requests, "post", fake_post)

    result = deepseek_ocr.ocr_pdf_with_deepseek(
        pdf_bytes,
        endpoint_url="http://ocr:8000/ocr",
        prompt="<image>\nFree OCR.",
        batch_pages=4,
        max_pages=5,
        concurrency=1,
    )

    assert "### Page 5\n\nLast page" in result
    assert result.count("### Page 1") == 1
