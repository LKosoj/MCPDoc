from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, Response

from pdf_docx_mcp.config import settings
from pdf_docx_mcp.server import convert_pdf_to_docx, health


app = FastAPI(title="PDF Converter", version="0.2.0")
LOGGER = logging.getLogger(__name__)
JOB_TTL_SECONDS = settings.job_ttl_seconds
JOB_STORE_DIR = Path(settings.tmp_dir) / "jobs"
JOB_CLEANUP_INTERVAL_SECONDS = 60
MIN_OCR_SECONDS_PER_PAGE = 2.0
MIN_PREPROCESS_SECONDS_PER_PAGE = 2.0
MIN_DOCLING_SECONDS_PER_PAGE = 2.0
MIN_TRANSLATION_SECONDS_PER_PAGE = 5.0
PAGE_COUNT_RE = re.compile(r"(\d+)\s*стр")
PAGES_DETAIL_RE = re.compile(r"pages=(\d+)(?:/(\d+))?")


@dataclass
class ConvertRequest:
    filename: str
    source: str
    wants_docx: bool
    wants_markdown: bool
    options: dict[str, Any]


def _event_text(event: dict[str, Any]) -> str:
    return " ".join(
        str(event.get(key) or "")
        for key in ("stage", "message", "detail")
    )


def _estimate_page_count(progress: list[dict[str, Any]]) -> int | None:
    page_count = None
    for event in progress:
        stage = str(event.get("stage") or "")
        total = event.get("total")
        if (
            stage in {"preprocess", "deepseek_ocr", "docling"}
            and isinstance(total, int)
            and total > 0
        ):
            page_count = total
        text = _event_text(event)
        detail_match = PAGES_DETAIL_RE.search(text)
        if detail_match:
            page_count = int(detail_match.group(2) or detail_match.group(1))
        message_match = PAGE_COUNT_RE.search(text)
        if message_match:
            page_count = int(message_match.group(1))
    return page_count


def _stage_started_at(progress: list[dict[str, Any]], stage: str) -> float | None:
    for event in progress:
        if event.get("stage") == stage:
            return float(event.get("ts") or 0.0)
    return None


def _stage_detail_contains(
    progress: list[dict[str, Any]], stage: str, *needles: str
) -> bool:
    for event in progress:
        if event.get("stage") != stage:
            continue
        text = _event_text(event).lower()
        if any(needle in text for needle in needles):
            return True
    return False


def _stage_done(progress: list[dict[str, Any]], stage: str) -> bool:
    return _stage_detail_contains(progress, stage, "done", "skipped", "failed", "empty")


def _latest_stage_progress(
    progress: list[dict[str, Any]], stage: str
) -> tuple[int, int] | None:
    result = None
    for event in progress:
        if event.get("stage") != stage:
            continue
        current = event.get("current")
        total = event.get("total")
        if isinstance(current, int) and isinstance(total, int) and total > 0:
            result = (current, total)
    return result


def _stage_min_remaining(
    progress: list[dict[str, Any]],
    stage: str,
    page_count: int,
    seconds_per_page: float,
    now: float,
    *,
    use_progress_units: bool = True,
) -> float:
    if _stage_done(progress, stage):
        return 0.0

    stage_progress = (
        _latest_stage_progress(progress, stage) if use_progress_units else None
    )
    if stage_progress:
        current, total = stage_progress
        return max(0, total - current) * seconds_per_page

    started_at = _stage_started_at(progress, stage)
    if started_at is not None:
        elapsed = max(0.0, now - started_at)
        return max(0.0, page_count * seconds_per_page - elapsed)

    return page_count * seconds_per_page


