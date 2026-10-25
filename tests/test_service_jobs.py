import asyncio
import base64
import threading
import time

from fastapi.testclient import TestClient

from pdf_docx_mcp import service


def test_job_api_reports_progress_and_result(monkeypatch):
    async def fake_convert_pdf_to_docx(source, options, progress_callback=None):
        assert source
        assert options["return_docx"] is True
        assert options["return_docling_md"] is True
        if progress_callback:
            progress_callback(
                {
                    "stage": "load",
                    "percent": 10,
                    "message": "PDF loaded",
                }
            )
        await asyncio.sleep(0.01)
        if progress_callback:
            progress_callback(
                {
                    "stage": "deepseek_ocr",
                    "percent": 55,
                    "message": "DeepSeek OCR: pages 4/4",
                    "current": 4,
                    "total": 4,
                }
            )
        return {
            "status": "ok",
            "docx": "ZG9jeA==",
            "docling_md": "# Done",
            "progress": [
                {"stage": "load", "percent": 10},
                {"stage": "deepseek_ocr", "percent": 55},
            ],
        }

    monkeypatch.setattr(service, "convert_pdf_to_docx", fake_convert_pdf_to_docx)
    with service.JOBS_LOCK:
        service.JOBS.clear()

    client = TestClient(service.app)
    response = client.post(
        "/api/jobs",
        files={"file": ("sample.pdf", b"%PDF-1.4\n", "application/pdf")},
        data={"output": "both"},
    )

    assert response.status_code == 202
    job_id = response.json()["id"]

    deadline = time.time() + 2
    snapshot = None
    while time.time() < deadline:
        status_response = client.get(f"/api/jobs/{job_id}")
        assert status_response.status_code == 200
        snapshot = status_response.json()
        if snapshot["status"] == "succeeded":
            break
        time.sleep(0.02)

    assert snapshot is not None
    assert snapshot["status"] == "succeeded"
    assert snapshot["percent"] == 100.0
    assert snapshot["result_available"] is True
    assert snapshot["downloads"][0]["artifact"] == "docx"
    assert snapshot["downloads"][0]["url"].endswith(f"/{job_id}/download/docx")
    assert any(item["stage"] == "deepseek_ocr" for item in snapshot["progress"])

    result_response = client.get(f"/api/jobs/{job_id}/result")
    assert result_response.status_code == 200
    result = result_response.json()
    assert result["docx_base64"] == "ZG9jeA=="
    assert result["markdown"] == "# Done"

    download_response = client.get(f"/api/jobs/{job_id}/download/docx")
    assert download_response.status_code == 200
    assert download_response.content == b"docx"
    assert download_response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert "attachment" in download_response.headers["content-disposition"]


def test_api_ignores_removed_auto_settings(monkeypatch):
    seen_options = None

    async def fake_convert_pdf_to_docx(source, options, progress_callback=None):
        nonlocal seen_options
        del progress_callback
        assert source
        seen_options = options
        return {
            "status": "ok",
            "docling_md": "# Done",
            "progress": [],
        }

    monkeypatch.setattr(service, "convert_pdf_to_docx", fake_convert_pdf_to_docx)
    client = TestClient(service.app)

    response = client.post(
        "/api/convert",
        files={"file": ("sample.pdf", b"%PDF-1.4\n", "application/pdf")},
        data={
            "output": "md",
            "ocr": "off",
            "ocr_backend": "tesseract",
            "ocr_merge_mode": "docling",
            "ocr_quality": "normal",
            "ocr_preprocess": "off",
            "docx_engine": "layout",
            "dpi": "72",
            "images": "drop",
            "formulas": "image",
            "language": "rus+eng",
            "ocr_preprocess_save": "true",
        },
    )

    assert response.status_code == 200
    assert seen_options is not None
    assert seen_options["return_docx"] is False
    assert seen_options["return_docling_md"] is True
    assert seen_options["language"] == "rus+eng"
    assert seen_options["ocr_preprocess_save"] is True
    for removed_key in (
        "ocr",
        "ocr_backend",
        "ocr_merge_mode",
        "ocr_quality",
        "ocr_preprocess",
        "docx_engine",
        "dpi",
        "images",
        "formulas",
    ):
        assert removed_key not in seen_options


