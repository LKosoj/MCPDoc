from dataclasses import asdict
from unittest.mock import Mock

import fitz
import pytest

from pdf_docx_mcp import ocr_consensus as consensus
from pdf_docx_mcp.native_layout import NativeTextBlock, _tesseract_confidence, extract_native_text_blocks


def block(page, text):
    return NativeTextBlock(f'p{page}_b1', page, (20, 30, 300, 60), text,
                           font_size=12, page_width=595, page_height=842)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(consensus.settings, 'deepseek_ocr_url', 'http://ocr/ocr')
    monkeypatch.setattr(consensus.settings, 'translation_base_url', 'http://llm/v1')
    monkeypatch.setattr(consensus.settings, 'translation_api_key', None)


def test_quality_detects_low_confidence_and_garbage_but_keeps_short_labels():
    normal = 'This is readable text with ordinary words.'
    assert consensus.low_quality_reason(normal, {'words': 8, 'mean_confidence': 95, 'low_confidence_ratio': 0}) is None
    assert consensus.low_quality_reason(normal, {'words': 8, 'mean_confidence': 74, 'low_confidence_ratio': 0})
    assert consensus.low_quality_reason(normal, {'words': 8, 'mean_confidence': 80, 'low_confidence_ratio': .25})
    assert consensus.low_quality_reason('Chapter 1', {}) is None
    assert consensus.low_quality_reason(normal * 4 + '�' * 8, {})


def test_good_pages_do_not_call_other_ocr_or_llm(monkeypatch, configured):
    forbidden = Mock(side_effect=AssertionError('must not be called'))
    monkeypatch.setattr(consensus, 'parse_with_docling', forbidden)
    monkeypatch.setattr(consensus, 'ocr_pdf_with_deepseek', forbidden)
    monkeypatch.setattr(consensus, '_merge_page_text', forbidden)
    blocks = [block(1, 'Good text.')]
    assert consensus.repair_low_quality_pages(blocks, {1: {'words': 2, 'mean_confidence': 99, 'low_confidence_ratio': 0}}, b'invalid unused PDF') is blocks


def test_only_bad_page_is_reconciled_and_geometry_is_preserved(monkeypatch, configured):
    document = fitz.open()
    document.new_page().insert_text((20, 40), 'Good page')
    document.new_page().insert_text((20, 40), 'Bad page')
    seen = []

    def docling(data, **kwargs):
        with fitz.open(stream=data, filetype='pdf') as selected:
            assert len(selected) == 1
            seen.append(selected[0].get_text().strip())
        assert kwargs['force_ocr'] is True
        return 'Corrected text'

    monkeypatch.setattr(consensus, 'parse_with_docling', docling)
    monkeypatch.setattr(consensus, 'ocr_pdf_with_deepseek', Mock(return_value='Corrected text'))
    monkeypatch.setattr(consensus, '_merge_page_text', lambda blocks, a, b: {blocks[0].block_id: 'Corrected text'})
    blocks = [block(1, 'Good text'), block(2, 'Bad text')]
    quality = {1: {'words': 2, 'mean_confidence': 99, 'low_confidence_ratio': 0}, 2: {'words': 2, 'mean_confidence': 40, 'low_confidence_ratio': 1}}
    result = consensus.repair_low_quality_pages(blocks, quality, document.tobytes())
    assert seen == ['Bad page']
    assert result[0] == blocks[0]
    assert result[1].text == 'Corrected text'
    assert {k: v for k, v in asdict(result[1]).items() if k != 'text'} == {k: v for k, v in asdict(blocks[1]).items() if k != 'text'}


def test_failed_additional_ocr_keeps_original(monkeypatch, configured):
    monkeypatch.setattr(consensus, 'parse_with_docling', Mock(side_effect=RuntimeError('unavailable')))
    document = fitz.open()
    document.new_page()
    original = [block(1, 'Original text')]
    events = []
    result = consensus.repair_low_quality_pages(original, {1: {'words': 2, 'mean_confidence': 40, 'low_confidence_ratio': 1}}, document.tobytes(), progress_callback=events.append)
    assert result == original
    assert 'original text retained' in events[-1]['detail']


