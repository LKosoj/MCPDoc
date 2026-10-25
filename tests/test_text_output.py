import asyncio
import base64

import fitz
import pytest

from pdf_docx_mcp import server
from pdf_docx_mcp.native_layout import NativeTextBlock


@pytest.mark.parametrize('return_docx', [False, True])
def test_text_output_has_paragraphs_without_page_layout_markup(monkeypatch, return_docx):
    blocks = [
        NativeTextBlock('h', 1, (20, 20, 300, 60), 'Title', role='heading', level=1),
        NativeTextBlock('p', 1, (20, 70, 500, 140), 'Перено-\nсы строк\nв абзаце.'),
        NativeTextBlock('c', 1, (20, 150, 500, 240), 'x = 1\ny = 2', kind='code'),
    ]
    monkeypatch.setattr(server, 'extract_native_text_blocks', lambda *a, **k: blocks)
    monkeypatch.setattr(server, 'repair_low_quality_pages', lambda blocks, *a, **k: blocks)
    monkeypatch.setattr(server, 'build_docx_base64', lambda *a, **k: 'ZG9jeA==')
    monkeypatch.setattr(server, 'parse_with_docling', lambda *a, **k: '## Page 1\n\n# Title\n\nПерено-\nсы строк\nв абзаце.\n\n```\nx = 1\ny = 2\n```')
    pdf = fitz.open()
    pdf.new_page().insert_text((72, 72), 'Ordinary text')
    result = asyncio.run(server.convert_pdf_to_docx(base64.b64encode(pdf.tobytes()).decode(), {
        'ocr': 'off', 'images': 'drop', 'tables_mode': 'flow',
        'return_docling_md': True, 'return_docx': return_docx, 'math_ocr_provider': 'off',
    }))
    assert result['status'] == 'ok', result
    assert result['docling_md'] == 'Title\n\nПереносы строк в абзаце.\n\nx = 1\ny = 2'


def test_plain_text_removes_tables_links_and_html_layout():
    from pdf_docx_mcp.markdown_select import markdown_to_plain_text

    source = "# Heading\n\n**Bold** and [link](https://example.com).\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n<div>HTML <b>text</b></div>\n"
    assert markdown_to_plain_text(source) == "Heading\n\nBold and link.\n\nA\n\nB\n\n1\n\n2\n\nHTML text"


@pytest.mark.parametrize('source', [
    '# Heading\n\n**Text**\n\n![Figure](data:image/png;base64,YWJj)',
    '# Heading\n\n**Text**\n\n<div><img alt="Figure" src="data:image/png;base64,YWJj"></div>',
])
def test_plain_text_keeps_embedded_images(source):
    from pdf_docx_mcp.markdown_select import markdown_to_plain_text

    assert markdown_to_plain_text(source) == 'Heading\n\nText\n\n![Figure](data:image/png;base64,YWJj)'


@pytest.mark.parametrize('md_images', [True, False])
def test_converter_keeps_docx_and_selects_md_images(monkeypatch, md_images):
    markdown = '# Title\n\n**Text**\n\n![Figure](data:image/png;base64,YWJj)'
    monkeypatch.setattr(server, 'parse_with_docling', lambda *a, **k: markdown)
    pdf = fitz.open()
    pdf.new_page().insert_text((72, 72), 'Ordinary text')
    result = asyncio.run(server.convert_pdf_to_docx(base64.b64encode(pdf.tobytes()).decode(), {
        'ocr': 'off', 'math_ocr_provider': 'off', 'return_docx': False,
        'return_docling_md': True, 'md_images': md_images,
    }))
    expected = 'Title\n\nText' + ('\n\n![Figure](data:image/png;base64,YWJj)' if md_images else '')
    assert result['status'] == 'ok'
    assert result['docling_md'] == expected


@pytest.mark.parametrize('field,expected', [(None, True), ('true', True), ('false', False)])
def test_upload_form_passes_md_image_choice(monkeypatch, field, expected):
    from fastapi.testclient import TestClient
    from pdf_docx_mcp import service

    seen = []
    async def convert(source, options, progress_callback=None):
        seen.append(options['md_images'])
        return {'status': 'ok', 'docling_md': 'Text'}
    monkeypatch.setattr(service, 'convert_pdf_to_docx', convert)
    data = {'output': 'both'}
    if field is not None:
        data['md_images'] = field
    response = TestClient(service.app).post('/api/convert', files={'file': ('source.pdf', b'%PDF')}, data=data)
    assert response.status_code == 200
    assert seen == [expected]
