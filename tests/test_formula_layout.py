import io
import shutil
import zipfile
from pathlib import Path
from dataclasses import replace

import fitz
import pytest
from lxml import etree

from pdf_docx_mcp import formula_layout
from pdf_docx_mcp.native_layout import NativeTextBlock, extract_native_text_blocks, apply_block_translations
from pdf_docx_mcp.docx_gen import _build_docx_with_native_layout, _fit_native_block, _textbox_xml, _latex_to_omml, _math_dimensions


SOURCE = Path(__file__).parent / 'fixtures' / 'formulas.pdf'
FORMULAS = [
    ([463, 212, 535, 233], r'E=mc^2'),
    ([417, 272, 579, 313], r'x=\frac{-b\pm\sqrt{b^2-4ac}}{2a}'),
    ([387, 352, 608, 395], r'S_n=\sum_{k=1}^n k^2=\frac{n(n+1)(2n+1)}{6}'),
    ([432, 433, 564, 477], r'\int_{-\infty}^\infty e^{-x^2}dx=\sqrt{\pi}'),
    ([419, 517, 576, 566], r'a_{ij}^{(t+1)}=\lim_{n\to\infty}\frac{1}{n}\sum_{k=1}^n x_k'),
    ([450, 605, 545, 645], r'A=\begin{pmatrix}1&2\\3&4\end{pmatrix}'),
    ([420, 684, 576, 704], r'2\mathrm{H}_2+\mathrm{O}_2\rightarrow2\mathrm{H}_2\mathrm{O}'),
]


def restored(monkeypatch):
    raw = '\n'.join(f'<|ref|>equation<|/ref|><|det|>[{bounds}]<|/det|>\\[ {latex} \\]' for bounds, latex in FORMULAS)
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {'raw_pages': [raw]}
    calls = []
    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response()
    monkeypatch.setattr(formula_layout.requests, 'post', post)
    source = SOURCE.read_bytes()
    blocks = formula_layout.restore_formula_layout(extract_native_text_blocks(source), source, 'http://ocr/ocr')
    assert len(calls) == 1 and calls[0][1]['timeout'] == 200
    return source, blocks


def test_equations_replace_fragments_and_keep_inline_math_and_code(monkeypatch):
    _, blocks = restored(monkeypatch)
    equations = [b for b in blocks if b.kind == 'math']
    assert len(equations) == 7
    assert [b.math_latex for b in equations] == [latex for _, latex in FORMULAS]
    assert all(11.9 <= b.font_size <= 12.1 for b in equations)
    assert any(r'\(F=ma\)' in b.text for b in blocks)
    assert any('path=/srv/data; a*b+c/d-e.' in b.text and b.kind == 'text' for b in blocks)
    assert not any(b.text.strip() == '2' for b in blocks)
    translations = {b.block_id: b.text.replace('Inline equation:', 'Уравнение в строке:') for b in blocks if b.kind != 'math'}
    translated = apply_block_translations(blocks, translations)
    assert [b for b in translated if b.kind == 'math'] == equations


def test_word_retains_complete_editable_equation_structures(monkeypatch):
    if not shutil.which('pandoc'):
        pytest.skip('Pandoc is required for editable equations')
    source, blocks = restored(monkeypatch)
    data = _build_docx_with_native_layout(blocks, source)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = etree.fromstring(archive.read('word/document.xml'))
    ns = {'m': 'http://schemas.openxmlformats.org/officeDocument/2006/math',
          'mc': 'http://schemas.openxmlformats.org/markup-compatibility/2006'}
    for fallback in root.findall('.//mc:Fallback', ns):
        fallback.getparent().remove(fallback)
    counts = {tag: len(root.findall('.//m:'+tag, ns)) for tag in ('oMath', 'f', 'rad', 'sSup', 'sSub', 'm', 'nary')}
    assert counts == {'oMath': 8, 'f': 3, 'rad': 2, 'sSup': 5, 'sSub': 5, 'm': 1, 'nary': 3}


