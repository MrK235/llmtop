import asyncio
import importlib.util
import pathlib
import time


PATH = pathlib.Path(__file__).with_name("llmtop_run_metrics.py")
SPEC = importlib.util.spec_from_file_location("llmtop_filter", PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_find_metrics():
    metrics = MODULE.find_metrics({"done": True, "prompt_eval_count": 4, "eval_count": 8,
                                   "eval_duration": 1_000_000_000})
    assert metrics == {"prompt_eval_count": 4, "eval_count": 8,
                       "eval_duration": 1_000_000_000}
    assert MODULE.find_metrics({"usage": {"input_tokens": 2, "output_tokens": 3}}) == {
        "prompt_tokens": 2, "output_tokens": 3}
    assert MODULE.find_metrics({"usage": {"prompt_tokens": 2, "completion_tokens": 3}}) == {
        "prompt_tokens": 2, "output_tokens": 3}
    assert MODULE.find_metrics({"usage": {"completion_tokens": 3, "total_duration": 4}}) == {
        "output_tokens": 3, "total_duration": 4}
    assert MODULE.find_metrics({"usage": {"output_tokens": 3, "response_token/s": 4}}) == {
        "output_tokens": 3, "output_rate": 4}
    assert MODULE.find_metrics({"output": [{
        "type": "open_webui:context_compaction", "id": "cc-1", "summary": "private"
    }]}) == {
        "_compaction_delta": 1, "_compaction_markers": ["cc-1"],
        "_compaction_marker": "cc-1",
    }
    assert MODULE.find_metrics({"type": "context_compaction", "data": {
        "action": "context_compaction", "done": False,
    }}) is None
    assert MODULE.find_metrics({"type": "context_compaction", "data": {
        "action": "context_compaction", "done": True, "context_summary": "private",
    }})["_compaction_delta"] == 1
    assert MODULE.find_metrics({"usage": {"prompt_eval_duration": 5,
                                             "load_duration": 2}}) == {
        "prompt_eval_duration": 5, "load_duration": 2}
    # Open WebUI summiert input/output über Tool-Use-Modellaufrufe. Für den
    # Kontext ist der aktuelle Einzelaufruf aus prompt/completion maßgeblich.
    assert MODULE.find_metrics({"usage": {
        "input_tokens": 126382, "output_tokens": 1526,
        "prompt_tokens": 21208, "completion_tokens": 766,
    }}) == {"prompt_tokens": 21208, "output_tokens": 766}
    assert MODULE.has_generated_delta({"choices": [{"delta": {"content": "x"}}]})
    assert not MODULE.has_generated_delta({"usage": {"prompt_tokens": 2}})


async def exercise():
    adapter = MODULE.Filter()
    sent = []

    async def capture(event):
        sent.append(event)

    adapter._send = capture
    assert adapter._provider({"id": "remote:model", "owned_by": "openai"}) == "openai"
    assert adapter._provider(None) is None
    model = {"id": "qwen:test", "owned_by": "ollama"}
    metadata = {"message_id": "message-1"}
    body = {"model": "qwen:test", "messages": [{"role": "user", "content": "secret"}]}
    await adapter.request(body, metadata, model)
    await adapter.request(body, metadata, model)
    assert sent[0]["event"] == "started"
    assert sent[0]["total_duration_s"] == 0.0
    assert len([event for event in sent if event["event"] == "started"]) == 1
    assert len(adapter._runs[adapter._key("qwen:test", metadata)]) == 1
    assert "messages" not in sent[0]
    await adapter.stream({"model": "qwen:test", "usage": {
        "prompt_tokens": 2, "completion_tokens": 3, "eval_duration": 1_000_000_000}}, metadata, model)
    assert sent[1]["event"] == "updated"
    assert sent[1]["output_tokens"] == 3

    timing_adapter = MODULE.Filter()
    timing_sent = []

    async def capture_timing(event):
        timing_sent.append(event)

    timing_adapter._send = capture_timing
    timing_metadata = {"chat_id": "timing-chat", "message_id": "timing-1"}
    await timing_adapter.request(body, timing_metadata, model)
    await timing_adapter.stream({"model": "qwen:test", "choices": [{"delta": {"content": "x"}}]},
                                timing_metadata, model)
    first_token_updates = [event for event in timing_sent
                           if "first_token_duration_s" in event]
    assert len(first_token_updates) == 1
    assert first_token_updates[0]["first_token_duration_s"] >= 0
    await adapter.request(body, metadata, model)
    assert len([event for event in sent if event["event"] == "started"]) == 1
    await adapter.stream({"model": "qwen:test", "done": True, "eval_count": 5}, metadata, model)
    assert sent[2]["event"] == "completed"
    assert sent[2]["eval_count"] == 5
    assert sent[2]["total_duration_s"] >= 0
    await adapter.outlet({"model": "qwen:test", "messages": []}, metadata, model)
    assert len(sent) == 3

    await adapter.request(body, {"message_id": "a"}, model)
    await adapter.request(body, {"message_id": "b"}, model)
    await adapter.outlet({"model": "qwen:test"}, {"message_id": "a"}, model)
    await adapter.outlet({"model": "qwen:test"}, {"message_id": "b"}, model)
    assert len({event["run_id"] for event in sent if event["event"] == "completed"}) == 3

    starts_before = len([event for event in sent if event["event"] == "started"])
    await adapter.request(body, None, model)
    await adapter.request(body, None, model)
    # Zwei direkte Aufrufe ohne Identität werden im kurzen Debounce-Fenster
    # als derselbe Filterdurchlauf behandelt.
    assert len([event for event in sent if event["event"] == "started"]) == starts_before + 1

    context_adapter = MODULE.Filter()
    context_sent = []

    async def capture_context(event):
        context_sent.append(event)

    context_adapter._send = capture_context
    context_body = {"model": "qwen:test", "messages": [
        {"role": "user", "content": "secret"},
        {"role": "assistant", "usage": {"prompt_tokens": 12, "completion_tokens": 4}},
    ]}
    first_metadata = {"chat_id": "chat-context", "message_id": "context-1"}
    await context_adapter.request(context_body, first_metadata, model)
    assert context_sent[0]["event"] == "started"
    assert "context_tokens" not in context_sent[0]
    assert context_sent[1]["event"] == "updated"
    assert context_sent[1]["context_tokens"] == 16
    assert "messages" not in context_sent[1]
    await context_adapter.stream({"model": "qwen:test", "done": True,
                                  "prompt_eval_count": 20, "eval_count": 5},
                                 first_metadata, model)

    context_sent.clear()
    await context_adapter.request({"model": "qwen:test", "messages": []},
                                  {"chat_id": "chat-context", "message_id": "context-2"}, model)
    assert context_sent[0]["event"] == "started"
    assert context_sent[0]["context_tokens"] == 25
    assert len(context_sent) == 1

    duplicate_adapter = MODULE.Filter()
    duplicate_sent = []

    async def capture_duplicate(event):
        duplicate_sent.append(event)

    duplicate_adapter._send = capture_duplicate
    await duplicate_adapter.request(body, {"chat_id": "same-chat", "message_id": "one"}, model)
    await duplicate_adapter.request(body, {"chat_id": "same-chat", "message_id": "two"}, model)
    assert len([event for event in duplicate_sent if event["event"] == "started"]) == 1
    run = await duplicate_adapter._find_run("qwen:test", {"chat_id": "same-chat"})
    run["last_heartbeat"] = 0.0
    await duplicate_adapter.stream({"model": "qwen:test", "content": "delta"},
                                   {"chat_id": "same-chat", "message_id": "two"}, model)
    assert duplicate_sent[-1]["event"] == "updated"
    assert duplicate_sent[-1]["total_duration_s"] >= 0

    compaction_adapter = MODULE.Filter()
    compaction_sent = []

    async def capture_compaction(event):
        compaction_sent.append(event)

    compaction_adapter._send = capture_compaction
    compaction_metadata = {"chat_id": "compact-chat", "message_id": "compact-1"}
    await compaction_adapter.request(body, compaction_metadata, model)
    await compaction_adapter.stream({"model": "qwen:test", "done": True, "eval_count": 5},
                                    compaction_metadata, model)
    await compaction_adapter.outlet({"model": "qwen:test", "output": [{
        "type": "open_webui:context_compaction", "id": "cc-1", "summary": "private"
    }]}, compaction_metadata, model)
    completed = [event for event in compaction_sent if event["event"] == "completed"]
    assert len(completed) == 2
    assert completed[-1]["compactions"] == 1
    await compaction_adapter.outlet({"model": "qwen:test", "output": [{
        "type": "open_webui:context_compaction", "id": "cc-1", "summary": "private"
    }]}, compaction_metadata, model)
    assert len([event for event in compaction_sent if event["event"] == "completed"]) == 2


async def exercise_compaction_during_stream():
    adapter, sent = MODULE.Filter(), []

    async def capture(event):
        sent.append(event)

    adapter._send = capture
    model, metadata = {"owned_by": "ollama"}, {"chat_id": "c"}
    await adapter.request({"model": "m"}, metadata, model)
    await adapter.stream({"model": "m", "type": "context_compaction", "data": {
        "action": "context_compaction", "done": True, "id": "k1"}}, metadata, model)
    await adapter.stream({"model": "m", "done": True, "eval_count": 3}, metadata, model)
    assert [event.get("compactions") for event in sent] == [0, 1, 1]


async def exercise_unreachable_collector():
    """Ein hängender Collector hält die Antwort nicht auf; Abschlüsse kommen später an."""
    adapter, attempts, alive = MODULE.Filter(), [], {"value": False}
    adapter.valves.collector_token = "t"

    def slow(event):
        attempts.append(event["event"])
        if not alive["value"]:
            time.sleep(0.2)
        return alive["value"]

    adapter._send_sync = slow
    MODULE.RETRY_SECONDS = 0.1
    model, metadata = {"owned_by": "ollama"}, {"chat_id": "c"}
    started = time.monotonic()
    await adapter.request({"model": "m"}, metadata, model)
    for _ in range(20):
        await adapter.stream({"model": "m", "choices": [{"delta": {"content": "x"}}]}, metadata, model)
    assert time.monotonic() - started < 0.15
    await asyncio.sleep(0.3)
    before = len(attempts)
    adapter._runs[next(iter(adapter._runs))][0]["last_heartbeat"] = 0.0
    await adapter.stream({"model": "m", "content": "y"}, metadata, model)
    await asyncio.sleep(0.05)
    assert len(attempts) == before  # Pause: keine Zwischenstände
    await adapter.stream({"model": "m", "done": True, "eval_count": 3}, metadata, model)
    await asyncio.sleep(0.25)
    alive["value"] = True
    await asyncio.sleep(0.4)
    assert attempts[-2:] == ["completed", "completed"] and not adapter._outbox
    for number in range(MODULE.CONTEXT_LIMIT + 5):
        adapter._remember_context(str(number), 1.0)
    assert len(adapter._session_context) == MODULE.CONTEXT_LIMIT
    assert MODULE.number(float("inf")) is None and MODULE.number(10 ** 400) is None


if __name__ == "__main__":
    test_find_metrics()
    asyncio.run(exercise())
    asyncio.run(exercise_compaction_during_stream())
    asyncio.run(exercise_unreachable_collector())
    print("OK")