def _minimum_remaining_seconds(
    request: ConvertRequest,
    progress: list[dict[str, Any]],
    now: float,
) -> float | None:
    page_count = _estimate_page_count(progress)
    if not page_count:
        return None

    target_language = str(request.options.get("target_language") or "").strip()
    needs_ocr = _stage_detail_contains(progress, "detect_ocr", "needs_ocr=true")
    needs_preprocess = _stage_detail_contains(
        progress,
        "detect_preprocess",
        "needs_preprocess=true",
    )
    ocr_done = _stage_done(progress, "deepseek_ocr") or _stage_done(progress, "ocr")
    docling_needed = bool(
        request.options.get("return_docling_md")
        or target_language
        or request.options.get("return_docx")
    )

    remaining = 0.0
    if (
        (needs_preprocess or _stage_started_at(progress, "preprocess") is not None)
        and not _stage_done(progress, "preprocess")
    ):
        remaining += _stage_min_remaining(
            progress,
            "preprocess",
            page_count,
            MIN_PREPROCESS_SECONDS_PER_PAGE,
            now,
        )

    if needs_ocr and not ocr_done:
        if _stage_started_at(progress, "deepseek_ocr") is not None:
            remaining += _stage_min_remaining(
                progress,
                "deepseek_ocr",
                page_count,
                MIN_OCR_SECONDS_PER_PAGE,
                now,
            )
        elif _stage_started_at(progress, "ocr") is not None:
            remaining += _stage_min_remaining(
                progress,
                "ocr",
                page_count,
                MIN_OCR_SECONDS_PER_PAGE,
                now,
            )
        else:
            remaining += page_count * MIN_OCR_SECONDS_PER_PAGE

    if docling_needed and not _stage_done(progress, "docling"):
        remaining += _stage_min_remaining(
            progress,
            "docling",
            page_count,
            MIN_DOCLING_SECONDS_PER_PAGE,
            now,
        )

    if target_language and not _stage_done(progress, "translate"):
        remaining += _stage_min_remaining(
            progress,
            "translate",
            page_count,
            MIN_TRANSLATION_SECONDS_PER_PAGE,
            now,
            use_progress_units=False,
        )

    return remaining


@dataclass
class ConversionJob:
    id: str
    request: ConvertRequest
    status: Literal["queued", "running", "succeeded", "failed"] = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    updated_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    percent: float = 0.0
    stage: str = "queued"
    message: str = "Queued"
    detail: str | None = None
    current: int | None = None
    total: int | None = None
    progress: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: Any = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_persisted_at: float = field(default=0.0, repr=False)

    def docx_filename(self) -> str:
        return f"{PurePath(self.request.filename).stem or 'document'}.docx"

    def md_filename(self) -> str:
        return f"{PurePath(self.request.filename).stem or 'document'}.md"

    def available_downloads(self) -> list[dict[str, str]]:
        result = self.result or {}
        downloads: list[dict[str, str]] = []
        base_url = f"api/jobs/{self.id}/download"
        if result.get("docx_base64") or _job_artifact_exists(self, "docx"):
            downloads.append(
                {
                    "artifact": "docx",
                    "label": "DOCX",
                    "filename": self.docx_filename(),
                    "url": f"{base_url}/docx",
                }
            )
        if result.get("markdown") or _job_artifact_exists(self, "md"):
            downloads.append(
                {
                    "artifact": "md",
                    "label": "Markdown",
                    "filename": self.md_filename(),
                    "url": f"{base_url}/md",
                }
            )
        if result.get("preprocessed_pdf_base64") or _job_artifact_exists(
            self, "preprocessed-pdf"
        ):
            downloads.append(
                {
                    "artifact": "preprocessed-pdf",
                    "label": "Preprocessed PDF",
                    "filename": "preprocessed.pdf",
                    "url": f"{base_url}/preprocessed-pdf",
                }
            )
        return downloads

    def start(self) -> None:
        now = time.time()
        with self.lock:
            self.status = "running"
            self.started_at = now
            self.updated_at = now
            self.stage = "start"
            self.message = "Starting conversion"
        _persist_job(self, force=True)

    def update(self, event: dict[str, Any]) -> None:
        item = dict(event)
        item.setdefault("ts", time.time())
        with self.lock:
            if self.status in ("succeeded", "failed"):
                return
            self.progress.append(item)
            self.updated_at = item["ts"]
            self.stage = str(item.get("stage") or self.stage)
            if "percent" in item:
                self.percent = max(0.0, min(100.0, float(item["percent"])))
            if "message" in item:
                self.message = str(item["message"])
            if "detail" in item:
                self.detail = str(item["detail"])
            if isinstance(item.get("current"), int):
                self.current = item["current"]
            if isinstance(item.get("total"), int):
                self.total = item["total"]
        _persist_job(self)

    def succeed(self, result: dict[str, Any]) -> None:
        now = time.time()
        with self.lock:
            self.status = "succeeded"
            self.percent = 100.0
            self.stage = "done"
            self.message = "Conversion finished"
            self.result = result
            self.request.source = ""
            self.updated_at = now
            self.finished_at = now
        _persist_job(self, force=True)

    def fail(self, error: Any) -> None:
        now = time.time()
        with self.lock:
            self.status = "failed"
            self.stage = "failed"
            self.message = "Conversion failed"
            self.error = error
            self.request.source = ""
            self.updated_at = now
            self.finished_at = now
        _persist_job(self, force=True)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            started_at = self.started_at
            finished_at = self.finished_at
            now = finished_at or time.time()
            elapsed = None if started_at is None else max(0.0, now - started_at)
            eta = None
            if (
                self.status == "running"
                and elapsed is not None
                and 0.0 < self.percent < 100.0
            ):
                eta = elapsed * (100.0 - self.percent) / self.percent
                min_remaining = _minimum_remaining_seconds(
                    self.request,
                    self.progress,
                    now,
                )
                if min_remaining is not None:
                    eta = max(eta, min_remaining)
            return {
                "id": self.id,
                "filename": self.request.filename,
                "status": self.status,
                "stage": self.stage,
                "message": self.message,
                "detail": self.detail,
                "percent": round(self.percent, 2),
                "current": self.current,
                "total": self.total,
                "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
                "eta_seconds": round(eta, 1) if eta is not None else None,
                "created_at": self.created_at,
                "started_at": started_at,
                "updated_at": self.updated_at,
                "finished_at": finished_at,
                "result_available": self.result is not None or _job_has_artifacts(self),
                "downloads": self.available_downloads(),
                "error": self.error,
                "progress": list(self.progress),
            }