def test_job_eta_respects_minimum_page_costs_for_ocr_docling_translation():
    now = time.time()
    request = service.ConvertRequest(
        filename="sample.pdf",
        source="pdf",
        wants_docx=True,
        wants_markdown=True,
        options={
            "return_docx": True,
            "return_docling_md": True,
            "target_language": "English",
        },
    )
    job = service.ConversionJob(id="eta", request=request)
    job.start()
    job.started_at = now - 20
    job.update(
        {
            "stage": "progress",
            "percent": 15,
            "message": "PDF открыт: 10 стр.",
            "ts": now - 15,
        }
    )
    job.update(
        {
            "stage": "detect_ocr",
            "detail": "needs_ocr=True",
            "ts": now - 14,
        }
    )
    job.update(
        {
            "stage": "progress",
            "percent": 25,
            "message": "OCR нужен",
            "ts": now - 13,
        }
    )

    snapshot = job.snapshot()

    assert snapshot["eta_seconds"] >= 90.0


def test_job_eta_uses_remaining_ocr_pages_plus_docling_floor():
    now = time.time()
    request = service.ConvertRequest(
        filename="sample.pdf",
        source="pdf",
        wants_docx=False,
        wants_markdown=True,
        options={"return_docling_md": True},
    )
    job = service.ConversionJob(id="eta", request=request)
    job.start()
    job.started_at = now - 10
    job.update(
        {
            "stage": "progress",
            "percent": 15,
            "message": "PDF открыт: 10 стр.",
            "ts": now - 9,
        }
    )
    job.update(
        {
            "stage": "detect_ocr",
            "detail": "needs_ocr=True",
            "ts": now - 8,
        }
    )
    job.update(
        {
            "stage": "deepseek_ocr",
            "percent": 35,
            "current": 2,
            "total": 10,
            "detail": "pages=2/10",
            "ts": now - 1,
        }
    )

    snapshot = job.snapshot()

    assert snapshot["eta_seconds"] >= 36.0


def test_job_eta_includes_preprocess_floor_when_needed():
    now = time.time()
    request = service.ConvertRequest(
        filename="sample.pdf",
        source="pdf",
        wants_docx=False,
        wants_markdown=True,
        options={"return_docling_md": True},
    )
    job = service.ConversionJob(id="eta", request=request)
    job.start()
    job.started_at = now - 10
    job.update(
        {
            "stage": "progress",
            "percent": 15,
            "message": "PDF открыт: 10 стр.",
            "ts": now - 9,
        }
    )
    job.update(
        {
            "stage": "detect_ocr",
            "detail": "needs_ocr=True",
            "ts": now - 8,
        }
    )
    job.update(
        {
            "stage": "detect_preprocess",
            "detail": "needs_preprocess=True",
            "ts": now - 7,
        }
    )
    job.update(
        {
            "stage": "progress",
            "percent": 27,
            "message": "Предобработка изображений...",
            "ts": now - 6,
        }
    )

    snapshot = job.snapshot()

    assert snapshot["eta_seconds"] >= 60.0


def test_job_eta_subtracts_elapsed_translation_floor():
    now = time.time()
    request = service.ConvertRequest(
        filename="sample.pdf",
        source="pdf",
        wants_docx=True,
        wants_markdown=True,
        options={
            "return_docx": True,
            "return_docling_md": True,
            "target_language": "English",
        },
    )
    job = service.ConversionJob(id="eta", request=request)
    job.start()
    job.started_at = now - 100
    for event in (
        {
            "stage": "progress",
            "percent": 15,
            "message": "PDF открыт: 10 стр.",
            "ts": now - 95,
        },
        {"stage": "detect_ocr", "detail": "needs_ocr=True", "ts": now - 94},
        {"stage": "deepseek_ocr", "detail": "done", "ts": now - 60},
        {"stage": "docling", "detail": "done", "ts": now - 20},
        {
            "stage": "translate",
            "percent": 76,
            "current": 0,
            "total": 3,
            "detail": "chunks=0/3",
            "ts": now - 10,
        },
    ):
        job.update(event)

    snapshot = job.snapshot()

    assert snapshot["eta_seconds"] >= 39.0


