import asyncio
import base64

import fitz
import pytest
from fastapi.testclient import TestClient

from pdf_docx_mcp import server, service


@pytest.mark.parametrize('provider', ['off', 'auto', 'mathpix', 'local_im2latex'])
def test_form_accepts_formula_provider(monkeypatch, provider):
    seen = []

    async def convert(source, options, progress_callback=None):
        seen.append(options['math_ocr_provider'])
        return {'status': 'ok', 'docling_md': '# Text'}

    monkeypatch.setattr(service, 'convert_pdf_to_docx', convert)
    response = TestClient(service.app).post(
        '/api/convert', files={'file': ('source.pdf', b'%PDF', 'application/pdf')},
        data={'math_ocr_provider': provider, 'output': 'md'},
    )
    assert response.status_code == 200
    assert seen == [provider]
    assert server.ConvertOptions(math_ocr_provider=provider).math_ocr_provider == provider


@pytest.mark.parametrize('provider,formulas,expected', [
    ('off', 'auto', False), ('auto', 'auto', True),
    ('auto', 'image', False), ('local_im2latex', 'auto', False),
    ('mathpix', 'image', False),
])
def test_formula_stage_obeys_provider(monkeypatch, provider, formulas, expected):
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), 'Ordinary text for formula switch testing.')
    source = base64.b64encode(pdf.tobytes()).decode()
    pdf.close()
    calls = []

    def restore(blocks, *args, **kwargs):
        calls.append(True)
        return blocks

    monkeypatch.setattr(server.settings, 'deepseek_ocr_url', 'http://test/ocr')
    monkeypatch.setattr(server, 'restore_formula_layout', restore)
    monkeypatch.setattr(server, 'build_docx_base64', lambda *a, **k: 'ZG9jeA==')
    result = asyncio.run(server.convert_pdf_to_docx(source, {
        'ocr': 'off', 'images': 'drop', 'tables_mode': 'flow',
        'return_docling_md': False, 'math_ocr_provider': provider,
        'formulas': formulas,
    }))
    assert result.get('status') == 'ok', result
    assert bool(calls) is expected


def test_unfit_ocr_stays_in_page_image_and_off_disables_native_math(monkeypatch):
    from pdf_docx_mcp.native_layout import NativeTextBlock
    blocks = [
        NativeTextBlock('bad', 1, (0, 20, 1, 80), 'edge noise', background_color=0),
        NativeTextBlock('text', 1, (20, 100, 300, 130), 'Ordinary text', background_color=0),
        NativeTextBlock('math', 1, (20, 140, 500, 180), 'Attack +15, damage 2d8 +4', kind='math', math_latex='Attack +15, damage 2d8 +4', background_color=0),
    ]
    seen = []
    monkeypatch.setattr(server, 'extract_native_text_blocks', lambda *a, **k: blocks)
    monkeypatch.setattr(server, 'repair_low_quality_pages', lambda blocks, *a, **k: blocks)

    def build(*args, **kwargs):
        seen.extend(kwargs['layout_blocks'])
        return 'ZG9jeA=='

    monkeypatch.setattr(server, 'build_docx_base64', build)
    pdf = fitz.open()
    pdf.new_page().insert_text((72, 72), 'Normal source text')
    result = asyncio.run(server.convert_pdf_to_docx(base64.b64encode(pdf.tobytes()).decode(), {
        'ocr': 'off', 'images': 'drop', 'tables_mode': 'flow',
        'return_docling_md': False, 'math_ocr_provider': 'off',
    }))
    assert result.get('status') == 'ok', result
    assert [block.block_id for block in seen] == ['text', 'math']
    assert seen[1].kind == 'text' and seen[1].math_latex is None
    assert any('bad' in event.get('detail', '') and 'retained as image' in event.get('detail', '') for event in result['progress'])