ARTIFACT_FILENAMES = {
    "docx": "result.docx",
    "md": "result.md",
    "preprocessed-pdf": "preprocessed.pdf",
}
SOURCE_FILENAME = "source.pdf"
PERSIST_LOCK = threading.Lock()


def _ensure_job_store() -> None:
    JOB_STORE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(JOB_STORE_DIR, 0o700)


def _job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
        raise ValueError("invalid job id")
    return JOB_STORE_DIR / job_id


def _job_artifact_path(job: ConversionJob, artifact: str) -> Path:
    return _job_dir(job.id) / ARTIFACT_FILENAMES[artifact]


def _job_source_path(job: ConversionJob) -> Path:
    return _job_dir(job.id) / SOURCE_FILENAME


def _job_artifact_exists(job: ConversionJob, artifact: str) -> bool:
    return _job_artifact_path(job, artifact).is_file()


def _job_has_artifacts(job: ConversionJob) -> bool:
    return any(_job_artifact_exists(job, artifact) for artifact in ARTIFACT_FILENAMES)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_bytes(data)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _store_job_source(job: ConversionJob) -> None:
    _atomic_write(_job_source_path(job), base64.b64decode(job.request.source))
    job.request.source = ""


def _job_conversion_source(job: ConversionJob) -> str:
    if job.request.source:
        return job.request.source
    path = _job_source_path(job)
    if not path.is_file():
        raise RuntimeError("queued PDF source is unavailable")
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _remove_job_source(job: ConversionJob) -> None:
    _job_source_path(job).unlink(missing_ok=True)


def _job_state_payload(job: ConversionJob) -> dict[str, Any]:
    with job.lock:
        return {
            "id": job.id,
            "request": {
                "filename": job.request.filename,
                "wants_docx": job.request.wants_docx,
                "wants_markdown": job.request.wants_markdown,
                "options": job.request.options,
            },
            "status": job.status,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "updated_at": job.updated_at,
            "finished_at": job.finished_at,
            "percent": job.percent,
            "stage": job.stage,
            "message": job.message,
            "detail": job.detail,
            "current": job.current,
            "total": job.total,
            "progress": list(job.progress),
            "result": job.result,
            "error": job.error,
        }


