import io
import zipfile

import fitz
from lxml import etree

from pdf_docx_mcp.native_layout import extract_native_text_blocks, apply_block_translations
from pdf_docx_mcp.docx_gen import _build_docx_with_native_layout


def toc_pdf(first_number="1"):
    doc = fitz.open()
    for _ in range(4):
        doc.new_page(width=600, height=800)
    page = doc[0]
    page.insert_text((40, 35), 'Contents', fontsize=12)
    for y, prefix, title, printed, target in [
        (70, first_number, 'Introduction', '2', 1),
        (90, '1.1', 'Methods', '2', 1),
        (125, '2', 'Results', '4', 3),
    ]:
        page.insert_text((40, y), prefix, fontsize=10)
        page.insert_text((80, y), title + ' . . . . . . . . . . . . . .', fontsize=10)
        page.insert_text((420, y), printed, fontsize=10)
        page.insert_link({'kind': fitz.LINK_GOTO, 'from': fitz.Rect(40, y-10, 440, y+2), 'page': target})
    doc[1].insert_text((40, 70), 'Introduction and methods', fontsize=12)
    doc[2].insert_text((40, 70), 'Further methods', fontsize=12)
    doc[3].insert_text((40, 70), 'Results', fontsize=12)
    return doc.tobytes()


def test_toc_entries_keep_independent_titles_numbers_and_shared_targets():
    blocks = extract_native_text_blocks(toc_pdf())
    entries = [b for b in blocks if b.role == 'toc']
    assert [(b.toc_number, b.text, b.toc_page_label, b.link_page) for b in entries] == [
        ('1', 'Introduction', '2', 2), ('1.1', 'Methods', '2', 2), ('2', 'Results', '4', 4)]
    assert all('. . .' not in b.text for b in entries)
    translated = apply_block_translations(blocks, {entries[0].block_id: 'Введение'})
    entry = next(b for b in translated if b.block_id == entries[0].block_id)
    assert (entry.text, entry.toc_number, entry.toc_page_label) == ('Введение', '1', '2')
    data = _build_docx_with_native_layout(translated, toc_pdf())
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = etree.fromstring(z.read('word/document.xml'))
    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    assert xml.xpath('.//w:tab[@w:leader="dot" and @w:val="right"]', namespaces=ns)
    links = xml.xpath('.//w:hyperlink/@w:anchor', namespaces=ns)
    bookmarks = set(xml.xpath('.//w:bookmarkStart/@w:name', namespaces=ns))
    assert links and set(links).issubset(bookmarks)


def test_toc_wrapped_title_stays_one_entry():
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    page.insert_text((40, 70), '1.1', fontsize=10)
    page.insert_text((80, 70), 'A title with a continuation', fontsize=10)
    page.insert_text((80, 82), 'on the second line . . . . . . . . . .', fontsize=10)
    page.insert_text((420, 82), '2', fontsize=10)
    page.insert_text((40, 102), '2', fontsize=10)
    page.insert_text((80, 102), 'Results . . . . . . . . . . . . . .', fontsize=10)
    page.insert_text((420, 102), '4', fontsize=10)
    entries = [b for b in extract_native_text_blocks(doc.tobytes()) if b.role == 'toc']
    assert len(entries) == 2
    assert entries[0].text == 'A title with a continuation on the second line'
    assert entries[0].toc_number == '1.1'
    assert entries[0].toc_page_label == '2'
    assert entries[0].bbox[3] - entries[0].bbox[1] > 20


def test_resolved_named_links_are_kept_for_toc(monkeypatch):
    original = fitz.Page.get_links

    def named(page):
        return [{**link, 'kind': fitz.LINK_NAMED, 'nameddest': 'section'}
                if link['kind'] == fitz.LINK_GOTO else link for link in original(page)]

    monkeypatch.setattr(fitz.Page, 'get_links', named)
    entries = [b for b in extract_native_text_blocks(toc_pdf()) if b.role == 'toc']
    assert [b.link_page for b in entries] == [2, 2, 4]
    assert all(b.link_position is None for b in entries)


def test_dot_sequences_without_aligned_page_numbers_remain_body_text():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((40, 70), 'Example ... 123', fontsize=10)
    page.insert_text((40, 95), 'A considerably longer example ... 456', fontsize=10)
    assert all(b.role != 'toc' for b in extract_native_text_blocks(doc.tobytes()))


def test_toc_keeps_punctuation_in_section_number():
    entries = [b for b in extract_native_text_blocks(toc_pdf("1.")) if b.role == "toc"]
    assert entries[0].toc_number == "1."
    assert entries[0].text == "Introduction"


def test_markdown_keeps_toc_section_and_page_numbers():
    from pdf_docx_mcp.native_layout import native_blocks_to_markdown

    result = native_blocks_to_markdown(extract_native_text_blocks(toc_pdf()))
    assert '1 Introduction — 2' in result
    assert '1.1 Methods — 2' in result
    assert '2 Results — 4' in result


def test_toc_prefix_and_title_in_one_pdf_span_keep_source_indent():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((40, 70), '1 Methods . . . . . . . . 2', fontsize=10)
    page.insert_text((40, 95), '2 Methods . . . . . . . . 4', fontsize=10)
    entries = [b for b in extract_native_text_blocks(doc.tobytes()) if b.role == 'toc']
    assert len(entries) == 2
    assert entries[0].toc_indent == fitz.get_text_length('1 ', fontsize=10)
    assert entries[0].toc_number == '1'
    assert entries[0].text == 'Methods'