def test_job_state_and_artifacts_survive_reload(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "JOB_STORE_DIR", tmp_path / "jobs")
    request = service.ConvertRequest(
        filename="sample.pdf",
        source="pdf",
        wants_docx=True,
        wants_markdown=True,
        options={"return_docx": True, "return_docling_md": True},
    )
    job = service.ConversionJob(id="persisted", request=request)
    stored = service._store_job_result(
        job,
        {
            "filename": "sample.pdf",
            "docx_base64": base64.b64encode(b"docx").decode("ascii"),
            "markdown": "# Result",
        },
    )
    job.succeed(stored)

    loaded = service._load_persisted_job(
        service.JOB_STORE_DIR / job.id / "state.json"
    )
    result = service._materialize_job_result(loaded)

    assert loaded.status == "succeeded"
    assert result["docx_base64"] == base64.b64encode(b"docx").decode("ascii")
    assert result["markdown"] == "# Result"
    assert {item["artifact"] for item in loaded.available_downloads()} == {
        "docx",
        "md",
    }


def test_queued_job_source_is_spooled_to_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "JOB_STORE_DIR", tmp_path / "jobs")
    encoded = base64.b64encode(b"%PDF-1.4\n").decode("ascii")
    job = service.ConversionJob(
        id="spooled",
        request=service.ConvertRequest(
            filename="sample.pdf",
            source=encoded,
            wants_docx=False,
            wants_markdown=True,
            options={"return_docling_md": True},
        ),
    )

    service._store_job_source(job)

    assert job.request.source == ""
    assert service._job_source_path(job).read_bytes() == b"%PDF-1.4\n"
    assert service._job_source_path(job).stat().st_mode & 0o777 == 0o600
    assert service._job_source_path(job).parent.stat().st_mode & 0o777 == 0o700
    assert service._job_conversion_source(job) == encoded


def test_interrupted_job_is_failed_when_loaded(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "JOB_STORE_DIR", tmp_path / "jobs")
    job = service.ConversionJob(
        id="interrupted",
        request=service.ConvertRequest(
            filename="sample.pdf",
            source="pdf",
            wants_docx=False,
            wants_markdown=True,
            options={"return_docling_md": True},
        ),
    )
    job.start()

    loaded = service._load_persisted_job(
        service.JOB_STORE_DIR / job.id / "state.json"
    )

    assert loaded.status == "failed"
    assert loaded.error["error"] == "SERVICE_RESTART"


def test_job_api_rejects_when_conversion_queue_is_full(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(service, "JOB_SLOTS", slots)
    client = TestClient(service.app)

    response = client.post(
        "/api/jobs",
        files={"file": ("sample.pdf", b"%PDF-1.4\n", "application/pdf")},
        data={"output": "md"},
    )

    assert response.status_code == 503
    assert "queue is full" in response.json()["detail"]


def test_sync_conversion_still_enforces_request_timeout(monkeypatch):
    async def slow_convert(*args, **kwargs):
        await asyncio.sleep(0.05)
        return {"status": "ok"}

    monkeypatch.setattr(service.settings, "timeout_ms", 10)
    monkeypatch.setattr(service, "convert_pdf_to_docx", slow_convert)
    client = TestClient(service.app)
    response = client.post(
        "/api/convert",
        files={"file": ("sample.pdf", b"%PDF-1.4\n", "application/pdf")},
        data={"output": "md"},
    )
    assert response.status_code == 504
    assert response.json()["detail"]["error"] == "TIMEOUT"
