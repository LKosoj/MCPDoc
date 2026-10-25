from __future__ import annotations

import re
import time
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable, Optional

import requests

from pdf_docx_mcp.markdown_select import (
    TABLE_SEPARATOR_RE,
    collapse_unconfirmed_repetitions,
)


ProgressCallback = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class TranslationConfig:
    base_url: str
    api_key: Optional[str]
    model: str
    timeout_ms: int = 200_000
    chunk_chars: int = 8_000
    concurrency: int = 4
    max_tokens: Optional[int] = None


@dataclass(frozen=True)
class TextBlockForTranslation:
    block_id: str
    text: str


IMAGE_DATA_URL_RE = re.compile(r"!\[[^\]]*\]\((data:image/[^;]+;base64,[^)]+)\)")
PROTECTED_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(pdfdocx-image-\d+\)")


@dataclass(frozen=True)
class _ProtectedImage:
    marker_path: str
    placeholder: str
    original: str


def _protect_embedded_images(markdown: str) -> tuple[str, list[_ProtectedImage]]:
    images: list[_ProtectedImage] = []

    def replace(match: re.Match[str]) -> str:
        index = len(images)
        marker_path = f"pdfdocx-image-{index:04d}"
        placeholder = f"![PDFDOCX_IMAGE_{index:04d}]({marker_path})"
        images.append(
            _ProtectedImage(
                marker_path=marker_path,
                placeholder=placeholder,
                original=match.group(0),
            )
        )
        return placeholder

    return IMAGE_DATA_URL_RE.sub(replace, markdown), images


def _restore_embedded_images(markdown: str, images: list[_ProtectedImage]) -> str:
    restored = markdown
    for image in images:
        pattern = r"!\[[^\]]*\]\(" + re.escape(image.marker_path) + r"\)"
        if len(re.findall(pattern, restored)) != 1:
            raise RuntimeError("translation lost or duplicated an image reference")
        restored = re.sub(pattern, lambda _: image.original, restored)
    return restored


def _split_long_block(block: str, max_chars: int) -> list[str]:
    if len(block) <= max_chars:
        return [block]

    parts = re.split(r"(?<=[.!?。！？…])\s+", block)
    result: list[str] = []
    current = ""
    for part in parts:
        if not part:
            continue
        if current and len(current) + 1 + len(part) > max_chars:
            result.append(current)
            current = part
        else:
            current = f"{current} {part}".strip() if current else part
    if current:
        result.append(current)
    return result or [block]


def split_markdown_for_translation(markdown: str, chunk_chars: int) -> list[str]:
    text = markdown.strip()
    if not text:
        return []

    max_chars = max(1_000, chunk_chars)
    blocks = [block.strip() for block in re.split(r"\n{2,}", text) if block.strip()]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for block in blocks:
        if PROTECTED_IMAGE_RE.fullmatch(block):
            if current:
                chunks.append("\n\n".join(current))
                current = []
                current_len = 0
            chunks.append(block)
            continue
        is_table = any(TABLE_SEPARATOR_RE.match(line) for line in block.splitlines())
        block_parts = [block] if is_table else _split_long_block(block, max_chars)
        for part in block_parts:
            extra = len(part) + (2 if current else 0)
            if current and current_len + extra > max_chars:
                chunks.append("\n\n".join(current))
                current = [part]
                current_len = len(part)
            else:
                current.append(part)
                current_len += extra

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _last_context_paragraph(markdown_chunk: str, max_chars: int = 1_200) -> str:
    blocks = [block.strip() for block in re.split(r"\n{2,}", markdown_chunk) if block.strip()]
    for block in reversed(blocks):
        if not re.fullmatch(r"#{1,6}\s+.*", block):
            return block[-max_chars:]
    return blocks[-1][-max_chars:] if blocks else ""