def test_math_fit_measures_the_equation_instead_of_latex_command_length():
    source = SOURCE.read_bytes()
    block = extract_native_text_blocks(source)[0]
    equation = replace(block, bbox=(100, 100, 150, 140), text=r'\mathrm{x}', kind='math', math_latex=r'\mathrm{x}')
    assert _fit_native_block(equation).font_size == block.font_size
    long = replace(equation, math_latex=FORMULAS[2][1])
    fitted = _fit_native_block(long)
    assert fitted.bbox == long.bbox and fitted.font_size < long.font_size
    assert _math_dimensions(_latex_to_omml(fitted.math_latex, font_size=fitted.font_size), fitted.font_size)[0] <= 48


def test_formula_fragments_are_removed_from_a_block_spanning_multiple_equations():
    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    for y, text in [(50, 'x=1'), (75, 'y=2'), (100, 'z=3'), (125, 'Keep this text')]:
        page.insert_text((50, y), text, fontsize=10)
    block = NativeTextBlock('mixed', 1, (40, 35, 200, 130), 'x=1\ny=2\nz=3\nKeep this text')
    equations = [replace(block, block_id=str(y), bbox=(45, y-12, 80, y+3), kind='math')
                 for y in (50, 75, 100)]
    result = formula_layout._remove_formula_fragments([block], page, equations)
    assert len(result) == 1
    assert result[0].text == 'Keep this text'
    assert result[0].bbox[1] > 110
    assert formula_layout._remove_formula_fragments([replace(block, bbox=(40, 35, 100, 105))],
                                                     page, equations) == []


def test_formula_fragment_removal_preserves_equation_labels_and_nearby_text():
    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    page.insert_text((50, 70), 'Before x=1 after', fontsize=10)
    block = NativeTextBlock('mixed', 1, (45, 55, 200, 75), 'Before x=1 after')
    rect = page.search_for('x=1')[0]
    equation = replace(block, bbox=tuple(rect), kind='math')
    label = replace(block, block_id='label', text='(3.2)')
    result = formula_layout._remove_formula_fragments([block, label], page, [equation])
    assert result[0].text == 'Before  after'
    assert result[1] == label


def test_restoration_does_not_consume_nearby_text_in_a_mostly_formula_block(monkeypatch):
    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    page.insert_text((50, 72), 'Before', fontsize=10)
    page.insert_text((50, 88), 'x=1', fontsize=10)
    page.draw_line((46, 92), (86, 92))
    page.draw_line((10, 20), (200, 20))
    block = NativeTextBlock('mixed', 1, (50, 61, 82, 91), 'Before\nx=1',
                            page_width=300, page_height=200)
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {'raw_pages': ['<|ref|>equation<|/ref|><|det|>[[150,365,290,465]]<|/det|>x=1']}
    monkeypatch.setattr(formula_layout.requests, 'post', lambda *args, **kwargs: Response())
    result = formula_layout.restore_formula_layout([block], doc.tobytes(), 'http://ocr/ocr')
    assert next(b for b in result if b.block_id == 'mixed').text == 'Before'
    equation = next(b for b in result if b.kind == 'math')
    assert equation.bbox[1] >= 73
    assert equation.bbox[0] == 46 and equation.bbox[3] == 92


def test_formula_textboxes_keep_source_positions_and_fit_all_math_components():
    block = NativeTextBlock('eq', 1, (100, 100, 150, 115), r'\frac{2}{3}',
                            kind='math', math_latex=r'\frac{2}{3}')
    block = _fit_native_block(block)
    node = _textbox_xml(block, 1)
    ns = {'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
          'wps': 'http://schemas.microsoft.com/office/word/2010/wordprocessingShape',
          'v': 'urn:schemas-microsoft-com:vml',
          'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
          'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing',
          'm': 'http://schemas.openxmlformats.org/officeDocument/2006/math'}
    assert node.find('.//a:spAutoFit', ns) is None
    assert 'mso-fit-shape-to-text:f' in node.find('.//v:textbox', ns).get('style')
    assert node.find('.//wp:positionH/wp:posOffset', ns).text == str(100*12700)
    assert node.find('.//wp:positionV/wp:posOffset', ns).text == str(100*12700)
    assert node.find('.//wp:extent', ns).get('cx') == str(50*12700)
    assert node.find('.//wp:extent', ns).get('cy') == str(15*12700)
    assert node.find('.//m:jc', ns).get('{'+ns['m']+'}val') == 'left'
    sizes = [s.get('{'+ns['w']+'}val') for s in node.findall('.//m:ctrlPr/w:rPr/w:sz', ns)]
    assert sizes and set(sizes) == {str(round(block.font_size*2))}
    assert node.find('.//w:spacing', ns).get('{'+ns['w']+'}after') == '0'
    text = _textbox_xml(replace(block, kind='text', math_latex=None), 2)
    assert text.find('.//a:spAutoFit', ns) is None
    assert text.find('.//a:noAutofit', ns) is not None