def _persist_job(job: ConversionJob, *, force: bool = False) -> None:
    now = time.monotonic()
    with PERSIST_LOCK:
        if not force and now - job.last_persisted_at < 1.0:
            return
        _ensure_job_store()
        payload = json.dumps(
            _job_state_payload(job),
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        _atomic_write(_job_dir(job.id) / "state.json", payload)
        job.last_persisted_at = now


def _store_job_result(job: ConversionJob, result: dict[str, Any]) -> dict[str, Any]:
    stored = dict(result)
    docx_base64 = stored.pop("docx_base64", None)
    markdown = stored.pop("markdown", None)
    preprocessed_base64 = stored.pop("preprocessed_pdf_base64", None)

    if docx_base64:
        _atomic_write(
            _job_artifact_path(job, "docx"),
            base64.b64decode(docx_base64),
        )
    if markdown:
        _atomic_write(
            _job_artifact_path(job, "md"),
            str(markdown).encode("utf-8"),
        )
    if preprocessed_base64:
        _atomic_write(
            _job_artifact_path(job, "preprocessed-pdf"),
            base64.b64decode(preprocessed_base64),
        )
    return stored


def _materialize_job_result(job: ConversionJob) -> dict[str, Any]:
    result = dict(job.result or {})
    docx_path = _job_artifact_path(job, "docx")
    markdown_path = _job_artifact_path(job, "md")
    preprocessed_path = _job_artifact_path(job, "preprocessed-pdf")
    result["docx_base64"] = (
        base64.b64encode(docx_path.read_bytes()).decode("ascii")
        if docx_path.is_file()
        else result.get("docx_base64")
    )
    result["markdown"] = (
        markdown_path.read_text(encoding="utf-8")
        if markdown_path.is_file()
        else result.get("markdown")
    )
    result["preprocessed_pdf_base64"] = (
        base64.b64encode(preprocessed_path.read_bytes()).decode("ascii")
        if preprocessed_path.is_file()
        else result.get("preprocessed_pdf_base64")
    )
    return result


def _load_persisted_job(state_path: Path) -> ConversionJob:
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    request_data = payload["request"]
    job = ConversionJob(
        id=str(payload["id"]),
        request=ConvertRequest(
            filename=str(request_data["filename"]),
            source="",
            wants_docx=bool(request_data["wants_docx"]),
            wants_markdown=bool(request_data["wants_markdown"]),
            options=dict(request_data.get("options") or {}),
        ),
        status=payload.get("status", "failed"),
        created_at=float(payload.get("created_at") or time.time()),
        started_at=payload.get("started_at"),
        updated_at=float(payload.get("updated_at") or time.time()),
        finished_at=payload.get("finished_at"),
        percent=float(payload.get("percent") or 0.0),
        stage=str(payload.get("stage") or "failed"),
        message=str(payload.get("message") or "Conversion failed"),
        detail=payload.get("detail"),
        current=payload.get("current"),
        total=payload.get("total"),
        progress=list(payload.get("progress") or []),
        result=payload.get("result"),
        error=payload.get("error"),
    )
    if job.status in ("queued", "running"):
        job.status = "failed"
        job.stage = "failed"
        job.message = "Conversion interrupted by service restart"
        job.error = {
            "error": "SERVICE_RESTART",
            "details": "Conversion was interrupted by a service restart",
        }
        job.finished_at = time.time()
        job.updated_at = job.finished_at
    return job


JOBS: dict[str, ConversionJob] = {}
JOBS_LOCK = threading.Lock()


def _cleanup_jobs() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    with JOBS_LOCK:
        stale_ids = [
            job_id
            for job_id, job in JOBS.items()
            if job.status in ("succeeded", "failed") and job.updated_at < cutoff
        ]
        for job_id in stale_ids:
            del JOBS[job_id]
    for job_id in stale_ids:
        shutil.rmtree(_job_dir(job_id), ignore_errors=True)


def _load_persisted_jobs() -> None:
    _ensure_job_store()
    for state_path in JOB_STORE_DIR.glob("*/state.json"):
        try:
            job = _load_persisted_job(state_path)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to load PDF conversion job state path=%s", state_path)
            continue
        with JOBS_LOCK:
            JOBS[job.id] = job
        _remove_job_source(job)
        if isinstance(job.error, dict) and job.error.get("error") == "SERVICE_RESTART":
            _persist_job(job, force=True)
    _cleanup_jobs()


def _cleanup_loop() -> None:
    while True:
        time.sleep(JOB_CLEANUP_INTERVAL_SECONDS)
        try:
            _cleanup_jobs()
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to clean expired PDF conversion jobs")


def _get_job(job_id: str) -> ConversionJob:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


_load_persisted_jobs()
JOB_EXECUTOR = ThreadPoolExecutor(
    max_workers=settings.job_workers,
    thread_name_prefix="pdf-conversion",
)
JOB_SLOTS = threading.BoundedSemaphore(
    settings.job_workers + settings.job_queue_size
)
CLEANUP_THREAD = threading.Thread(
    target=_cleanup_loop,
    name="pdf-job-cleanup",
    daemon=True,
)
CLEANUP_THREAD.start()


@app.get("/health")
async def healthcheck() -> dict:
    return await health()


async def _read_convert_request(
    file: UploadFile = File(...),
    output: Literal["both", "docx", "md"] = Form("both"),
    language: str = Form("rus+eng"),
    target_language: str = Form(""),
    md_images: bool = Form(True),
    math_ocr_provider: Literal["auto", "mathpix", "off", "local_im2latex"] = Form("off"),
    formulas_max_pages: int | None = Form(None),
    max_pages: int | None = Form(None),
    ocr_preprocess_save: bool = Form(False),
    password: str | None = Form(None),
) -> ConvertRequest:
    filename = PurePath(file.filename or "document.pdf").name
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="empty PDF upload")

    source = base64.b64encode(data).decode("ascii")
    wants_docx = output in ("both", "docx")
    wants_markdown = output in ("both", "md")
    options = {
        "language": language,
        "md_images": md_images,
        "target_language": target_language.strip() or None,
        "math_ocr_provider": math_ocr_provider,
        "formulas_max_pages": formulas_max_pages,
        "max_pages": max_pages,
        "ocr_preprocess_save": ocr_preprocess_save,
        "password": password or None,
        "return_docx": wants_docx,
        "return_docling_md": wants_markdown,
    }
    options = {key: value for key, value in options.items() if value is not None}
    return ConvertRequest(
        filename=filename,
        source=source,
        wants_docx=wants_docx,
        wants_markdown=wants_markdown,
        options=options,
    )


