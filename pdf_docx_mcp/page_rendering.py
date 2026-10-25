from __future__ import annotations


def adaptive_render_dpi(
    width_pt: float,
    height_pt: float,
    requested_dpi: int,
    min_long_side: int,
    max_long_side: int,
    min_dpi: int = 72,
    max_dpi: int = 600,
) -> int:
    """Choose a DPI that keeps the rendered page in a useful OCR pixel range."""
    long_side_pt = max(float(width_pt), float(height_pt), 1.0)
    target_dpi = int(requested_dpi or min_dpi)

    min_required_dpi = int((min_long_side * 72 + long_side_pt - 1) // long_side_pt)
    max_allowed_dpi = int(max_long_side * 72 // long_side_pt)
    max_allowed_dpi = max(min_required_dpi, max_allowed_dpi)

    target_dpi = max(target_dpi, min_required_dpi, min_dpi)
    target_dpi = min(target_dpi, max_allowed_dpi, max_dpi)
    return max(min_dpi, target_dpi)