@pytest.mark.parametrize('latex', [value for _, value in FORMULAS])
def test_formula_fit_keeps_bounds_for_fractions_roots_scripts_matrices_and_operators(latex):
    block = NativeTextBlock('eq', 1, (50, 100, 160, 150), latex, font_size=12,
                            kind='math', math_latex=latex)
    fitted = _fit_native_block(block)
    width, height = _math_dimensions(_latex_to_omml(latex, font_size=fitted.font_size), fitted.font_size)
    assert fitted.bbox == block.bbox
    assert width <= 108 and height <= 48


def test_pdf_actualtext_does_not_replace_visible_glyph_geometry():
    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    page.insert_text((50, 100), 'x', fontsize=12)
    content = page.get_contents()[0]
    latex = (r'\frac{n(n+1)(2n+1)}{6}').encode('utf-16-be').hex()
    doc.update_stream(content, f'/Span << /ActualText <feff{latex}> >> BDC\n'.encode()
                      + doc.xref_stream(content) + b'\nEMC')
    assert 'frac' in page.get_text()
    blocks = extract_native_text_blocks(doc.tobytes())
    assert blocks[0].text == 'x'
    assert _fit_native_block(blocks[0]).bbox == blocks[0].bbox


def test_missing_coordinates_are_not_silently_accepted(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {'markdown': 'x=1'}
    monkeypatch.setattr(formula_layout.requests, 'post', lambda *args, **kwargs: Response())
    source = SOURCE.read_bytes()
    with pytest.raises(RuntimeError, match='missing page coordinates'):
        formula_layout.restore_formula_layout(extract_native_text_blocks(source), source, 'http://ocr/ocr')


def test_formula_verification_uses_source_glyphs_and_existing_request_settings(monkeypatch):
    from pdf_docx_mcp.llm_translate import TranslationConfig

    source = {'id': 'eq1', 'text': r'\frac{\lim}{n}',
              'glyphs': [{'text': '2', 'bbox': [10, 10, 20, 20], 'size': 12}],
              'rules': [[10, 22, 30, 23]]}
    calls = []
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {'choices': [{'message': {'content': '[{"id":"eq1","text":"x^2"}]'}, 'finish_reason': 'stop'}]}
    def post(url, payload, headers, config):
        calls.append((url, payload, config))
        return Response()
    monkeypatch.setattr(formula_layout, '_post_translation', post)
    config = TranslationConfig('http://gateway/v1', None, 'current-model', max_tokens=32000)
    assert formula_layout._verify_formulas([source], config, None) == {'eq1': 'x^2'}
    assert calls[0][0] == 'http://gateway/v1/chat/completions'
    assert calls[0][1]['model'] == 'current-model' and calls[0][1]['max_tokens'] == 32000
    assert '"glyphs"' in calls[0][1]['messages'][0]['content']
    assert calls[0][2].timeout_ms == 200000


def test_repeated_inline_occurrences_do_not_wrap_existing_math(monkeypatch):
    source, _ = restored(monkeypatch)
    monkeypatch.setattr(formula_layout, '_inline_math', lambda line: [('F=ma', 'F=ma'), ('F=ma', 'F=ma')])
    blocks = formula_layout.restore_formula_layout(extract_native_text_blocks(source), source, 'http://ocr/ocr')
    inline = next(b.text for b in blocks if 'Inline equation:' in b.text)
    assert inline.count(r'\(F=ma\)') == 1
    assert r'\(\(' not in inline


def test_verification_retries_only_formula_with_missing_source_number(monkeypatch):
    from pdf_docx_mcp.llm_translate import TranslationConfig

    sources = [{'id': 'good', 'text': 'x^2', 'glyphs': [{'text': 'x2'}]},
               {'id': 'bad', 'text': 'y', 'glyphs': [{'text': 'y1'}]}]
    calls = []
    def verify(batch, config):
        calls.append([item['id'] for item in batch])
        return {'good': 'x^2', 'bad': 'y'} if len(calls) == 1 else {'bad': 'y_1'}
    monkeypatch.setattr(formula_layout, '_verify_formula_batch', verify)
    config = TranslationConfig('http://gateway/v1', None, 'current-model')
    assert formula_layout._verify_formulas(sources, config, None) == {'good': 'x^2', 'bad': 'y_1'}
    assert calls == [['good', 'bad'], ['bad']]


@pytest.mark.parametrize('first_response', [{}, {'eq': ''}, {'eq': 'x'}])
def test_verification_retries_missing_empty_or_incomplete_formula(monkeypatch, first_response):
    from pdf_docx_mcp.llm_translate import TranslationConfig

    calls = []
    def verify(batch, config):
        calls.append(batch)
        return first_response if len(calls) == 1 else {'eq': 'x_1'}
    monkeypatch.setattr(formula_layout, '_verify_formula_batch', verify)
    config = TranslationConfig('http://gateway/v1', None, 'current-model')
    source = {'id': 'eq', 'text': 'x', 'glyphs': [{'text': 'x1'}]}
    assert formula_layout._verify_formulas([source], config, None) == {'eq': 'x_1'}
    assert len(calls) == 2


def test_verification_stops_after_three_incomplete_responses(monkeypatch):
    from pdf_docx_mcp.llm_translate import TranslationConfig

    calls = []
    def verify(batch, config):
        calls.append(batch)
        return {'eq': 'x'}
    monkeypatch.setattr(formula_layout, '_verify_formula_batch', verify)
    config = TranslationConfig('http://gateway/v1', None, 'current-model')
    source = {'id': 'eq', 'text': 'x', 'glyphs': [{'text': 'x1'}]}
    with pytest.raises(RuntimeError, match='eq'):
        formula_layout._verify_formulas([source], config, None)
    assert len(calls) == 3


def test_verification_retries_invalid_json(monkeypatch):
    import json
    from pdf_docx_mcp.llm_translate import TranslationConfig

    calls = []
    def verify(batch, config):
        calls.append(batch)
        if len(calls) == 1:
            raise json.JSONDecodeError('Invalid model response', '', 0)
        return {'eq': 'x_1'}
    monkeypatch.setattr(formula_layout, '_verify_formula_batch', verify)
    config = TranslationConfig('http://gateway/v1', None, 'current-model')
    source = {'id': 'eq', 'text': 'x', 'glyphs': [{'text': 'x1'}]}
    assert formula_layout._verify_formulas([source], config, None) == {'eq': 'x_1'}
    assert len(calls) == 2


def test_equation_array_keeps_columns_with_whitespace_in_alignment():
    from pdf_docx_mcp.docx_gen import _latex_to_omml

    if not shutil.which('pandoc'):
        pytest.skip('Pandoc is required for editable equations')
    formula = r'\left\{\begin{array}{l l}x&=1\\y&=2\end{array}\right.'
    xml = _latex_to_omml(formula)
    assert xml is not None and '<m:m>' in xml


@pytest.mark.parametrize('spans,expected', [
    ([('·', 'Symbol', 0), (' List item', 'Arial', 0)], False),
    ([('N-gram ', 'Arial', 0), ('+', 'MTSYN', 0), (' Conditional random field', 'Arial', 0)], False),
    ([('pre-training ', 'Arial', 0), ('+', 'MTSYN', 0), (' fine-tuning', 'Arial', 0)], False),
    ([('https://example.org/a-b-c', 'Arial', 0)], False),
    ([('Version 1.2.3 and release-2026-10-10', 'Arial', 0)], False),
    ([('max_seq_len=512', 'Arial', 0)], False),
    ([('top_k=10', 'Arial', 0)], False),
    ([('i+=1', 'Arial', 0)], False),
    ([('GPT-3', 'Arial', 0)], False),
    ([('com/', 'Arial', 0)], False),
    ([('</w>', 'Arial', 0)], False),
    ([('x=1; y=x+2', 'Courier', 8)], False),
    ([('References', 'Arial', 0), ('1', 'Arial', 1)], False),
    ([('x=1', 'Arial', 0)], True),
    ([('E=mc', 'Arial', 0), ('2', 'Arial', 1)], True),
    ([('x', 'Arial', 0), ('2', 'Arial', 1)], True),
    ([('a+b', 'MTMI', 2)], True),
    ([('(', 'MTSYN', 0), ('1 2', 'CambriaMath', 0), (')', 'MTSYN', 0)], True),
    ([('x=a+b+c+d+e+f+g+h+i+j+k', 'CambriaMath', 0)], True),
])
def test_display_selection_distinguishes_notation_from_prose_and_code(spans, expected):
    line = {'spans': [{'text': text, 'font': font, 'flags': flags} for text, font, flags in spans]}
    assert formula_layout._is_display_formula_line(line) is expected


def test_inline_math_survives_when_page_does_not_need_formula_ocr(monkeypatch):
    source = SOURCE.read_bytes()
    monkeypatch.setattr(formula_layout, '_is_display_formula_line', lambda line: False)
    def unexpected_ocr(*args, **kwargs):
        pytest.fail('Inline math must not require a page OCR request')
    monkeypatch.setattr(formula_layout.requests, 'post', unexpected_ocr)
    blocks = formula_layout.restore_formula_layout(extract_native_text_blocks(source), source, 'http://ocr/ocr')
    assert any(r'\(F=ma\)' in b.text for b in blocks)


def test_plain_document_does_not_call_formula_ocr_but_scanned_page_does(monkeypatch):
    doc = fitz.open()
    doc.new_page().insert_text((50, 100), 'Ordinary document text without equations.')
    source = doc.tobytes()
    blocks = extract_native_text_blocks(source)
    calls = []
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {'raw_pages': ['']}
    def post(*args, **kwargs):
        calls.append(args)
        return Response()
    monkeypatch.setattr(formula_layout.requests, 'post', post)
    formula_layout.restore_formula_layout(blocks, source, 'http://ocr/ocr')
    assert not calls
    scan_blocks = [replace(b, background_color=0xFFFFFF) for b in blocks]
    formula_layout.restore_formula_layout(scan_blocks, source, 'http://ocr/ocr')
    assert len(calls) == 1


def test_formula_glyphs_exclude_neighbouring_line_touching_formula_bounds():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 70), '24', fontsize=10)
    page.insert_text((50, 85), 'x=1', fontsize=10)
    rect = fitz.Rect(49, 72, 80, 90)
    previous = page.get_text('dict')['blocks'][0]['lines'][0]['spans'][0]
    assert rect.intersects(previous['bbox'])
    glyphs = formula_layout._formula_glyphs(page, rect)
    assert ''.join(g['text'] for g in glyphs).strip() == 'x=1'


