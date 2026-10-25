import threading
import time

from pdf_docx_mcp.llm_translate import (
    TextBlockForTranslation,
    TranslationConfig,
    _call_openai_chat,
    split_markdown_for_translation,
    translate_markdown,
    translate_text_blocks,
)


def test_split_markdown_for_translation_chunks_by_paragraph_not_page():
    markdown = "\n\n".join(
        [
            "## Page 1",
            "Первый абзац с продолжением мысли.",
            "## Page 2",
            "Второй абзац завершает эту мысль.",
        ]
    )

    chunks = split_markdown_for_translation(markdown, chunk_chars=1_000)

    assert len(chunks) == 1
    assert "## Page 1" in chunks[0]
    assert "## Page 2" in chunks[0]


def test_translate_markdown_passes_previous_context_without_output_overlap(monkeypatch):
    calls = []

    def fake_call(fragment, target_language, previous_context, config):
        calls.append(
            {
                "fragment": fragment,
                "target_language": target_language,
                "previous_context": previous_context,
                "model": config.model,
            }
        )
        if previous_context:
            assert not fragment.startswith(previous_context)
        return f"TRANSLATED[{len(calls)}]"

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake_call)

    first = "Первый длинный абзац для перевода. " * 20
    second = "Второй длинный абзац для перевода. " * 20
    third = "Третий длинный абзац для перевода. " * 20
    markdown = "\n\n".join([first, second, third])

    result = translate_markdown(
        markdown,
        "English",
        TranslationConfig(
            base_url="http://gateway/v1",
            api_key="key",
            model="model",
            chunk_chars=1_000,
            concurrency=1,
        ),
    )

    assert result == "TRANSLATED[1]\n\nTRANSLATED[2]\n\nTRANSLATED[3]"
    assert calls[0]["previous_context"] == ""
    assert calls[1]["previous_context"] == first.strip()
    assert calls[2]["previous_context"] == second.strip()
    assert calls[1]["fragment"].startswith(second.strip())
    assert calls[2]["fragment"].startswith(third.strip())


def test_translate_markdown_drops_source_context_echo(monkeypatch):
    def fake_call(fragment, target_language, previous_context, config):
        if previous_context:
            return f"{previous_context}\n\nTRANSLATED_CURRENT"
        return "TRANSLATED_FIRST"

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake_call)

    first = "Первый длинный абзац для перевода. " * 20
    second = "Второй длинный абзац для перевода. " * 20
    markdown = "\n\n".join([first, second])

    result = translate_markdown(
        markdown,
        "English",
        TranslationConfig(
            base_url="http://gateway/v1",
            api_key="key",
            model="model",
            chunk_chars=1_000,
            concurrency=1,
        ),
    )

    assert result == "TRANSLATED_FIRST\n\nTRANSLATED_CURRENT"


def test_translate_markdown_collapses_repetition_in_model_output(monkeypatch):
    def fake_call(fragment, target_language, previous_context, config):
        return "Начало. " + ("объединяют сюда и ту же манию величия: " * 12)

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake_call)

    result = translate_markdown(
        "Исходный текст для перевода.",
        "Russian",
        TranslationConfig(
            base_url="http://gateway/v1",
            api_key="key",
            model="model",
            chunk_chars=1_000,
            concurrency=1,
        ),
    )

    assert result.count("объединяют сюда") <= 1


def test_translate_markdown_runs_chunks_in_parallel_and_preserves_order(monkeypatch):
    active = 0
    max_active = 0
    lock = threading.Lock()

    def fake_call(fragment, target_language, previous_context, config):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            actual_fragment = fragment
            if actual_fragment.startswith("one"):
                time.sleep(0.05)
            translated = actual_fragment.split()[0].upper()
            return translated
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake_call)

    markdown = "\n\n".join(
        [
            "one " + ("текст. " * 80),
            "two " + ("текст. " * 80),
            "three " + ("текст. " * 80),
        ]
    )

    result = translate_markdown(
        markdown,
        "English",
        TranslationConfig(
            base_url="http://gateway/v1",
            api_key="key",
            model="model",
            chunk_chars=1_000,
            concurrency=3,
        ),
    )

    assert result == "ONE\n\nTWO\n\nTHREE"
    assert max_active > 1


