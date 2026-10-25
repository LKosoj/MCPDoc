import asyncio

from pdf_docx_mcp import service


def test_background_job_keeps_running_past_request_timeout_with_progress(monkeypatch):
    observed = []

    async def convert(source, options, progress_callback):
        for current in range(1, 4):
            await asyncio.sleep(0.02)
            progress_callback({'stage': 'translate', 'current': current, 'total': 3, 'percent': current * 30})
            observed.append(job.status)
        return {'status': 'ok', 'docling_md': 'Перевод завершён'}

    monkeypatch.setattr(service.settings, 'timeout_ms', 10)
    monkeypatch.setattr(service, 'convert_pdf_to_docx', convert)
    job = service.ConversionJob(id='duration-check', request=service.ConvertRequest(filename='large.pdf', source='pdf', wants_docx=False, wants_markdown=True, options={'return_docling_md': True}))
    asyncio.run(service._run_job(job))
    assert observed == ['running', 'running', 'running']
    assert job.status == 'succeeded'
    assert job.error is None