def test_formula_glyphs_clip_text_inside_a_shared_span():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 100), 'x=1 987', fontsize=10)
    span = page.get_text('rawdict')['blocks'][0]['lines'][0]['spans'][0]
    one = next(c for c in span['chars'] if c['c'] == '1')
    rect = fitz.Rect(49, 80, one['bbox'][2] + 0.1, 105)
    glyphs = formula_layout._formula_glyphs(page, rect)
    assert ''.join(g['text'] for g in glyphs).strip() == 'x=1'
    assert glyphs[0]['bbox'][2] < span['bbox'][2]


def test_verification_retries_only_unbuildable_word_formula(monkeypatch):
    calls = []
    sources = [
        {'id': 'good', 'text': 'x^2', 'glyphs': [{'text': 'x2'}]},
        {'id': 'bad', 'text': 'y_1', 'glyphs': [{'text': 'y1'}]},
    ]

    def verify(batch, config):
        calls.append(batch)
        return {'good': 'x^2', 'bad': r'y=\frac{1}'} if len(calls) == 1 else {'bad': 'y_1'}

    monkeypatch.setattr(formula_layout, '_verify_formula_batch', verify)
    config = formula_layout.TranslationConfig('http://test', '', 'test', concurrency=1)
    assert formula_layout._verify_formulas(sources, config, None) == {'good': 'x^2', 'bad': 'y_1'}
    assert [[item['id'] for item in batch] for batch in calls] == [['good', 'bad'], ['bad']]
    assert 'editable Word math' in calls[1][0]['validation_error']