def _format_convert_response(
    request: ConvertRequest,
    result: dict[str, Any],
) -> dict[str, Any]:
    return {
        "filename": request.filename,
        "docx_filename": f"{PurePath(request.filename).stem or 'document'}.docx",
        "md_filename": f"{PurePath(request.filename).stem or 'document'}.md",
        "docx_base64": result.get("docx") if request.wants_docx else None,
        "markdown": result.get("docling_md") if request.wants_markdown else None,
        "preprocessed_pdf_base64": result.get("preprocessed_pdf"),
        "progress": result.get("progress", []),
        "ocr_preview": result.get("ocr_preview"),
        "mathpix_preview": result.get("mathpix_preview"),
        "meta": result.get("meta", {}),
    }


@app.post("/api/convert")
async def api_convert(
    request: ConvertRequest = Depends(_read_convert_request),
) -> dict:
    try:
        result = await asyncio.wait_for(
            convert_pdf_to_docx(
                source=request.source,
                options=request.options,
            ),
            timeout=settings.timeout_ms / 1000.0,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail={
                "error": "TIMEOUT",
                "details": f"Conversion exceeded {settings.timeout_ms} ms",
            },
        ) from exc
    if result.get("error"):
        code = result.get("error")
        status_code = 400 if code == "VALIDATION" else 500
        raise HTTPException(status_code=status_code, detail=result)

    return _format_convert_response(request, result)


async def _run_job(job: ConversionJob) -> None:
    job.start()
    try:
        result = await convert_pdf_to_docx(
            source=_job_conversion_source(job),
            options=job.request.options,
            progress_callback=job.update,
        )
        if result.get("error"):
            LOGGER.warning(
                "PDF conversion job failed job_id=%s stage=%s error=%s",
                job.id,
                job.stage,
                result.get("error"),
            )
            job.fail(result)
            return
        formatted = _format_convert_response(job.request, result)
        job.succeed(_store_job_result(job, formatted))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception(
            "PDF conversion job crashed job_id=%s stage=%s",
            job.id,
            job.stage,
        )
        job.fail({"error": "CONVERSION", "details": str(exc)})
    finally:
        _remove_job_source(job)


def _run_job_in_thread(job: ConversionJob) -> None:
    asyncio.run(_run_job(job))


