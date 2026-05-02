from __future__ import annotations

import base64
from typing import Any, Dict, Optional

import requests

from pdf_docx_mcp.config import settings


class MathpixConfigError(RuntimeError):
    pass


def mathpix_ocr(
    image_bytes: bytes, timeout_ms: Optional[int] = None
) -> Dict[str, Any]:
    """
    Вызывает Mathpix OCR для формул. Требуются APP_ID/APP_KEY в настройках.
    Возвращает JSON Mathpix (содержит latex_simplified/latex_styled и др.).
    """
    if not settings.mathpix_app_id or not settings.mathpix_app_key:
        raise MathpixConfigError("Mathpix credentials are not configured")

    payload = {
        "src": (
            f"data:image/png;base64,"
            f"{base64.b64encode(image_bytes).decode('utf-8')}"
        ),
        "formats": ["latex_simplified", "latex_styled", "text"],
    }
    headers = {
        "app_id": settings.mathpix_app_id,
        "app_key": settings.mathpix_app_key,
    }
    resp = requests.post(
        "https://api.mathpix.com/v3/text",
        json=payload,
        headers=headers,
        timeout=(timeout_ms or settings.mathpix_timeout_ms) / 1000.0,
    )
    resp.raise_for_status()
    return resp.json()