@pytest.mark.parametrize('hyphen', [r'\mathchar`-', r'\mathchar`\-'])
def test_editable_math_accepts_tex_character_hyphen_without_changing_formula(hyphen):
    formula = r'\mathrm{BLEU' + hyphen + r'N}(\mathbf{x})=b(\mathbf{x})\cdot\exp\left(\sum_{N=1}^{N^{\prime}}\alpha_N\log P_N\right)'
    xml = _latex_to_omml(formula)
    assert xml is not None
    root = etree.fromstring(f'<root xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">{xml}</root>'.encode())
    ns = {'m': 'http://schemas.openxmlformats.org/officeDocument/2006/math'}
    assert 'BLEU-N' in ''.join(root.xpath('.//m:t/text()', namespaces=ns))
    assert len(root.findall('.//m:nary', ns)) == 1
    assert ''.join(root.xpath('.//m:sub//m:t/text()', namespaces=ns)).startswith('N=1')
    assert root.xpath('.//m:chr/@m:val', namespaces=ns) == ['∑']


def test_formula_verification_accepts_equivalent_hyphen_without_model_retry(monkeypatch):
    calls = []
    latex = r'\mathrm{BLEU\mathchar`-N}(x)=\sum_{N=1}^{N^{\prime}}\alpha_N P_N'

    def verify(batch, config):
        calls.append(batch)
        return {'eq': latex}

    monkeypatch.setattr(formula_layout, '_verify_formula_batch', verify)
    source = {'id': 'eq', 'text': latex, 'glyphs': [{'text': 'BLEU-N(x) N=1'}]}
    config = formula_layout.TranslationConfig('http://test', '', 'test', concurrency=1)
    assert formula_layout._verify_formulas([source], config, None) == {'eq': latex}
    assert len(calls) == 1