@app.post("/api/jobs", status_code=202)
async def api_create_job(
    request: ConvertRequest = Depends(_read_convert_request),
) -> dict:
    _cleanup_jobs()
    if not JOB_SLOTS.acquire(blocking=False):
        raise HTTPException(
            status_code=503,
            detail="conversion queue is full; retry later",
        )
    job = ConversionJob(id=uuid.uuid4().hex, request=request)
    try:
        _store_job_source(job)
        _persist_job(job, force=True)
    except Exception as exc:
        JOB_SLOTS.release()
        shutil.rmtree(_job_dir(job.id), ignore_errors=True)
        LOGGER.exception("Failed to store PDF conversion job job_id=%s", job.id)
        raise HTTPException(
            status_code=503,
            detail="conversion storage unavailable",
        ) from exc
    with JOBS_LOCK:
        JOBS[job.id] = job
    try:
        future = JOB_EXECUTOR.submit(_run_job_in_thread, job)
    except Exception:
        JOB_SLOTS.release()
        with JOBS_LOCK:
            JOBS.pop(job.id, None)
        shutil.rmtree(_job_dir(job.id), ignore_errors=True)
        LOGGER.exception("Failed to enqueue PDF conversion job job_id=%s", job.id)
        raise HTTPException(status_code=503, detail="conversion queue unavailable")
    future.add_done_callback(lambda _future: JOB_SLOTS.release())
    return job.snapshot()


@app.get("/api/jobs/{job_id}")
async def api_get_job(job_id: str) -> dict:
    return _get_job(job_id).snapshot()


@app.get("/api/jobs/{job_id}/result")
async def api_get_job_result(job_id: str) -> dict:
    job = _get_job(job_id)
    snapshot = job.snapshot()
    if snapshot["status"] == "failed":
        raise HTTPException(status_code=500, detail=snapshot["error"])
    if snapshot["status"] != "succeeded" or not snapshot["result_available"]:
        raise HTTPException(status_code=409, detail=snapshot)
    if job.result is None and not _job_has_artifacts(job):
        raise HTTPException(status_code=409, detail=snapshot)
    return _materialize_job_result(job)