@pytest.mark.parametrize('content,finish', [
    ('[{"id":"wrong","text":"Price 12"}]', 'stop'),
    ('[{"id":"p1_b1","text":"Price 999"}]', 'stop'),
    ('[{"id":"p1_b1","text":null}]', 'stop'),
    ('[{"id":"p1_b1","text":"Price 12"}]', 'length'),
])
def test_invalid_model_corrections_are_rejected(monkeypatch, configured, content, finish):
    response = Mock()
    response.json.return_value = {'choices': [{'finish_reason': finish, 'message': {'content': content}}]}
    monkeypatch.setattr(consensus.requests, 'post', Mock(return_value=response))
    with pytest.raises(ValueError):
        consensus._merge_page_text([block(1, 'Price 12')], 'Price 12', 'Price 12')


def test_model_receives_three_texts_without_images(monkeypatch, configured):
    response = Mock()
    response.json.return_value = {'choices': [{'finish_reason': 'stop', 'message': {'content': '[{"id":"p1_b1","text":"Price 12"}]'}}]}
    post = Mock(return_value=response)
    monkeypatch.setattr(consensus.requests, 'post', post)
    assert consensus._merge_page_text([block(1, 'Prlce 12')], 'Price 12', 'Price 12') == {'p1_b1': 'Price 12'}
    messages = post.call_args.kwargs['json']['messages']
    assert all(isinstance(message['content'], str) for message in messages)
    assert 'docling_easyocr' in messages[1]['content'] and 'deepseek' in messages[1]['content']
    assert 'data:image' not in str(messages)


def test_actual_tesseract_returns_word_confidence():
    document = fitz.open()
    page = document.new_page()
    page.insert_text((50, 100), 'Readable words with clear printing', fontsize=20)
    quality = _tesseract_confidence(page, 'eng', 200)
    assert quality['words'] >= 5
    assert quality['mean_confidence'] > 75
    assert quality['low_confidence_ratio'] < .2


def test_parallel_ocr_collects_quality_for_each_page_in_order():
    document = fitz.open()
    for index in range(8):
        image = fitz.open()
        page = image.new_page()
        page.insert_text((50, 100), f'Page {index + 1} has readable printed words', fontsize=20)
        document.new_page().insert_image(page.rect, stream=page.get_pixmap(dpi=200).tobytes('png'))
    quality = {}
    blocks = extract_native_text_blocks(document.tobytes(), ocr=True, language='eng', ocr_quality=quality)
    assert list(quality) == list(range(1, 9))
    assert [item.page for item in blocks] == sorted(item.page for item in blocks)
    assert all(item['words'] > 0 and 0 <= item['mean_confidence'] <= 100 for item in quality.values())


def test_unconfirmed_illustration_noise_can_be_removed_but_real_code_stays(monkeypatch, configured):
    from dataclasses import replace
    import io
    import zipfile
    from PIL import Image
    from pdf_docx_mcp.docx_gen import _build_docx_with_native_layout

    document = fitz.open()
    page = document.new_page()
    stream = io.BytesIO()
    Image.new('RGB', (100, 100), 'red').save(stream, format='PNG')
    page.insert_image(page.rect, stream=stream.getvalue())
    original = [block(1, 'A real title'),
                replace(block(1, '=\nnoise\n?'), block_id='noise', kind='code'),
                replace(block(1, 'import os\nprint(os.name)'), block_id='code', kind='code', bbox=(20, 100, 300, 150))]
    monkeypatch.setattr(consensus, 'parse_with_docling', Mock(return_value='A real title\nimport os\nprint(os.name)'))
    monkeypatch.setattr(consensus, 'ocr_pdf_with_deepseek', Mock(return_value='A real title\nimport os\nprint(os.name)'))
    response = Mock()
    response.json.return_value = {'choices': [{'finish_reason': 'stop', 'message': {'content': '[{"id":"p1_b1","text":"A real title"},{"id":"noise","text":""},{"id":"code","text":"import os\\nprint(os.name)"}]'}}]}
    monkeypatch.setattr(consensus.requests, 'post', Mock(return_value=response))
    result = consensus.repair_low_quality_pages(original, {1: {'words': 3, 'mean_confidence': 40, 'low_confidence_ratio': 1}}, document.tobytes())
    assert [item.block_id for item in result] == ['p1_b1', 'code']
    assert result[1] == original[2]
    with zipfile.ZipFile(io.BytesIO(_build_docx_with_native_layout(result, document.tobytes()))) as archive:
        assert any(name.startswith('word/media/') for name in archive.namelist())
        xml = archive.read('word/document.xml').decode()
        assert 'noise' not in xml and 'import os' in xml