def test_translate_markdown_protects_embedded_images(monkeypatch):
    calls = []

    def fake_call(fragment, target_language, previous_context, config):
        calls.append(fragment)
        return fragment.replace("Текст", "Text")

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake_call)

    image = "![scan](data:image/png;base64," + ("A" * 120_000) + ")"
    markdown = f"Текст до.\n\n{image}\n\nТекст после."

    result = translate_markdown(
        markdown,
        "English",
        TranslationConfig(
            base_url="http://gateway/v1",
            api_key="key",
            model="model",
            chunk_chars=1_000,
            concurrency=1,
        ),
    )

    assert "data:image/png;base64" in result
    assert image in result
    assert all("data:image/png;base64" not in fragment for fragment in calls)
    assert max(len(fragment) for fragment in calls) < 2_000


def test_call_openai_chat_passes_max_tokens(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "Translated"}}]}

    def fake_post(url, json, headers, timeout):
        captured["payload"] = json
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", fake_post)

    result = _call_openai_chat(
        "Fragment",
        "English",
        "",
        TranslationConfig(
            base_url="http://gateway/v1",
            api_key="key",
            model="model",
            timeout_ms=2_000_000,
            max_tokens=32_000,
        ),
    )

    assert result == "Translated"
    assert captured["payload"]["max_tokens"] == 32_000
    assert captured["timeout"] == 2_000


def test_translate_text_blocks_preserves_block_ids_and_order(monkeypatch):
    calls = []

    def fake_call(blocks, target_language, previous_context, config):
        calls.append(
            {
                "ids": [block.block_id for block in blocks],
                "previous_context": previous_context,
            }
        )
        return {
            block.block_id: f"{block.text} translated"
            for block in blocks
        }

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat_blocks", fake_call)

    blocks = [
        TextBlockForTranslation("b1", "Первый блок. " * 90),
        TextBlockForTranslation("b2", "Второй блок. " * 90),
        TextBlockForTranslation("b3", "Третий блок. " * 90),
    ]

    result = translate_text_blocks(
        blocks,
        "English",
        TranslationConfig(
            base_url="http://gateway/v1",
            api_key="key",
            model="model",
            chunk_chars=1_000,
            concurrency=1,
        ),
    )

    assert list(result) == ["b1", "b2", "b3"]
    assert result["b2"].endswith("translated")
    assert calls[0]["previous_context"] == ""
    assert calls[1]["previous_context"].startswith("Первый блок")


def test_malformed_block_json_is_retried_in_smaller_batches(monkeypatch):
    import json as json_module
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    calls = []

    class Response:
        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': {'content': self.content}, 'finish_reason': 'stop'}]}

    def fake_post(url, json, headers, timeout):
        prompt = json['messages'][1]['content']
        source = prompt.split('<blocks_json>\n')[1].split('\n</blocks_json>')[0]
        items = json_module.loads(source)
        ids = [item['id'] for item in items]
        calls.append(ids)
        if len(items) > 1:
            return Response('[{"id":"b1","text":"Ошибка "кавычек""}]')
        return Response(json_module.dumps([{'id': ids[0], 'text': 'Перевод '+ids[0]}]))

    monkeypatch.setattr('pdf_docx_mcp.llm_translate.requests.post', fake_post)
    blocks = [TextBlockForTranslation('b1', 'First'), TextBlockForTranslation('b2', 'Second')]
    result = _call_openai_chat_blocks(blocks, 'Russian', '', TranslationConfig('http://gateway/v1', None, 'model'))
    assert result == {'b1': 'Перевод b1', 'b2': 'Перевод b2'}
    assert calls == [['b1', 'b2'], ['b1'], ['b2']]


