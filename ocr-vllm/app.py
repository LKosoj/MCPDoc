from __future__ import annotations

import asyncio
import base64
import os
import re
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile


VLLM_BASE_URL = os.getenv("VLLM_BASE_URL", "http://127.0.0.1:8001/v1").rstrip("/")
OCR_MODEL = os.getenv("OCR_MODEL", "deepseek-ai/DeepSeek-OCR-2")
OCR_API_KEY = os.getenv("OCR_API_KEY", "EMPTY")
OCR_PROMPT = os.getenv(
    "OCR_PROMPT",
    "\n<|grounding|>Convert the document to markdown.",
)
OCR_TIMEOUT_SECONDS = float(os.getenv("OCR_TIMEOUT_SECONDS", "300"))
OCR_MAX_TOKENS = int(os.getenv("OCR_MAX_TOKENS", "8192"))
OCR_MAX_CONCURRENCY = int(os.getenv("OCR_MAX_CONCURRENCY", "1"))

LAYOUT_REF_RE = re.compile(
    r"<\|ref\|>(.*?)<\|/ref\|><\|det\|>.*?<\|/det\|>",
    re.DOTALL,
)

app = FastAPI(title="DeepSeek-OCR-2 vLLM adapter")


def _media_type(upload: UploadFile) -> str:
    if upload.content_type and upload.content_type.startswith("image/"):
        return upload.content_type
    name = (upload.filename or "").lower()
    if name.endswith(".jpg") or name.endswith(".jpeg"):
        return "image/jpeg"
    if name.endswith(".webp"):
        return "image/webp"
    return "image/png"


def _cleanup_markdown(text: str) -> str:
    return (
        LAYOUT_REF_RE.sub("", text)
        .replace("\\coloneqq", ":=")
        .replace("\\eqqcolon", "=:")
        .strip()
    )


def _chat_prompt(prompt: str) -> str:
    text = prompt.replace("\\n", "\n").strip()
    if text.startswith("<image>"):
        text = text[len("<image>"):].lstrip()
    return text


async def _wait_for_vllm() -> None:
    deadline = asyncio.get_running_loop().time() + OCR_TIMEOUT_SECONDS
    async with httpx.AsyncClient(timeout=5.0) as client:
        while True:
            try:
                response = await client.get(f"{VLLM_BASE_URL.removesuffix('/v1')}/health")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            if asyncio.get_running_loop().time() >= deadline:
                raise HTTPException(status_code=503, detail="vLLM server is not ready")
            await asyncio.sleep(2)


async def _ocr_image(
    client: httpx.AsyncClient,
    image_bytes: bytes,
    media_type: str,
    prompt: str,
) -> str:
    image_b64 = base64.b64encode(image_bytes).decode("ascii")
    payload: dict[str, Any] = {
        "model": OCR_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{media_type};base64,{image_b64}"},
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "temperature": 0,
        "max_tokens": OCR_MAX_TOKENS,
        "skip_special_tokens": False,
        "vllm_xargs": {
            "ngram_size": 30,
            "window_size": 90,
            "whitelist_token_ids": [128821, 128822],
        },
    }
    response = await client.post(
        f"{VLLM_BASE_URL}/chat/completions",
        json=payload,
        headers={"Authorization": f"Bearer {OCR_API_KEY}"},
    )
    response.raise_for_status()
    data = response.json()
    return str(data["choices"][0]["message"].get("content") or "")


@app.get("/health")
async def health() -> dict[str, str]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(f"{VLLM_BASE_URL.removesuffix('/v1')}/health")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"vLLM server is not ready: {exc}",
            ) from exc
    return {"status": "ok", "vllm": "ok"}


@app.post("/ocr")
async def ocr(
    files: list[UploadFile] = File(...),
    prompt: str | None = Form(default=None),
) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="At least one image is required")

    await _wait_for_vllm()
    effective_prompt = _chat_prompt(prompt or OCR_PROMPT)
    semaphore = asyncio.Semaphore(max(1, OCR_MAX_CONCURRENCY))

    async def process(upload: UploadFile) -> str:
        image_bytes = await upload.read()
        if not image_bytes:
            raise HTTPException(status_code=400, detail=f"{upload.filename} is empty")
        async with semaphore:
            try:
                async with httpx.AsyncClient(timeout=OCR_TIMEOUT_SECONDS) as client:
                    return await _ocr_image(
                        client,
                        image_bytes,
                        _media_type(upload),
                        effective_prompt,
                    )
            except httpx.HTTPStatusError as exc:
                detail = exc.response.text[:1000]
                raise HTTPException(status_code=502, detail=detail) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

    results = await asyncio.gather(*(process(upload) for upload in files))
    cleaned = [_cleanup_markdown(text) for text in results]
    if len(cleaned) == 1:
        markdown = cleaned[0]
    else:
        markdown = "\n\n".join(
            f"### Page {index}\n\n{text}" for index, text in enumerate(cleaned, start=1)
        )
    return {"markdown": markdown, "text": markdown, "raw_pages": results}
