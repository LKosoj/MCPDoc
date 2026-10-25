from pdf_docx_mcp.native_layout import (
    NativeTextBlock,
    _filter_page_furniture,
    _sort_reading_order,
    apply_block_translations,
    native_blocks_to_markdown,
)


def _block(block_id, page, bbox, text, role="paragraph"):
    return NativeTextBlock(
        block_id=block_id,
        page=page,
        bbox=bbox,
        text=text,
        role=role,
        font_size=10,
        page_width=600,
        page_height=800,
    )


def test_filter_page_furniture_removes_repeated_headers_and_page_numbers():
    blocks = [
        _block("p1_h", 1, (40, 10, 300, 24), "Document title", "header"),
        _block("p1_b", 1, (40, 80, 300, 110), "First page text"),
        _block("p1_f", 1, (290, 760, 310, 775), "1", "footer"),
        _block("p2_h", 2, (40, 10, 300, 24), "Document title", "header"),
        _block("p2_b", 2, (40, 80, 300, 110), "Second page text"),
        _block("p2_f", 2, (290, 760, 310, 775), "2", "footer"),
    ]

    filtered = _filter_page_furniture(blocks)

    assert [block.block_id for block in filtered] == ["p1_b", "p2_b"]


def test_sort_reading_order_keeps_left_column_before_right_column():
    blocks = [
        _block("right_top", 1, (330, 90, 560, 120), "Right top"),
        _block("left_bottom", 1, (40, 160, 270, 190), "Left bottom"),
        _block("title", 1, (40, 30, 560, 55), "Title", "heading"),
        _block("left_top", 1, (40, 90, 270, 120), "Left top"),
        _block("right_bottom", 1, (330, 160, 560, 190), "Right bottom"),
    ]

    ordered = _sort_reading_order(blocks)

    assert [block.block_id for block in ordered] == [
        "title",
        "left_top",
        "left_bottom",
        "right_top",
        "right_bottom",
    ]


def test_apply_block_translations_preserves_geometry_and_markdown_order():
    blocks = [
        _block("a", 1, (10, 10, 100, 30), "Original A"),
        _block("b", 1, (10, 40, 100, 60), "Original B"),
    ]

    translated = apply_block_translations(blocks, {"b": "Translated B"})
    markdown = native_blocks_to_markdown(translated)

    assert translated[0].bbox == blocks[0].bbox
    assert translated[1].bbox == blocks[1].bbox
    assert "Original A" in markdown
    assert "Translated B" in markdown


def test_code_keeps_indentation_comments_and_is_not_translated():
    import fitz
    from pdf_docx_mcp.native_layout import extract_native_text_blocks

    code = '# Training rounds\nnum_epochs = 5\nif num_epochs:\n    save_dir = "./checkpoints"'
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 70), code, fontname='cour', fontsize=10)
    blocks = extract_native_text_blocks(doc.tobytes())
    doc.close()
    assert len(blocks) == 1
    block = blocks[0]
    assert block.kind == 'code'
    assert block.text == code
    assert block.font_name == 'Courier New'
    assert apply_block_translations(blocks, {block.block_id: 'Испорченный код'}) == blocks
    assert f'```\n{code}\n```' in native_blocks_to_markdown(blocks)


def test_prose_in_monospace_font_is_still_text():
    import fitz
    from pdf_docx_mcp.native_layout import extract_native_text_blocks

    doc = fitz.open()
    doc.new_page().insert_text((50, 70), 'Explanation of the training process.', fontname='cour')
    blocks = extract_native_text_blocks(doc.tobytes())
    doc.close()
    assert blocks[0].kind == 'text'


def test_short_indented_continuation_stays_with_its_sentence():
    import fitz
    from pdf_docx_mcp.native_layout import extract_native_text_blocks

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 100), '(2) Hidden layer: transform the input vector, the formula', fontname='tiro', fontsize=10)
    page.insert_text((70, 114), 'is:', fontname='tiro', fontsize=10)
    blocks = extract_native_text_blocks(doc.tobytes())
    doc.close()
    assert len(blocks) == 1
    assert blocks[0].text.endswith('formula\nis:')


def test_fragmented_code_line_keeps_real_lines_and_indentation(monkeypatch):
    import fitz
    from pdf_docx_mcp.native_layout import extract_native_text_blocks

    lines = []
    for bbox, text in [
        ((50, 90, 90, 100), 'value'),
        ((95, 90, 100, 100), '='),
        ((105, 90, 120, 100), '5'),
        ((50, 102, 150, 112), '    print(value)'),
    ]:
        lines.append({'bbox': bbox, 'dir': (1, 0), 'spans': [
            {'bbox': bbox, 'text': text, 'size': 10, 'font': 'Courier', 'flags': 8}]})
    original = fitz.Page.get_text

    def fragmented(page, option='text', **kwargs):
        if option == 'dict':
            return {'blocks': [{'type': 0, 'bbox': (50, 90, 150, 112), 'lines': lines}]}
        return original(page, option, **kwargs)

    monkeypatch.setattr(fitz.Page, 'get_text', fragmented)
    doc = fitz.open()
    doc.new_page()
    blocks = extract_native_text_blocks(doc.tobytes())
    doc.close()
    assert blocks[0].kind == 'code'
    assert blocks[0].text == 'value = 5\n    print(value)'
    assert apply_block_translations(blocks, {blocks[0].block_id: 'Неверный перевод'}) == blocks


def test_rotated_wrapped_label_merges_across_pdf_blocks(monkeypatch):
    import fitz
    from pdf_docx_mcp.native_layout import extract_native_text_blocks

    raw = []
    for bbox, text in [
        ((226, 391, 235, 436), 'serves'),
        ((236, 426, 245, 436), 'as'),
        ((226, 450, 235, 485), 'Ming'),
    ]:
        raw.append({'type': 0, 'bbox': bbox, 'lines': [
            {'bbox': bbox, 'dir': (0, -1), 'spans': [
                {'bbox': bbox, 'text': text, 'size': 8.5, 'font': 'Times', 'flags': 0}]}]})
    original = fitz.Page.get_text

    def fragmented(page, option='text', **kwargs):
        return {'blocks': raw} if option == 'dict' else original(page, option, **kwargs)

    monkeypatch.setattr(fitz.Page, 'get_text', fragmented)
    doc = fitz.open()
    doc.new_page()
    blocks = extract_native_text_blocks(doc.tobytes())
    doc.close()
    assert {b.text for b in blocks} == {'serves\nas', 'Ming'}
    label = next(b for b in blocks if b.text.startswith('serves'))
    assert label.bbox == (226, 391, 245, 436)
    assert label.rotation == 270


def test_page_numbers_remain_original_while_body_text_is_translated():
    blocks = [
        _block('roman', 1, (378, 35, 385, 44), 'xi'),
        _block('arabic', 1, (378, 800, 385, 810), '12'),
        _block('body', 1, (50, 300, 120, 315), 'xi'),
    ]
    result = apply_block_translations(blocks, {'roman': 'ксилема', 'arabic': 'двенадцать', 'body': 'текст'})
    assert [b.text for b in result] == ['xi', '12', 'текст']