def test_single_block_with_invalid_json_uses_plain_text_without_losing_quotes(monkeypatch):
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    calls = []

    class Response:
        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': {'content': self.content}, 'finish_reason': 'stop'}]}

    def fake_post(url, json, headers, timeout):
        prompt = json['messages'][1]['content']
        calls.append(prompt)
        if '<blocks_json>' in prompt:
            return Response('[{"id":"b1","text":"Он сказал "да"."}]')
        assert '<fragment>\nHe said "yes".\n</fragment>' in prompt
        return Response('Он сказал "да".')

    monkeypatch.setattr('pdf_docx_mcp.llm_translate.requests.post', fake_post)
    result = _call_openai_chat_blocks([TextBlockForTranslation('b1', 'He said "yes".')], 'Russian', '', TranslationConfig('http://gateway/v1', None, 'model'))
    assert result == {'b1': 'Он сказал "да".'}
    assert len(calls) == 2


def test_block_translation_does_not_hide_empty_responses(monkeypatch):
    import pytest
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    class Response:
        def __init__(self, content, finish_reason):
            self.content = content
            self.finish_reason = finish_reason

        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': {'content': self.content}, 'finish_reason': self.finish_reason}]}

    monkeypatch.setattr('pdf_docx_mcp.llm_translate._call_openai_chat', lambda *args: pytest.fail('Plain-text fallback must not accept incomplete output'))
    for content, reason, message in [('', 'stop', 'empty message')]:
        monkeypatch.setattr('pdf_docx_mcp.llm_translate.requests.post', lambda *args, **kwargs: Response(content, reason))
        with pytest.raises(RuntimeError, match=message):
            _call_openai_chat_blocks([TextBlockForTranslation('b1', 'Source')], 'Russian', '', TranslationConfig('http://gateway/v1', None, 'model'))


def test_missing_blocks_are_translated_individually_without_repeating_completed_blocks(monkeypatch):
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": '[{"id":"b1","text":"Первый"}]'}, "finish_reason": "stop"}]}

    calls = []
    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", lambda *args, **kwargs: Response())

    def fake_translate(text, language, context, config):
        calls.append((text, language, context))
        return "Второй"

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake_translate)
    result = _call_openai_chat_blocks(
        [TextBlockForTranslation("b1", "First"), TextBlockForTranslation("b2", "Second")],
        "Russian", "Previous", TranslationConfig("http://gateway/v1", None, "model"),
    )
    assert result == {"b1": "Первый", "b2": "Второй"}
    assert calls == [("Second", "Russian", "Previous")]


def test_missing_block_recovery_does_not_hide_translation_failure(monkeypatch):
    import pytest
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "[]"}, "finish_reason": "stop"}]}

    calls = []
    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", lambda *args, **kwargs: Response())

    def fail_translate(*args):
        calls.append(args[0])
        raise RuntimeError("translation response has empty message content")

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fail_translate)
    with pytest.raises(RuntimeError, match="empty message"):
        _call_openai_chat_blocks([TextBlockForTranslation("b1", "Source")], "Russian", "", TranslationConfig("http://gateway/v1", None, "model"))
    assert calls == ["Source"]


def test_failed_chunk_returns_without_waiting_for_other_queued_translations(monkeypatch):

    release = threading.Event()
    active = threading.Event()
    finished = threading.Event()
    calls = []

    def fake_call(blocks, *args):
        block_id = blocks[0].block_id
        calls.append(block_id)
        if block_id == "b0":
            assert active.wait(2)
            raise RuntimeError("model failed")
        active.set()
        release.wait(3)
        return {block_id: "Перевод"}

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat_blocks", fake_call)
    errors = []

    def run():
        try:
            translate_text_blocks(
                [TextBlockForTranslation(f"b{i}", "Source " * 200) for i in range(20)],
                "Russian", TranslationConfig("http://gateway/v1", None, "model", chunk_chars=1_000, concurrency=2),
            )
        except RuntimeError as exc:
            errors.append(str(exc))
        finally:
            finished.set()

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert finished.wait(1), "An error must not wait for unfinished translations"
        assert errors == ["model failed"]
        assert len(calls) < 20
    finally:
        release.set()
        worker.join(5)


