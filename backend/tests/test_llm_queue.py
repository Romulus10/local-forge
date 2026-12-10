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

        def json(self) -> dict:
            return {"choices": [{"message": {"content": self._label}}]}

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url: str, json: dict):
            label = json["messages"][0]["content"]
            order.append(label)
            await asyncio.sleep(0.01)
            return FakeResp(label)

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