def _translation_prompt(fragment: str, target_language: str, previous_context: str) -> str:
    has_overlap = bool(previous_context.strip())
    context_note = (
        "Previous paragraph context is provided only to keep terminology and "
        "sentence continuity. Do not translate, copy, summarize, or include this "
        "context in the output.\n"
        f"<previous_context>\n{previous_context.strip()}\n</previous_context>\n\n"
        if has_overlap
        else ""
    )
    return (
        f"Target language: {target_language}\n\n"
        f"{context_note}"
        "Translate only the Markdown fragment below. Return only the translated fragment. "
        "Preserve Markdown structure, tables, links, code blocks, image references, "
        "page headings, paragraph boundaries, and LaTeX/math notation. "
        "Do not add explanations.\n"
        f"<fragment>\n{fragment}\n</fragment>"
    )


def _post_translation(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    config: TranslationConfig,
) -> requests.Response:
    for attempt in range(3):
        try:
            return requests.post(
                url, json=payload, headers=headers, timeout=config.timeout_ms / 1000.0
            )
        except requests.exceptions.Timeout:
            if attempt == 2:
                raise
            logging.getLogger(__name__).warning(
                "Translation request timed out; retrying (attempt %s/3)", attempt + 2
            )


def _call_openai_chat(
    fragment: str,
    target_language: str,
    previous_context: str,
    config: TranslationConfig,
) -> str:
    url = f"{config.base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"

    payload = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a professional document translator. Preserve the source "
                    "document structure and translate only human-readable prose."
                ),
            },
            {
                "role": "user",
                "content": _translation_prompt(
                    fragment, target_language, previous_context
                ),
            },
        ],
        "temperature": 0,
    }
    if config.max_tokens:
        payload["max_tokens"] = config.max_tokens
    for attempt in range(3):
        response = _post_translation(url, payload, headers, config)
        response.raise_for_status()
        data = response.json()
        try:
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("translation response has no message content") from exc
        if choice.get("finish_reason") == "length":
            if attempt == 2:
                raise RuntimeError("translation response was truncated")
            logging.getLogger(__name__).warning("Translation response was truncated; retrying (attempt %s/3)", attempt + 2)
            continue
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("translation response has empty message content")
        return content.strip()


def _translation_blocks_prompt(
    blocks: list[TextBlockForTranslation],
    target_language: str,
    previous_context: str,
) -> str:
    context_note = (
        "Previous block context is provided only to keep terminology and sentence "
        "continuity. Do not translate, copy, summarize, or include this context "
        "unless it is present in an item below.\n"
        f"<previous_context>\n{previous_context.strip()}\n</previous_context>\n\n"
        if previous_context.strip()
        else ""
    )
    payload = [
        {"id": block.block_id, "text": block.text}
        for block in blocks
        if block.text.strip()
    ]
    return (
        f"Target language: {target_language}\n\n"
        f"{context_note}"
        "Translate the JSON array below block-by-block. Return ONLY a JSON array. "
        "Each output item must have the same id and one translated text field. "
        "Do not merge, split, reorder, omit, or add blocks. Preserve math notation, "
        "URLs, emails, names, and document symbols when they should not be translated.\n"
        "Translate only each item's text. Do not move meaning between items or "
        "expand a short label into an explanation.\n"
        "Keep every sentence, including intentional repetitions. Do not summarize.\n"
        f"<blocks_json>\n{json.dumps(payload, ensure_ascii=False)}\n</blocks_json>"
    )


def _parse_blocks_response(content: str) -> list[dict[str, Any]]:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("[")
        end = text.rfind("]")
        if start < 0 or end <= start:
            raise
        parsed = json.loads(text[start:end + 1])
    if not isinstance(parsed, list):
        raise RuntimeError("translation block response is not a JSON array")
    return [item for item in parsed if isinstance(item, dict)]


