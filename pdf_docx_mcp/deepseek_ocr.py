from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import re
from typing import Any, Callable, Optional

import requests

from pdf_docx_mcp.page_rendering import adaptive_render_dpi


PAGE_HEADER_RE = re.compile(r"(?m)^(#{1,3}\s*Page\s+)(\d+)(\s*)$")


def _normalize_batch_page_headers(text: str, batch_start: int, batch_end: int) -> str:
    page_count = batch_end - batch_start
    if batch_start == 0 or page_count <= 0:
        return text

    def replace(match: re.Match[str]) -> str:
        page_no = int(match.group(2))
        if 1 <= page_no <= page_count:
            return f"{match.group(1)}{batch_start + page_no}{match.group(3)}"
        return match.group(0)

    return PAGE_HEADER_RE.sub(replace, text)


def _post_batch(
    pdf_bytes: bytes,
    endpoint_url: str,
    prompt_text: str,
    dpi: int,
    timeout: float,
    password: Optional[str],
    batch_start: int,
    batch_end: int,
) -> tuple[int, int, str]:
    try:
        import fitz  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"PyMuPDF import failed: {exc}") from exc

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    files = []
    try:
        if doc.is_encrypted:
            if not password:
                raise ValueError("PDF is encrypted but no password provided")
            if not doc.authenticate(password):
                raise ValueError("Wrong password for encrypted PDF")

        for page_index in range(batch_start, batch_end):
            page = doc[page_index]
            render_dpi = adaptive_render_dpi(
                page.rect.width,
                page.rect.height,
                requested_dpi=dpi,
                min_long_side=1600,
                max_long_side=2200,
            )
            pix = page.get_pixmap(dpi=render_dpi, alpha=False)
            img_bytes = pix.tobytes("png")
            files.append(
                (
                    "files",
                    (
                        f"page_{page_index + 1}.png",
                        img_bytes,
                        "image/png",
                    ),
                )
            )

        response = requests.post(
            endpoint_url,
            data={"prompt": prompt_text},
            files=files,
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        text = payload.get("markdown") or payload.get("text") or ""
        if not text:
            return batch_start, batch_end, ""
        return (
            batch_start,
            batch_end,
            _normalize_batch_page_headers(str(text), batch_start, batch_end),
        )
    finally:
        files.clear()
        doc.close()


def ocr_pdf_with_deepseek(
    pdf_bytes: bytes,
    endpoint_url: str,
    prompt: str,
    dpi: int = 220,
    max_pages: int = 30,
    batch_pages: int = 4,
    timeout_ms: int = 300_000,
    password: Optional[str] = None,
    progress_callback: Optional[Callable[[dict[str, Any]], None]] = None,
    concurrency: int = 1,
) -> str:
    """
    Render PDF pages to images and send them to the existing DeepSeek OCR service.

    The remote service accepts multipart `files` and returns Markdown in the
    `markdown` or `text` field. Batching keeps memory and request size bounded.
    """
    try:
        import fitz  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"PyMuPDF import failed: {exc}") from exc

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if doc.is_encrypted:
            if not password:
                raise ValueError("PDF is encrypted but no password provided")
            if not doc.authenticate(password):
                raise ValueError("Wrong password for encrypted PDF")

        pages_total = min(doc.page_count, max_pages)
        if pages_total <= 0:
            return ""

        if progress_callback:
            progress_callback(
                {
                    "stage": "deepseek_ocr",
                    "event": "start",
                    "current": 0,
                    "total": pages_total,
                }
            )

        batch_size = max(1, batch_pages)
        max_workers = max(1, min(int(concurrency or 1), 8))
        timeout = timeout_ms / 1000.0

        prompt_text = prompt.replace("\\n", "\n")
        batches = [
            (batch_start, min(batch_start + batch_size, pages_total))
            for batch_start in range(0, pages_total, batch_size)
        ]

        results: dict[int, str] = {}
        completed_pages = 0
        if max_workers == 1:
            for batch_start, batch_end in batches:
                result_start, result_end, text = _post_batch(
                    pdf_bytes,
                    endpoint_url,
                    prompt_text,
                    dpi,
                    timeout,
                    password,
                    batch_start,
                    batch_end,
                )
                if text:
                    results[result_start] = text
                completed_pages = result_end
                if progress_callback:
                    progress_callback(
                        {
                            "stage": "deepseek_ocr",
                            "event": "batch_done",
                            "current": completed_pages,
                            "total": pages_total,
                            "detail": f"pages={completed_pages}/{pages_total}",
                        }
                    )
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [
                    executor.submit(
                        _post_batch,
                        pdf_bytes,
                        endpoint_url,
                        prompt_text,
                        dpi,
                        timeout,
                        password,
                        batch_start,
                        batch_end,
                    )
                    for batch_start, batch_end in batches
                ]
                for future in as_completed(futures):
                    batch_start, batch_end, text = future.result()
                    if text:
                        results[batch_start] = text
                    completed_pages += batch_end - batch_start
                    if progress_callback:
                        progress_callback(
                            {
                                "stage": "deepseek_ocr",
                                "event": "batch_done",
                                "current": completed_pages,
                                "total": pages_total,
                                "detail": f"pages={completed_pages}/{pages_total}",
                            }
                        )

        return "\n\n".join(results[key] for key in sorted(results))
    finally:
        doc.close()
