import asyncio
import pytest

from app import llm


@pytest.mark.asyncio
async def test_priority_queue_orders_high_before_low(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(llm, "_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(llm, "_queue", None)
    monkeypatch.setattr(llm, "_worker_task", None)

    class FakeResp:
        def __init__(self, label: str) -> None:
            self._label = label

        def raise_for_status(self) -> None:
            pass

        async def aiter_lines(self):
            import json as _json
            yield f"data: {_json.dumps({'choices': [{'delta': {'content': self._label}}]})}"
            yield "data: [DONE]"

    class FakeStreamCtx:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            return self._resp

        async def __aexit__(self, *args):
            pass

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, method: str, url: str, json: dict):
            label = json["messages"][0]["content"]
            order.append(label)
            return FakeStreamCtx(FakeResp(label))

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)

    t_low = asyncio.create_task(llm.chat_completion([{"role": "user", "content": "low"}], priority=llm.Priority.LOW))
    t_norm = asyncio.create_task(llm.chat_completion([{"role": "user", "content": "normal"}], priority=llm.Priority.NORMAL))
    t_high = asyncio.create_task(llm.chat_completion([{"role": "user", "content": "high"}], priority=llm.Priority.HIGH))

    await asyncio.gather(t_low, t_norm, t_high)
    # First item may start immediately; remaining queued items must respect HIGH > NORMAL > LOW
    assert order.index("high") < order.index("low") or order[0] == "high"


def test_compact_messages_for_16k_ctx() -> None:
    # Under budget: returned untouched (preserves KV cache)
    small = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        {"role": "tool", "content": "x" * 1000},
    ]
    assert llm.compact_messages_for_ctx(small, max_tokens=2560, has_tools=True) is small

    # Over 16K char budget (~35.6K chars): compacts oldest tool outputs just enough to fit,
    # keeping system prompt and the 2 most recent tool outputs intact
    big_tool = "line\n" * 4000  # 20,000 chars each
    large = [
        {"role": "system", "content": "keep-system"},
        {"role": "user", "content": "do task"},
        {"role": "tool", "tool_call_id": "t1", "content": "FIRST-" + big_tool},
        {"role": "tool", "tool_call_id": "t2", "content": "SECOND-" + big_tool},
        {"role": "tool", "tool_call_id": "t3", "content": "THIRD-" + big_tool},
        {"role": "tool", "tool_call_id": "t4", "content": "FOURTH-recent"},
    ]
    compacted = llm.compact_messages_for_ctx(large, max_tokens=2560, has_tools=True)
    assert compacted[0]["content"] == "keep-system"
    assert "earlier tool output compacted" in compacted[2]["content"]
    assert "earlier tool output compacted" in compacted[3]["content"]
    assert compacted[4]["content"].startswith("THIRD-")
    assert len(compacted[4]["content"]) > 20000
    assert compacted[5]["content"] == "FOURTH-recent"
    # Originals not mutated
    assert len(large[2]["content"]) > 20000


@pytest.mark.asyncio
async def test_probe_llm_status_tracks_starting_loading_ready_and_models_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import agent
    import httpx

    llm.reset_llm_state("starting")
    events: list[dict] = []

    async def listener(ev: dict) -> None:
        events.append(ev)

    agent.register_listener(listener)

    responses: list[object] = [
        httpx.ConnectError("Connection refused"),
        httpx.Response(503, json={"error": {"message": "Loading model"}}),
        httpx.Response(200, json={"status": "ok"}),
        httpx.Response(404),
        httpx.Response(200, json={"data": []}),
    ]

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url: str):
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)

    try:
        assert await llm.probe_llm_status() == "starting"
        assert await llm.probe_llm_status() == "loading"
        assert await llm.probe_llm_status() == "ready"
        # Reset to loading to verify /health 404 -> /v1/models 200 fallback
        await llm._set_llm_state("loading")
        assert await llm.probe_llm_status() == "ready"
    finally:
        agent.unregister_listener(listener)

    llm_events = [e["data"] for e in events if e["type"] == "llm_status"]
    assert [e["state"] for e in llm_events] == ["loading", "ready", "loading", "ready"]
    assert llm_events[-1]["connected"] is True


@pytest.mark.asyncio
async def test_chat_completion_waits_and_retries_on_connect_error_and_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from app.config import settings

    llm.reset_llm_state("starting")
    monkeypatch.setattr(llm, "_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(settings, "llm_health_poll_interval", 0.01)

    health_outcomes: list[object] = [
        httpx.ConnectError("Connection refused"),
        httpx.Response(503, json={"error": {"message": "Loading model"}}),
        httpx.Response(200, json={"status": "ok"}),
        httpx.Response(200, json={"status": "ok"}),
    ]
    post_calls = 0

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url: str):
            nxt = health_outcomes.pop(0) if health_outcomes else httpx.Response(200)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        def stream(self, method: str, url: str, json: dict):
            nonlocal post_calls
            post_calls += 1
            req = httpx.Request("POST", url)
            call_num = post_calls

            class _StreamResp:
                def raise_for_status(self) -> None:
                    if call_num == 1:
                        resp = httpx.Response(503, request=req, json={"error": {"message": "Loading model"}})
                        resp.raise_for_status()

                async def aiter_lines(self):
                    import json as _json
                    yield f"data: {_json.dumps({'choices': [{'delta': {'content': 'hello after warmup'}}]})}"
                    yield "data: [DONE]"

            class _StreamCtx:
                async def __aenter__(self):
                    return _StreamResp()

                async def __aexit__(self, *args):
                    pass

            return _StreamCtx()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)

    res = await llm.chat_completion([{"role": "user", "content": "hi"}])
    assert res["choices"][0]["message"]["content"] == "hello after warmup"
    assert post_calls == 2
    assert llm.is_llm_ready() is True


@pytest.mark.asyncio
async def test_chat_completion_fails_fast_on_real_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    llm.reset_llm_state("ready")
    monkeypatch.setattr(llm, "_COOLDOWN_SEC", 0.0)
    post_calls = 0

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, method: str, url: str, json: dict):
            nonlocal post_calls
            post_calls += 1
            req = httpx.Request("POST", url)

            class _StreamResp:
                def raise_for_status(self) -> None:
                    httpx.Response(500, request=req, text="Internal Server Error").raise_for_status()

                async def aiter_lines(self):
                    if False:
                        yield ""

            class _StreamCtx:
                async def __aenter__(self):
                    return _StreamResp()

                async def __aexit__(self, *args):
                    pass

            return _StreamCtx()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)

    with pytest.raises(httpx.HTTPStatusError):
        await llm.chat_completion([{"role": "user", "content": "boom"}])

    assert post_calls == 1
    assert llm.is_llm_ready() is True


@pytest.mark.asyncio
async def test_bounded_wait_timeout_raises_llm_not_ready_and_mindmap_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app

    llm.reset_llm_state("loading")
    monkeypatch.setattr(settings, "llm_health_poll_interval", 0.01)
    monkeypatch.setattr(settings, "llm_sync_wait_timeout", 0.05)

    class AlwaysLoadingClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url: str):
            return httpx.Response(503, json={"error": {"message": "Loading model"}})

    monkeypatch.setattr(llm.httpx, "AsyncClient", AlwaysLoadingClient)

    with pytest.raises(llm.LLMNotReadyError):
        await llm.chat_completion([{"role": "user", "content": "annotate"}], wait_timeout=0.04)

    client = TestClient(app)
    resp = client.post("/api/projects/1/mindmap/annotate", json={"path": ".", "symbols": []})
    assert resp.status_code == 503
    assert "loading the model" in resp.json()["detail"].lower()