def test_equation_label_does_not_crop_formula_tail_outside_member_bounds(monkeypatch):
    doc = fitz.open()
    page = doc.new_page(width=400, height=200)
    page.insert_text((50, 100), 'x=1', fontsize=12)
    page.insert_text((100, 102), '+b1', fontsize=12)
    page.insert_text((250, 100), '(2.24)', fontsize=12)
    pdf = doc.tobytes()
    spans = [span for block in page.get_text('dict')['blocks'] if block['type'] == 0
             for line in block['lines'] for span in line['spans']]
    blocks = [NativeTextBlock(str(i), 1, tuple(span['bbox']), span['text'],
                              page_width=400, page_height=200) for i, span in enumerate(spans)]
    captured = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {'raw_pages': ['<|ref|>equation<|/ref|><|det|>[[120,420,900,510]]<|/det|>x=1+b_1 \\quad (2.24)']}

    monkeypatch.setattr(formula_layout.requests, 'post', lambda *a, **k: Response())
    monkeypatch.setattr(formula_layout, '_is_display_formula_line', lambda _: True)

    def verify(sources, *args):
        captured.extend(sources)
        return {item['id']: item['text'] for item in sources}

    monkeypatch.setattr(formula_layout, '_verify_formulas', verify)
    result = formula_layout.restore_formula_layout(blocks, pdf, 'http://ocr', verification_config=True)
    text = ''.join(g['text'] for g in captured[0]['glyphs'])
    assert text == 'x=1+b1'
    assert '(2.24)' not in text
    formula = next(block for block in result if block.kind == 'math')
    assert formula.bbox[2] > 110
    assert formula.bbox[2] < 250
    assert any(block.text == '(2.24)' for block in result)
    assert not any(block.text == '+b1' for block in result)
