import asyncio
import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable
import httpx

from .config import settings


class Priority(IntEnum):
    HIGH = 0    # Interactive user chat & Mind Map annotation
    NORMAL = 1  # Kanban task execution & planning
    LOW = 2     # Background reflection / learning


@dataclass(order=True)
class _QueuedRequest:
    priority: int
    seq: int
    payload: dict[str, Any] = field(compare=False)
    future: asyncio.Future[dict[str, Any]] = field(compare=False)
    on_token: Callable[[str], Awaitable[None]] | None = field(default=None, compare=False)


_queue: asyncio.PriorityQueue[_QueuedRequest] | None = None
_worker_task: asyncio.Task[None] | None = None
_seq_counter = 0
_in_flight = False
_COOLDOWN_SEC = 1.5


async def _stream_chat(
    client: httpx.AsyncClient,
    payload: dict[str, Any],
    on_token: Callable[[str], Awaitable[None]],
) -> dict[str, Any]:
    content_parts: list[str] = []
    tool_calls_map: dict[int, dict[str, Any]] = {}
    async with client.stream(
        "POST",
        f"{settings.llm_base_url}/chat/completions",
        json=payload,
    ) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except Exception:
                continue
            delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
            tok = delta.get("content")
            if tok:
                content_parts.append(tok)
                await on_token(tok)
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0))
                entry = tool_calls_map.setdefault(
                    idx, {"id": tc.get("id") or f"call_{idx}", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if tc.get("id"):
                    entry["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    entry["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    entry["function"]["arguments"] += fn["arguments"]

    msg: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
    if tool_calls_map:
        msg["tool_calls"] = [tool_calls_map[i] for i in sorted(tool_calls_map)]
    return {"choices": [{"message": msg}]}


async def _queue_worker() -> None:
    global _in_flight
    assert _queue is not None
    while True:
        item = await _queue.get()
        _in_flight = True
        try:
            async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
                if item.on_token is not None:
                    result = await _stream_chat(client, item.payload, item.on_token)
                else:
                    resp = await client.post(
                        f"{settings.llm_base_url}/chat/completions",
                        json=item.payload,
                    )
                    resp.raise_for_status()
                    result = resp.json()
                if not item.future.done():
                    item.future.set_result(result)
        except Exception as exc:
            if not item.future.done():
                item.future.set_exception(exc)
        finally:
            _in_flight = False
            _queue.task_done()
            await asyncio.sleep(_COOLDOWN_SEC)


def _ensure_worker() -> asyncio.PriorityQueue[_QueuedRequest]:
    global _queue, _worker_task
    if _queue is None:
        _queue = asyncio.PriorityQueue()
    if _worker_task is None or _worker_task.done():
        _worker_task = asyncio.create_task(_queue_worker())
    return _queue


def get_queue_stats() -> dict[str, Any]:
    return {
        "queued": _queue.qsize() if _queue else 0,
        "in_flight": _in_flight,
    }


async def chat_completion(
    messages: list[dict[str, Any]],
    temperature: float = 0.2,
    max_tokens: int = 2048,
    tools: list[dict[str, Any]] | None = None,
    priority: Priority = Priority.NORMAL,
    on_token: Callable[[str], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    global _seq_counter
    q = _ensure_worker()
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if on_token is not None:
        payload["stream"] = True

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    _seq_counter += 1
    await q.put(_QueuedRequest(priority=int(priority), seq=_seq_counter, payload=payload, future=fut, on_token=on_token))
    return await fut


async def llm_health() -> bool:
    base = settings.llm_base_url.removesuffix("/v1")
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{base}/health")
            return resp.status_code == 200
    except Exception:
        return False
