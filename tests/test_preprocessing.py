import fitz
from PIL import Image, ImageDraw

from pdf_docx_mcp.preprocessing import analyze_image, preprocess_pdf_for_ocr


def test_preprocess_pdf_for_ocr_parallel_workers_reports_pages():
    pdf = fitz.open()
    for page_no in range(1, 4):
        page = pdf.new_page()
        page.insert_text((72, 72), f"Page {page_no}")
    pdf_bytes = pdf.tobytes()
    pdf.close()

    events = []
    result = preprocess_pdf_for_ocr(
        pdf_bytes,
        dpi=72,
        denoise=False,
        enhance_sharpness=1,
        auto_mode=False,
        workers=2,
        progress_callback=events.append,
    )

    out = fitz.open(stream=result, filetype="pdf")
    try:
        assert out.page_count == 3
    finally:
        out.close()

    assert events[-1]["current"] == 3
    assert events[-1]["total"] == 3


def test_yellow_book_page_tint_does_not_block_binarization():
    image = Image.new("RGB", (900, 1200), (232, 220, 170))
    draw = ImageDraw.Draw(image)
    for y in range(80, 1080, 60):
        draw.rectangle((90, y, 810, y + 4), fill=(55, 48, 38))

    analysis = analyze_image(image)

    assert analysis["is_colorful"] is False
    assert analysis["needs_binarize"] is True


def test_meaningful_color_elements_still_disable_binarization():
    image = Image.new("RGB", (900, 1200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 80, 820, 420), fill=(210, 30, 30))
    for y in range(520, 1000, 40):
        draw.rectangle((100, y, 780, y + 7), fill="black")

    analysis = analyze_image(image)

    assert analysis["is_colorful"] is True
    assert analysis["needs_binarize"] is False