def _download_response(data: bytes, filename: str, media_type: str) -> Response:
    quoted = quote(filename)
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quoted}",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/jobs/{job_id}/download/{artifact}")
async def api_download_job_artifact(
    job_id: str,
    artifact: Literal["docx", "md", "preprocessed-pdf"],
) -> Response:
    job = _get_job(job_id)
    snapshot = job.snapshot()
    if snapshot["status"] == "failed":
        raise HTTPException(status_code=500, detail=snapshot["error"])
    if snapshot["status"] != "succeeded" or not snapshot["result_available"]:
        raise HTTPException(status_code=409, detail=snapshot)

    result = job.result or {}
    if artifact == "docx":
        path = _job_artifact_path(job, "docx")
        value = result.get("docx_base64")
        if path.is_file():
            data = path.read_bytes()
        elif value:
            data = base64.b64decode(value)
        else:
            raise HTTPException(status_code=404, detail="DOCX is not available")
        return _download_response(
            data,
            job.docx_filename(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    if artifact == "md":
        path = _job_artifact_path(job, "md")
        value = result.get("markdown")
        if path.is_file():
            data = path.read_bytes()
        elif value:
            data = str(value).encode("utf-8")
        else:
            raise HTTPException(status_code=404, detail="Markdown is not available")
        return _download_response(
            data,
            job.md_filename(),
            "text/markdown; charset=utf-8",
        )

    path = _job_artifact_path(job, "preprocessed-pdf")
    value = result.get("preprocessed_pdf_base64")
    if path.is_file():
        data = path.read_bytes()
    elif value:
        data = base64.b64decode(value)
    else:
        raise HTTPException(
            status_code=404,
            detail="Preprocessed PDF is not available",
        )
    return _download_response(
        data,
        "preprocessed.pdf",
        "application/pdf",
    )


@app.get("/", response_class=HTMLResponse)
async def web_index() -> str:
    max_mb = html.escape(str(settings.max_upload_mb))
    max_pages = html.escape(str(settings.max_pages))
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>PDF Converter</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #f7f7f5;
      --fg: #191a1c;
      --muted: #696f78;
      --line: #d7d9dc;
      --accent: #1267b1;
      --panel: #ffffff;
      --danger: #b3261e;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #101214;
        --fg: #f4f5f6;
        --muted: #a5abb3;
        --line: #34383d;
        --accent: #65a9e8;
        --panel: #181b1f;
        --danger: #ffb4ab;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--fg);
      font-family: Inter, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      line-height: 1.45;
    }}
    main {{
      width: min(1120px, calc(100vw - 32px));
      margin: 0 auto;
      padding: 28px 0 40px;
    }}
    h1 {{
      margin: 0 0 20px;
      font-size: 28px;
      line-height: 1.15;
      font-weight: 680;
      letter-spacing: 0;
    }}
    form, .result {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 18px;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 14px;
    }}
    label {{
      display: grid;
      gap: 6px;
      color: var(--muted);
      font-size: 13px;
    }}
    input, select, button {{
      width: 100%;
      min-height: 38px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: transparent;
      color: var(--fg);
      font: inherit;
      padding: 7px 9px;
    }}
    input[type="checkbox"] {{
      width: 18px;
      min-height: 18px;
      padding: 0;
    }}
    .file-row {{
      grid-column: 1 / -1;
      display: grid;
      grid-template-columns: 1fr 160px;
      gap: 14px;
      align-items: end;
    }}
    .check {{
      display: flex;
      align-items: center;
      gap: 8px;
      min-height: 38px;
      color: var(--fg);
    }}
    button {{
      cursor: pointer;
      color: white;
      background: var(--accent);
      border-color: var(--accent);
      font-weight: 620;
    }}
    button:disabled {{
      cursor: wait;
      opacity: 0.7;
    }}
    .result {{
      margin-top: 16px;
      display: none;
    }}
    .result[data-visible="true"] {{
      display: block;
    }}
    .downloads {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin: 0 0 14px;
    }}
    .downloads a {{
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 8px 10px;
      color: var(--fg);
      text-decoration: none;
    }}
    .progress-head {{
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 10px;
      align-items: center;
      margin: 0 0 10px;
      color: var(--muted);
      font-size: 13px;
    }}
    .meter {{
      height: 10px;
      margin: 0 0 12px;
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: 999px;
      background: color-mix(in srgb, var(--panel), var(--fg) 5%);
    }}
    .meter span {{
      display: block;
      width: 0%;
      height: 100%;
      background: var(--accent);
      transition: width 0.25s ease;
    }}
    pre {{
      overflow: auto;
      max-height: 360px;
      padding: 12px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: color-mix(in srgb, var(--panel), var(--fg) 4%);
      white-space: pre-wrap;
    }}
    .error {{ color: var(--danger); }}
    @media (max-width: 820px) {{
      .grid {{ grid-template-columns: 1fr 1fr; }}
      .file-row {{ grid-template-columns: 1fr; }}
    }}
    @media (max-width: 560px) {{
      main {{ width: min(100vw - 20px, 1120px); padding-top: 18px; }}
      .grid {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
<main>
  <h1>PDF Converter</h1>
  <form id="convert-form">
    <div class="grid">
      <div class="file-row">
        <label>PDF, max {max_mb} MB
          <input name="file" type="file" accept="application/pdf,.pdf" required>
        </label>
        <label>Output
          <select name="output">
            <option value="both">DOCX + MD</option>
            <option value="docx">DOCX</option>
            <option value="md">MD</option>
          </select>
        </label>
      </div>
      <label>Language
        <input name="language" value="rus+eng">
      </label>
      <label>Translate to
        <select name="target_language">
          <option value="">No translation</option>
          <option value="Russian">Russian</option>
          <option value="English">English</option>
          <option value="German">German</option>
          <option value="French">French</option>
          <option value="Spanish">Spanish</option>
        </select>
      </label>
      <label>Math OCR
        <select name="math_ocr_provider">
          <option value="off">off</option>
          <option value="auto">auto</option>
          <option value="mathpix">mathpix</option>
          <option value="local_im2latex">local_im2latex</option>
        </select>
      </label>
      <label>Formula pages
        <input name="formulas_max_pages" type="number" min="1" max="500" placeholder="auto">
      </label>
      <label>Max pages
        <input name="max_pages" type="number" min="1" max="500" placeholder="{max_pages}">
      </label>
      <label>Password
        <input name="password" type="password" autocomplete="off">
      </label>
      <label class="check"><input name="ocr_preprocess_save" type="checkbox"> Save preprocessed PDF</label>
      <button type="submit">Convert</button>
    </div>
  </form>
  <section id="result" class="result">
    <div id="downloads" class="downloads"></div>
    <div class="progress-head">
      <span id="progress-title">Waiting</span>
      <span id="progress-time"></span>
    </div>
    <div class="meter" aria-hidden="true"><span id="progress-bar"></span></div>
    <pre id="status"></pre>
    <pre id="preview"></pre>
  </section>
</main>
<script>
const form = document.getElementById('convert-form');
const result = document.getElementById('result');
const downloads = document.getElementById('downloads');
const statusBox = document.getElementById('status');
const preview = document.getElementById('preview');
const progressTitle = document.getElementById('progress-title');
const progressTime = document.getElementById('progress-time');
const progressBar = document.getElementById('progress-bar');

function addDownload(label, filename, url) {{
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.textContent = label;
  downloads.appendChild(link);
}}

function formatDuration(seconds) {{
  if (seconds == null || !Number.isFinite(Number(seconds))) return '';
  const total = Math.max(0, Math.round(Number(seconds)));
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  if (minutes <= 0) return `${{rest}}s`;
  return `${{minutes}}m ${{String(rest).padStart(2, '0')}}s`;
}}

function formatEvent(item) {{
  const pieces = [item.stage || 'progress'];
  if (item.message) pieces.push(item.message);
  if (item.detail) pieces.push(item.detail);
  if (item.current != null && item.total != null) {{
    pieces.push(`${{item.current}}/${{item.total}}`);
  }}
  if (item.percent != null) pieces.push(`${{Math.round(Number(item.percent))}}%`);
  return pieces.join(' · ');
}}

function renderJob(job) {{
  const percent = Math.max(0, Math.min(100, Number(job.percent || 0)));
  progressBar.style.width = `${{percent}}%`;
  progressTitle.textContent = `${{job.status}} · ${{Math.round(percent)}}% · ${{job.message || job.stage || ''}}`;
  const elapsed = formatDuration(job.elapsed_seconds);
  const eta = formatDuration(job.eta_seconds);
  progressTime.textContent = eta ? `elapsed ${{elapsed}} · left ~${{eta}}` : (elapsed ? `elapsed ${{elapsed}}` : '');
  const events = (job.progress || []).slice(-14).map(formatEvent);
  statusBox.className = job.status === 'failed' ? 'error' : '';
  statusBox.textContent = events.length ? events.join('\\n') : (job.message || 'Queued');
}}

function renderDownloads(job) {{
  downloads.replaceChildren();
  const items = job.downloads || [];
  for (const item of items) {{
    addDownload(item.label, item.filename, item.url);
  }}
  if (!items.length) {{
    statusBox.className = 'error';
    statusBox.textContent = 'Conversion finished, but no downloadable output was produced.';
  }}
}}

async function fetchJson(url, options) {{
  const response = await fetch(url, options);
  const payload = await response.json();
  if (!response.ok) throw payload;
  return payload;
}}

form.addEventListener('submit', async (event) => {{
  event.preventDefault();
  const button = form.querySelector('button');
  button.disabled = true;
  result.dataset.visible = 'true';
  downloads.replaceChildren();
  statusBox.className = '';
  statusBox.textContent = 'Uploading...';
  preview.textContent = '';
  progressTitle.textContent = 'Uploading';
  progressTime.textContent = '';
  progressBar.style.width = '0%';

  const data = new FormData(form);
  for (const key of ['max_pages', 'formulas_max_pages', 'password', 'target_language']) {{
    if (!data.get(key)) data.delete(key);
  }}

  try {{
    let job = await fetchJson('api/jobs', {{ method: 'POST', body: data }});
    renderJob(job);
    while (job.status === 'queued' || job.status === 'running') {{
      await new Promise(resolve => setTimeout(resolve, 1000));
      job = await fetchJson(`api/jobs/${{job.id}}`);
      renderJob(job);
    }}
    if (job.status === 'failed') throw job.error || job;
    renderJob(job);
    renderDownloads(job);
  }} catch (error) {{
    statusBox.className = 'error';
    statusBox.textContent = JSON.stringify(error, null, 2);
    progressTitle.textContent = 'Failed';
  }} finally {{
    button.disabled = false;
  }}
}});
</script>
</body>
</html>"""
