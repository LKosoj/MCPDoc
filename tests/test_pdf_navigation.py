import io
import zipfile

import fitz
from lxml import etree

from pdf_docx_mcp.docx_gen import _build_docx_with_native_layout
from pdf_docx_mcp.native_layout import extract_native_text_blocks


def navigation_pdf():
    doc = fitz.open()
    for _ in range(4):
        doc.new_page(width=420, height=595)
    page = doc[0]
    page.insert_text((40, 50), 'Table of contents', fontsize=22)
    entries = [(1, 'First chapter', 2, 100), (2, 'A subsection', 3, 100), (2, 'Another subsection', 3, 350), (1, 'Final chapter', 4, 100)]
    for index, (_, title, target, target_y) in enumerate(entries):
        y = 100 + index * 50
        page.insert_text((40, y), f'{title} ........ {target}', fontsize=14)
        page.insert_link({'kind': fitz.LINK_GOTO, 'from': fitz.Rect(40, y-16, 360, y+4), 'page': target-1, 'to': fitz.Point(40, target_y-20)})
        section = doc[target-1]
        section.insert_text((40, target_y), title, fontsize=22)
        section.insert_text((40, target_y+60), f'Editable text on page {target}.', fontsize=12)
        section.insert_text((40, target_y+130), 'Back to contents', fontsize=12)
        section.insert_link({'kind': fitz.LINK_GOTO, 'from': fitz.Rect(40, target_y+114, 170, target_y+134), 'page': 0, 'to': fitz.Point(0, 0)})
    doc.set_toc([list(item) for item in entries])
    return doc.tobytes()


def test_fixture_has_clickable_contents_and_nested_outline():
    doc = fitz.open(stream=navigation_pdf(), filetype='pdf')
    assert len(doc) == 4
    assert [link['page'] for link in doc[0].get_links()] == [1, 2, 2, 3]
    assert [item[0] for item in doc.get_toc()] == [1, 2, 2, 1]
    assert all(doc[page].get_links()[0]['page'] == 0 for page in (1, 2, 3))


def test_native_docx_preserves_contents_targets_and_outline():
    source = navigation_pdf()
    blocks = extract_native_text_blocks(source)
    data = _build_docx_with_native_layout(blocks, source)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = etree.fromstring(archive.read('word/document.xml'))
    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main', 'mc': 'http://schemas.openxmlformats.org/markup-compatibility/2006'}
    anchors = root.xpath('//mc:Choice//w:hyperlink/@w:anchor', namespaces=ns)
    assert len(anchors) == 8
    assert anchors.count('pdfdocx_page_1') == 4
    assert len(set(anchors)) == 5
    assert set(root.xpath('//w:bookmarkStart/@w:name', namespaces=ns)) == set(anchors)
    levels = root.xpath('//mc:Choice//w:outlineLvl/@w:val', namespaces=ns)
    assert levels == ['0', '1', '1', '0']


def test_linked_entries_in_one_text_block_keep_separate_targets():
    doc = fitz.open()
    for _ in range(3):
        doc.new_page(width=420, height=595)
    doc[0].insert_textbox(fitz.Rect(40, 80, 350, 180), 'First chapter\nSecond chapter', fontsize=12)
    lines = doc[0].get_text('dict')['blocks'][0]['lines']
    for target, line in enumerate(lines, start=1):
        doc[0].insert_link({'kind': fitz.LINK_GOTO, 'from': fitz.Rect(line['bbox']), 'page': target, 'to': fitz.Point(0, 0)})
    blocks = extract_native_text_blocks(doc.tobytes())
    assert [(block.text, block.link_page) for block in blocks] == [('First chapter', 2), ('Second chapter', 3)]


def test_plain_pdf_does_not_gain_an_invented_contents_or_outline():
    doc = fitz.open()
    page = doc.new_page(width=420, height=595)
    page.insert_text((40, 80), 'Table of contents', fontsize=22)
    page.insert_text((40, 140), 'Plain text without actual navigation', fontsize=12)
    source = doc.tobytes()
    with zipfile.ZipFile(io.BytesIO(_build_docx_with_native_layout(extract_native_text_blocks(source), source))) as archive:
        xml = archive.read('word/document.xml')
    assert b'w:hyperlink' not in xml
    assert b'w:bookmarkStart' not in xml
    assert b'w:outlineLvl' not in xml


def test_exported_pdf_keeps_links_to_sections_after_translation(tmp_path):
    import shutil
    import subprocess
    import pytest
    from pdf_docx_mcp.native_layout import apply_block_translations

    executable = shutil.which('libreoffice')
    if not executable:
        pytest.skip('LibreOffice is required to verify actual PDF export')
    source = navigation_pdf()
    blocks = extract_native_text_blocks(source)
    translations = {block.block_id: 'Перевод: '+block.text for block in blocks}
    translated = apply_block_translations(blocks, translations)
    path = tmp_path / 'navigation.docx'
    path.write_bytes(_build_docx_with_native_layout(translated, source))
    subprocess.run([executable, '-env:UserInstallation='+ (tmp_path / 'profile').as_uri(), '--headless', '--convert-to', 'pdf', '--outdir', str(tmp_path), str(path)], check=True, capture_output=True, timeout=60)
    result = fitz.open(tmp_path / 'navigation.pdf')
    assert len(result) == 4
    links = sorted(result[0].get_links(), key=lambda link: link['from'].y0)
    targets = list(dict.fromkeys((link['page'], round(link['to'].y, 2)) for link in links))
    assert [page for page, _ in targets] == [1, 2, 2, 3]
    assert targets[2][1] - targets[1][1] > 200
    assert all(result[page].get_links() for page in (1, 2, 3))
    assert all(link['page'] == 0 for page in (1, 2, 3) for link in result[page].get_links())
    outline = result.get_toc()
    assert [(level, page) for level, _, page in outline] == [(1, 2), (2, 3), (2, 3), (1, 4)]
    assert [title for _, title, _ in outline] == ['Перевод: First chapter', 'Перевод: A subsection', 'Перевод: Another subsection', 'Перевод: Final chapter']