def _call_openai_chat_blocks(
    blocks: list[TextBlockForTranslation],
    target_language: str,
    previous_context: str,
    config: TranslationConfig,
) -> dict[str, str]:
    url = f"{config.base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"

    payload = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a professional document translator. Preserve block "
                    "identity, geometry, ordering, and math notation."
                ),
            },
            {
                "role": "user",
                "content": _translation_blocks_prompt(
                    blocks,
                    target_language,
                    previous_context,
                ),
            },
        ],
        "temperature": 0,
    }
    if config.max_tokens:
        payload["max_tokens"] = config.max_tokens

    response = _post_translation(url, payload, headers, config)
    response.raise_for_status()
    data = response.json()
    try:
        choice = data["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("translation response has no message content") from exc

    parsed = None
    if choice.get("finish_reason") == "length":
        logging.getLogger(__name__).warning("Translation response was truncated; retranslating %s blocks separately", len(blocks))
    else:
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("translation response has empty message content")
        try:
            parsed = _parse_blocks_response(content)
        except json.JSONDecodeError:
            pass
    if parsed is None:
        if len(blocks) == 1:
            return {blocks[0].block_id: _call_openai_chat(blocks[0].text, target_language, previous_context, config)}
        middle = len(blocks) // 2
        return {
            **_call_openai_chat_blocks(blocks[:middle], target_language, previous_context, config),
            **_call_openai_chat_blocks(blocks[middle:], target_language, _last_block_context(blocks[:middle]), config),
        }
    expected_ids = [block.block_id for block in blocks if block.text.strip()]
    translations: dict[str, str] = {}
    for item in parsed:
        block_id = str(item.get("id") or "")
        if block_id not in expected_ids:
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            logging.getLogger(__name__).warning(
                "Translation block %s has empty or invalid text (%s); retranslating separately",
                block_id, type(text).__name__,
            )
            continue
        translations[block_id] = text.strip()

    for block in blocks:
        if block.text.strip() and block.block_id not in translations:
            translations[block.block_id] = _call_openai_chat(
                block.text, target_language, previous_context, config
            )
    return translations


def _normalize_context_echo(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip()).lower()


def _drop_source_context_echo(markdown: str, previous_context: str) -> str:
    text = markdown.strip()
    context = previous_context.strip()
    if not context:
        return text
    parts = re.split(r"\n{2,}", text, maxsplit=1)
    if parts and _normalize_context_echo(parts[0]) == _normalize_context_echo(context):
        if len(parts) == 2:
            return parts[1].strip()
        return ""
    if text.startswith(context):
        remainder = text[len(context):].strip()
        return remainder
    return text


def _split_blocks_for_translation(
    blocks: list[TextBlockForTranslation],
    chunk_chars: int,
) -> list[list[TextBlockForTranslation]]:
    max_chars = max(1_000, chunk_chars)
    chunks: list[list[TextBlockForTranslation]] = []
    current: list[TextBlockForTranslation] = []
    current_len = 0
    for block in blocks:
        block_len = len(block.text)
        extra = block_len + (2 if current else 0)
        if current and current_len + extra > max_chars:
            chunks.append(current)
            current = [block]
            current_len = block_len
        else:
            current.append(block)
            current_len += extra
    if current:
        chunks.append(current)
    return chunks


def _last_block_context(blocks: list[TextBlockForTranslation], max_chars: int = 1_200) -> str:
    for block in reversed(blocks):
        text = block.text.strip()
        if text:
            return text[-max_chars:]
    return ""


def translate_text_blocks(
    blocks: list[TextBlockForTranslation],
    target_language: str,
    config: TranslationConfig,
    progress_callback: Optional[ProgressCallback] = None,
) -> dict[str, str]:
    source_blocks = [block for block in blocks if block.text.strip()]
    if not source_blocks:
        return {}

    chunks = _split_blocks_for_translation(source_blocks, config.chunk_chars)
    total = len(chunks)
    max_workers = max(1, min(total, config.concurrency))
    previous_contexts = [
        "" if index == 0 else _last_block_context(chunks[index - 1])
        for index in range(total)
    ]
    translated: list[dict[str, str]] = [{} for _ in range(total)]

    if progress_callback:
        progress_callback(
            {
                "stage": "translate",
                "event": "blocks_start",
                "current": 0,
                "total": total,
                "detail": (
                    f"blocks=0/{total} concurrency={max_workers} "
                    f"chunk_chars={config.chunk_chars} "
                    f"source_blocks={len(source_blocks)}"
                ),
            }
        )

    def translate_chunk(index: int, chunk: list[TextBlockForTranslation]) -> tuple[int, dict[str, str], float, int]:
        started_at = time.monotonic()
        result = _call_openai_chat_blocks(
            chunk,
            target_language,
            previous_contexts[index],
            config,
        )
        return index, result, time.monotonic() - started_at, len(chunk)

    executor = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futures = {
            executor.submit(translate_chunk, index, chunk): index
            for index, chunk in enumerate(chunks)
        }
        completed = 0
        for future in as_completed(futures):
            index, chunk_result, duration_seconds, block_count = future.result()
            translated[index] = chunk_result
            completed += 1
            if progress_callback:
                progress_callback(
                    {
                        "stage": "translate",
                        "event": "block_chunk_done",
                        "current": completed,
                        "total": total,
                        "detail": (
                            f"blocks={completed}/{total} "
                            f"index={index + 1} count={block_count} "
                            f"duration={duration_seconds:.1f}s"
                        ),
                    }
                )

    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    merged: dict[str, str] = {}
    for chunk_result in translated:
        merged.update(chunk_result)
    return merged


def translate_markdown(
    markdown: str,
    target_language: str,
    config: TranslationConfig,
    progress_callback: Optional[ProgressCallback] = None,
) -> str:
    protected_markdown, protected_images = _protect_embedded_images(markdown)
    chunks = split_markdown_for_translation(protected_markdown, config.chunk_chars)
    if not chunks:
        return markdown

    total = len(chunks)
    max_workers = max(1, min(total, config.concurrency))
    previous_contexts = [
        "" if index == 0 else _last_context_paragraph(chunks[index - 1])
        for index in range(total)
    ]
    translated: list[str] = [""] * total

    if progress_callback:
        progress_callback(
            {
                "stage": "translate",
                "event": "chunks_start",
                "current": 0,
                "total": total,
                "detail": (
                    f"chunks=0/{total} concurrency={max_workers} "
                    f"chunk_chars={config.chunk_chars} "
                    f"source_chars={len(markdown)} "
                    f"translated_chars={len(protected_markdown)} "
                    f"protected_images={len(protected_images)}"
                ),
            }
        )

    def translate_chunk(index: int, chunk: str) -> tuple[int, str, float, int]:
        if PROTECTED_IMAGE_RE.fullmatch(chunk):
            return index, chunk, 0.0, len(chunk)
        started_at = time.monotonic()
        previous_context = previous_contexts[index]
        result = _call_openai_chat(
            chunk,
            target_language,
            previous_context,
            config,
        )
        result = _drop_source_context_echo(result, previous_context)
        return index, result, time.monotonic() - started_at, len(chunk)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(translate_chunk, index, chunk): index
            for index, chunk in enumerate(chunks)
        }
        completed = 0
        for future in as_completed(futures):
            index, chunk_result, duration_seconds, chunk_chars = future.result()
            translated[index] = chunk_result
            completed += 1
            if progress_callback:
                progress_callback(
                    {
                        "stage": "translate",
                        "event": "chunk_done",
                        "current": completed,
                        "total": total,
                        "detail": (
                            f"chunks={completed}/{total} "
                            f"index={index + 1} chars={chunk_chars} "
                            f"duration={duration_seconds:.1f}s"
                        ),
                    }
                )

    translated_markdown = "\n\n".join(part for part in translated if part)
    blocks = re.split(r"(\n{2,})", translated_markdown)
    translated_markdown = "".join(
        block
        if not block.strip()
        or any(TABLE_SEPARATOR_RE.match(line) for line in block.splitlines())
        else collapse_unconfirmed_repetitions(block) or block
        for block in blocks
    )
    return _restore_embedded_images(translated_markdown, protected_images)