def test_translation_timeout_defaults_to_200_seconds():
    from pdf_docx_mcp.config import Settings

    assert TranslationConfig("http://gateway/v1", None, "model").timeout_ms == 200_000
    assert Settings(_env_file=None).translation_timeout_ms == 200_000


def test_translation_retries_timeout_and_preserves_completed_chunk(monkeypatch):
    import json as json_module
    import requests

    calls = []

    class Response:
        def __init__(self, block_id):
            self.block_id = block_id

        def raise_for_status(self):
            pass

        def json(self):
            content = json_module.dumps([{"id": self.block_id, "text": "Перевод " + self.block_id}])
            return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

    def fake_post(url, json, headers, timeout):
        assert timeout == 200
        prompt = json["messages"][1]["content"]
        items = json_module.loads(prompt.split("<blocks_json>\n")[1].split("\n</blocks_json>")[0])
        block_id = items[0]["id"]
        calls.append(block_id)
        if block_id == "retry" and calls.count(block_id) < 3:
            raise requests.exceptions.ReadTimeout("model did not respond")
        return Response(block_id)

    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", fake_post)
    result = translate_text_blocks(
        [TextBlockForTranslation("good", "First " * 200), TextBlockForTranslation("retry", "Second " * 200)],
        "Russian", TranslationConfig("http://gateway/v1", None, "model", chunk_chars=1_000, concurrency=1),
    )
    assert result == {"good": "Перевод good", "retry": "Перевод retry"}
    assert calls == ["good", "retry", "retry", "retry"]


def test_plain_text_translation_retries_and_stops_after_three_timeouts(monkeypatch):
    import pytest
    import requests

    calls = []

    def fake_post(*args, **kwargs):
        calls.append(kwargs["json"])
        assert kwargs["timeout"] == 200
        raise requests.exceptions.ReadTimeout("model did not respond")

    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", fake_post)
    with pytest.raises(requests.exceptions.ReadTimeout):
        _call_openai_chat("Source", "Russian", "", TranslationConfig("http://gateway/v1", None, "model"))
    assert len(calls) == 3
    assert all(payload == calls[0] for payload in calls)


def test_translation_does_not_retry_http_errors(monkeypatch):
    import pytest
    import requests
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    calls = []

    class Response:
        def raise_for_status(self):
            raise requests.exceptions.HTTPError("401 Unauthorized")

    def fake_post(*args, **kwargs):
        calls.append(1)
        return Response()

    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", fake_post)
    with pytest.raises(requests.exceptions.HTTPError):
        _call_openai_chat_blocks([TextBlockForTranslation("b1", "Source")], "Russian", "", TranslationConfig("http://gateway/v1", None, "model"))
    assert len(calls) == 1


def test_empty_block_text_is_retranslated_without_repeating_valid_blocks(monkeypatch):
    import json as json_module
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    calls = []

    class Response:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

        def json(self):
            content = json_module.dumps([{"id": "good", "text": "Готовый перевод"}, {"id": "empty", "text": self.text}])
            return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

    def fake_plain(text, language, context, config):
        calls.append(text)
        return "Восстановленный перевод"

    monkeypatch.setattr("pdf_docx_mcp.llm_translate._call_openai_chat", fake_plain)
    for empty in ("", " \n ", None):
        monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", lambda *args, **kwargs: Response(empty))
        result = _call_openai_chat_blocks(
            [TextBlockForTranslation("good", "First"), TextBlockForTranslation("empty", "Second")],
            "Russian", "Previous", TranslationConfig("http://gateway/v1", None, "model"),
        )
        assert result == {"good": "Готовый перевод", "empty": "Восстановленный перевод"}
    assert calls == ["Second"] * 3


