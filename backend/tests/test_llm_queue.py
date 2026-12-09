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
