import io
import zipfile

import fitz
import pytest
from PIL import Image

from pdf_docx_mcp.docx_gen import _build_docx_with_native_layout
from pdf_docx_mcp.native_layout import NativeTextBlock


@pytest.mark.parametrize('transparent', [False, True])
@pytest.mark.parametrize('ocr', [False, True])
def test_docx_uses_jpeg_for_opaque_images_and_keeps_transparency(transparent, ocr):
    image = Image.new('RGBA' if transparent else 'RGB', (200, 200),
                      (80, 100, 120, 100) if transparent else (80, 100, 120))
    stream = io.BytesIO()
    image.save(stream, format='PNG')
    pdf = fitz.open()
    page = pdf.new_page(width=200, height=200)
    page.insert_image(page.rect, stream=stream.getvalue())
    blocks = [NativeTextBlock('text', 1, (50, 50, 130, 70), 'Text',
                             page_width=200, page_height=200, background_color=0xFFFFFF if ocr else None)]
    docx = _build_docx_with_native_layout(blocks, pdf.tobytes())
    with zipfile.ZipFile(io.BytesIO(docx)) as archive:
        names = [name for name in archive.namelist() if name.startswith('word/media/')]
        assert len(names) == 1
        stored = Image.open(io.BytesIO(archive.read(names[0])))
        assert stored.format == ('PNG' if transparent else 'JPEG')
        assert stored.size == image.size
        if transparent:
            assert stored.getpixel((10, 10))[3] == 100
        else:
            assert all(abs(a-b) <= 2 for a,b in zip(stored.getpixel((10, 10)), (80,100,120)))
        if ocr:
            assert all(value >= 250 for value in stored.convert('RGB').getpixel((80, 60)))