def test_empty_block_recovery_does_not_accept_empty_plain_translation(monkeypatch):
    import pytest
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    class Response:
        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": self.content}, "finish_reason": "stop"}]}

    calls = []

    def fake_post(*args, **kwargs):
        prompt = kwargs["json"]["messages"][1]["content"]
        calls.append(prompt)
        return Response('[{"id":"b1","text":""}]' if "<blocks_json>" in prompt else "")

    monkeypatch.setattr("pdf_docx_mcp.llm_translate.requests.post", fake_post)
    with pytest.raises(RuntimeError, match="empty message content"):
        _call_openai_chat_blocks([TextBlockForTranslation("b1", "Source")], "Russian", "", TranslationConfig("http://gateway/v1", None, "model"))
    assert len(calls) == 2


def test_truncated_batches_are_retranslated_in_smaller_groups(monkeypatch):
    import json as json_module
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    calls = []

    class Response:
        def __init__(self, content, reason):
            self.content, self.reason = content, reason

        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': {'content': self.content}, 'finish_reason': self.reason}]}

    def post(url, json, headers, timeout):
        assert json['max_tokens'] == 32_000 and timeout == 200
        prompt = json['messages'][1]['content']
        items = json_module.loads(prompt.split('<blocks_json>\n')[1].split('\n</blocks_json>')[0])
        calls.append([item['id'] for item in items])
        if len(items) > 1:
            return Response('[{"id":"b1","text":"Обрезанный текст"}]', 'length')
        return Response(json_module.dumps([{'id': items[0]['id'], 'text': 'Перевод ' + items[0]['text']}]), 'stop')

    monkeypatch.setattr('pdf_docx_mcp.llm_translate.requests.post', post)
    blocks = [TextBlockForTranslation('b' + str(i), 'Source ' + str(i)) for i in range(1, 5)]
    result = _call_openai_chat_blocks(blocks, 'Russian', '', TranslationConfig('http://gateway/v1', None, 'model', max_tokens=32_000, timeout_ms=200_000))
    assert result == {b.block_id: 'Перевод ' + b.text for b in blocks}
    assert calls == [['b1', 'b2', 'b3', 'b4'], ['b1', 'b2'], ['b1'], ['b2'], ['b3', 'b4'], ['b3'], ['b4']]


def test_truncated_single_block_uses_fresh_complete_translation(monkeypatch):
    from pdf_docx_mcp.llm_translate import _call_openai_chat_blocks

    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            complete = len(calls) == 3
            return {'choices': [{'message': {'content': 'Полный перевод' if complete else 'Неполный'}, 'finish_reason': 'stop' if complete else 'length'}]}

    def post(url, json, headers, timeout):
        calls.append(json['messages'][1]['content'])
        return Response()

    monkeypatch.setattr('pdf_docx_mcp.llm_translate.requests.post', post)
    result = _call_openai_chat_blocks([TextBlockForTranslation('b1', 'Source')], 'Russian', '', TranslationConfig('http://gateway/v1', None, 'model'))
    assert result == {'b1': 'Полный перевод'}
    assert len(calls) == 3 and '<blocks_json>' in calls[0]
    assert all('<fragment>\nSource\n</fragment>' in prompt for prompt in calls[1:])


def test_plain_translation_retries_truncation_but_remains_bounded(monkeypatch):
    import pytest

    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': {'content': 'Неполный'}, 'finish_reason': 'length'}]}

    def post(*args, **kwargs):
        calls.append(kwargs['json'])
        return Response()

    monkeypatch.setattr('pdf_docx_mcp.llm_translate.requests.post', post)
    with pytest.raises(RuntimeError, match='truncated'):
        _call_openai_chat('Source', 'Russian', '', TranslationConfig('http://gateway/v1', None, 'model'))
    assert len(calls) == 3
