from pdf_docx_mcp.page_rendering import adaptive_render_dpi


def test_adaptive_render_dpi_keeps_a4_near_requested_ocr_size():
    dpi = adaptive_render_dpi(
        width_pt=595,
        height_pt=842,
        requested_dpi=220,
        min_long_side=1600,
        max_long_side=2600,
    )

    assert dpi == 220


def test_adaptive_render_dpi_caps_large_pages():
    dpi = adaptive_render_dpi(
        width_pt=1684,
        height_pt=2384,
        requested_dpi=350,
        min_long_side=1600,
        max_long_side=3200,
    )

    assert dpi < 350


def test_adaptive_render_dpi_raises_tiny_pages():
    dpi = adaptive_render_dpi(
        width_pt=200,
        height_pt=300,
        requested_dpi=120,
        min_long_side=1600,
        max_long_side=2600,
    )

    assert dpi > 120
