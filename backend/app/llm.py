import asyncio
import contextvars
import json
import logging
import os
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable, Literal
import httpx

from .config import settings

logger = logging.getLogger(__name__)

LLMState = Literal["starting", "loading", "ready"]


class LLMNotReadyError(RuntimeError):
    """Raised when a bounded wait_timeout expires before the LLM becomes ready."""


class Priority(IntEnum):
    HIGH = 0    # Interactive user chat & Mind Map annotation
    NORMAL = 1  # Kanban task execution & planning
    LOW = 2     # Background reflection / learning


@dataclass
class ResolvedLLMTarget:
    base_url: str
    api_key: str
    model: str
    ctx_size: int
    is_local_default: bool = True
    provider_id: int | None = None
    provider_name: str | None = None


def _resolve_api_key(raw_key: str) -> str:
    key = (raw_key or "").strip()
    if key.startswith("$") and len(key) > 1:
        return os.environ.get(key[1:], "")
    return key


_override_provider_id: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_override_provider_id", default=None
)


def list_available_providers() -> list[tuple[int | str, str]]:
    """Return configured providers ordered by default first, then id ASC."""
    try:
        from .db import get_conn

        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id, name FROM llm_providers ORDER BY is_default DESC, id ASC"
            ).fetchall()
            if rows:
                return [(r["id"], r["name"]) for r in rows]
    except Exception:
        pass
    return [("default", "Default")]


def resolve_llm_target(route_key: str | None = None) -> ResolvedLLMTarget:
    """Resolve (base_url, api_key, model, ctx_size) for a route_key, falling back to default provider or settings."""
    try:
        from .db import get_conn

        with get_conn() as conn:
            override_id = _override_provider_id.get()
            if override_id is not None:
                prov = conn.execute(
                    "SELECT id, name, base_url, api_key, default_model, ctx_size FROM llm_providers WHERE id = ?",
                    (override_id,),
                ).fetchone()
                if prov:
                    base_url = prov["base_url"].rstrip("/")
                    return ResolvedLLMTarget(
                        base_url=base_url,
                        api_key=_resolve_api_key(prov["api_key"]),
                        model=prov["default_model"] or settings.llm_model,
                        ctx_size=prov["ctx_size"] or settings.llm_ctx_size,
                        is_local_default=(base_url == settings.llm_base_url.rstrip("/")),
                        provider_id=prov["id"],
                        provider_name=prov["name"],
                    )

            keys_to_try = [k for k in (route_key, "default") if k]
            for key in keys_to_try:
                row = conn.execute(
                    """
                    SELECT p.id AS provider_id, p.name AS provider_name,
                           p.base_url, p.api_key, p.ctx_size AS provider_ctx,
                           r.model_name, r.ctx_size AS route_ctx
                    FROM llm_routes r
                    JOIN llm_providers p ON p.id = r.provider_id
                    WHERE r.route_key = ?
                    """,
                    (key,),
                ).fetchone()
                if row:
                    base_url = row["base_url"].rstrip("/")
                    return ResolvedLLMTarget(
                        base_url=base_url,
                        api_key=_resolve_api_key(row["api_key"]),
                        model=row["model_name"],
                        ctx_size=row["route_ctx"] or row["provider_ctx"] or settings.llm_ctx_size,
                        is_local_default=(base_url == settings.llm_base_url.rstrip("/")),
                        provider_id=row["provider_id"],
                        provider_name=row["provider_name"],
                    )

            prov = conn.execute(
                "SELECT id, name, base_url, api_key, default_model, ctx_size FROM llm_providers ORDER BY is_default DESC, id ASC LIMIT 1"
            ).fetchone()
            if prov:
                base_url = prov["base_url"].rstrip("/")
                return ResolvedLLMTarget(
                    base_url=base_url,
                    api_key=_resolve_api_key(prov["api_key"]),
                    model=prov["default_model"] or settings.llm_model,
                    ctx_size=prov["ctx_size"] or settings.llm_ctx_size,
                    is_local_default=(base_url == settings.llm_base_url.rstrip("/")),
                    provider_id=prov["id"],
                    provider_name=prov["name"],
                )
    except Exception:
        pass

    return ResolvedLLMTarget(
        base_url=settings.llm_base_url.rstrip("/"),
        api_key="",
        model=settings.llm_model,
        ctx_size=settings.llm_ctx_size,
        is_local_default=True,
        provider_id=None,
        provider_name=None,
    )


@dataclass(order=True)
class _QueuedRequest:
    priority: int
    seq: int
    payload: dict[str, Any] = field(compare=False)
    future: asyncio.Future[dict[str, Any]] = field(compare=False)
    on_token: Callable[[str], Awaitable[None]] | None = field(default=None, compare=False)
    wait_timeout: float | None = field(default=None, compare=False)
    base_url: str = field(default="", compare=False)
    api_key: str = field(default="", compare=False)
    is_local_default: bool = field(default=True, compare=False)


_queue: asyncio.PriorityQueue[_QueuedRequest] | None = None
_worker_task: asyncio.Task[None] | None = None
_seq_counter = 0
_in_flight = False
_COOLDOWN_SEC = 1.5

_llm_state: LLMState = "starting"
_ready_event: asyncio.Event | None = None
_ready_event_loop: asyncio.AbstractEventLoop | None = None


def _get_ready_event() -> asyncio.Event:
    global _ready_event, _ready_event_loop
    loop = asyncio.get_running_loop()
    if _ready_event is None or _ready_event_loop is not loop:
        _ready_event = asyncio.Event()
        _ready_event_loop = loop
        if _llm_state == "ready":
            _ready_event.set()
    return _ready_event


def is_llm_ready() -> bool:
    return _llm_state == "ready"


def get_llm_status() -> dict[str, Any]:
    return {
        "state": _llm_state,
        "connected": _llm_state == "ready",
        "model": settings.llm_model,
    }


def reset_llm_state(state: LLMState = "starting") -> None:
    """Reset in-memory LLM readiness and queue state (primarily for tests)."""
    global _llm_state, _ready_event, _ready_event_loop, _queue, _worker_task, _in_flight, _seq_counter
    _llm_state = state
    _ready_event = None
    _ready_event_loop = None
    _queue = None
    if _worker_task is not None and not _worker_task.done():
        _worker_task.cancel()
    _worker_task = None
    _in_flight = False
    _seq_counter = 0


async def _set_llm_state(new_state: LLMState) -> None:
    global _llm_state
    prev = _llm_state
    _llm_state = new_state
    try:
        ev = _get_ready_event()
        if new_state == "ready":
            ev.set()
        else:
            ev.clear()
    except RuntimeError:
        pass
    if prev != new_state:
        logger.info("LLM readiness state changed: %s -> %s", prev, new_state)
        from .agent import emit
        await emit({"type": "llm_status", "data": get_llm_status()})
        await emit({"type": "queue_updated", "data": {}})


def is_llm_not_ready_error(exc: BaseException) -> LLMState | None:
    """Return the non-ready LLMState if exc indicates llama-cpp is starting/loading, else None."""
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "starting"
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 503:
        return "loading"
    return None


async def probe_llm_status() -> LLMState:
    """Probe llama-cpp /health (falling back to /v1/models on 404) and update readiness state."""
    base = settings.llm_base_url.rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    new_state: LLMState = "starting"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{root}/health")
            if resp.status_code == 200:
                new_state = "ready"
            elif resp.status_code == 503:
                new_state = "loading"
            elif resp.status_code == 404:
                models_resp = await client.get(f"{base}/models")
                if models_resp.status_code == 200:
                    new_state = "ready"
                elif models_resp.status_code == 503:
                    new_state = "loading"
                else:
                    new_state = "starting"
            else:
                new_state = "starting"
    except Exception:
        new_state = "starting"
    await _set_llm_state(new_state)
    return new_state


async def wait_for_llm_ready(
    timeout: float | None = None,
    *,
    probe_first: bool = False,
    delay_first: bool = False,
) -> bool:
    """
    Wait until the LLM state becomes 'ready'.
    If timeout is None, waits indefinitely. Returns False only if timeout expires before ready.
    """
    if _llm_state == "ready" and not probe_first:
        return True
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    should_probe = not delay_first
    while True:
        if _llm_state == "ready" and not probe_first:
            return True
        probe_first = False
        if should_probe:
            state = await probe_llm_status()
            if state == "ready":
                return True
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            sleep_for = min(settings.llm_health_poll_interval, remaining)
        else:
            sleep_for = settings.llm_health_poll_interval
        ev = _get_ready_event()
        try:
            await asyncio.wait_for(ev.wait(), timeout=sleep_for)
            if _llm_state == "ready":
                return True
        except asyncio.TimeoutError:
            should_probe = True


async def llm_health_monitor_loop() -> None:
    """Continuously monitor llama-cpp readiness and broadcast state changes over WebSocket."""
    # Yield briefly so FastAPI/Uvicorn finishes lifespan startup immediately.
    await asyncio.sleep(0.2)
    while True:
        try:
            state = await probe_llm_status()
        except asyncio.CancelledError:
            raise
        except Exception:
            state = _llm_state
        interval = (
            settings.llm_health_ready_poll_interval
            if state == "ready"
            else settings.llm_health_poll_interval
        )
        await asyncio.sleep(interval)


async def _stream_chat(
    client: httpx.AsyncClient,
    payload: dict[str, Any],
    on_token: Callable[[str], Awaitable[None]] | None = None,
    base_url: str = "",
    api_key: str = "",
) -> dict[str, Any]:
    content_parts: list[str] = []
    tool_calls_map: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    url = f"{(base_url or settings.llm_base_url).rstrip('/')}/chat/completions"
    stream_kwargs: dict[str, Any] = {"json": payload}
    if api_key:
        stream_kwargs["headers"] = {"Authorization": f"Bearer {api_key}"}
    async with client.stream(
        "POST",
        url,
        **stream_kwargs,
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
            choice = (chunk.get("choices") or [{}])[0]
            if choice.get("finish_reason") is not None:
                finish_reason = choice["finish_reason"]
            tok = delta.get("content")
            if tok:
                content_parts.append(tok)
                if on_token is not None:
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
    msg["finish_reason"] = finish_reason
    if tool_calls_map:
        msg["tool_calls"] = [tool_calls_map[i] for i in sorted(tool_calls_map)]
    return {"choices": [{"message": msg}]}


async def _queue_worker() -> None:
    global _in_flight
    assert _queue is not None
    while True:
        item = await _queue.get()
        if item.future.done():
            _queue.task_done()
            continue
        deadline = (time.monotonic() + item.wait_timeout) if item.wait_timeout is not None else None
        sent_request = False
        try:
            while True:
                if item.is_local_default and not is_llm_ready():
                    remaining = (deadline - time.monotonic()) if deadline is not None else None
                    if remaining is not None and remaining <= 0:
                        raise LLMNotReadyError(
                            f"LLM is still {_llm_state}; timed out waiting for it to become ready."
                        )
                    ready = await wait_for_llm_ready(timeout=remaining)
                    if not ready:
                        raise LLMNotReadyError(
                            f"LLM is still {_llm_state}; timed out waiting for it to become ready."
                        )

                _in_flight = True
                try:
                    async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
                        result = await _stream_chat(
                            client,
                            item.payload,
                            item.on_token,
                            base_url=item.base_url,
                            api_key=item.api_key,
                        )
                    sent_request = True
                    if not item.future.done():
                        item.future.set_result(result)
                    break
                except Exception as exc:
                    _in_flight = False
                    not_ready_state = is_llm_not_ready_error(exc)
                    if not_ready_state is None:
                        raise
                    await _set_llm_state(not_ready_state)
                    remaining = (deadline - time.monotonic()) if deadline is not None else None
                    if remaining is not None and remaining <= 0:
                        raise LLMNotReadyError(
                            f"LLM is still {not_ready_state}; timed out waiting for it to become ready."
                        ) from exc
                    logger.info(
                        "LLM not ready (%s) during request; waiting for LLM to become ready...",
                        not_ready_state,
                    )
                    ready = await wait_for_llm_ready(timeout=remaining, delay_first=True)
                    if not ready:
                        raise LLMNotReadyError(
                            f"LLM is still {_llm_state}; timed out waiting for it to become ready."
                        ) from exc
        except Exception as exc:
            if not item.future.done():
                item.future.set_exception(exc)
        finally:
            _in_flight = False
            _queue.task_done()
            if sent_request and _COOLDOWN_SEC > 0:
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
        "state": _llm_state,
        "connected": _llm_state == "ready",
    }


def _msg_char_len(msg: dict[str, Any]) -> int:
    total = len(str(msg.get("content") or ""))
    if msg.get("tool_calls"):
        total += len(json.dumps(msg["tool_calls"]))
    return total


def compact_messages_for_ctx(
    messages: list[dict[str, Any]],
    max_tokens: int,
    has_tools: bool = False,
    ctx_size: int | None = None,
) -> list[dict[str, Any]]:
    """
    Keep input messages safely within ctx_size (default settings.llm_ctx_size).
    Returns messages untouched when already under budget so llama.cpp KV cache stays intact.
    """
    effective_ctx = ctx_size or settings.llm_ctx_size
    tool_overhead = 1100 if has_tools else 256
    input_token_budget = max(1024, effective_ctx - max_tokens - tool_overhead)
    # Code tokenizes densely (~2.8 chars/token); stay conservatively below the hard ctx limit.
    char_budget = int(input_token_budget * 2.8)

    total_chars = sum(_msg_char_len(m) for m in messages)
    if total_chars <= char_budget:
        return messages

    compacted = [dict(m) for m in messages]

    # Step 1: Compact oldest tool outputs first while keeping the 2 most recent tool results full
    tool_indices = [i for i, m in enumerate(compacted) if m.get("role") == "tool"]
    for idx in tool_indices[:-2]:
        if total_chars <= char_budget:
            break
        old = str(compacted[idx].get("content") or "")
        if len(old) > 280:
            short = old[:240].rstrip() + "\n...(earlier tool output compacted to fit context)"
            total_chars -= len(old) - len(short)
            compacted[idx]["content"] = short

    # Step 2: If still over budget, compact older mid-conversation turns (preserve system & last 2)
    if total_chars > char_budget and len(compacted) > 3:
        start_idx = 1 if compacted[0].get("role") == "system" else 0
        for idx in range(start_idx, len(compacted) - 2):
            if total_chars <= char_budget:
                break
            old = str(compacted[idx].get("content") or "")
            if len(old) > 400:
                short = old[:320].rstrip() + "\n...(compacted to fit context)"
                total_chars -= len(old) - len(short)
                compacted[idx]["content"] = short

    return compacted


async def _dispatch_chat_completion(
    target: ResolvedLLMTarget,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    tools: list[dict[str, Any]] | None,
    priority: Priority,
    on_token: Callable[[str], Awaitable[None]] | None,
    wait_timeout: float | None,
) -> dict[str, Any]:
    global _seq_counter
    remaining_wait = wait_timeout
    if target.is_local_default and wait_timeout is not None and not is_llm_ready():
        start_mono = time.monotonic()
        ready = await wait_for_llm_ready(timeout=wait_timeout)
        if not ready:
            raise LLMNotReadyError(
                f"LLM is still {_llm_state}; timed out waiting for it to become ready."
            )
        remaining_wait = max(0.0, wait_timeout - (time.monotonic() - start_mono))

    q = _ensure_worker()
    safe_messages = compact_messages_for_ctx(
        messages,
        max_tokens=max_tokens,
        has_tools=bool(tools),
        ctx_size=target.ctx_size,
    )
    payload: dict[str, Any] = {
        "model": target.model,
        "messages": safe_messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    payload["stream"] = True

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    _seq_counter += 1
    await q.put(
        _QueuedRequest(
            priority=int(priority),
            seq=_seq_counter,
            payload=payload,
            future=fut,
            on_token=on_token,
            wait_timeout=remaining_wait,
            base_url=target.base_url,
            api_key=target.api_key,
            is_local_default=target.is_local_default,
        )
    )
    return await fut


def _is_fallback_eligible_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.RequestError, LLMNotReadyError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return False


async def chat_completion(
    messages: list[dict[str, Any]],
    temperature: float = 0.2,
    max_tokens: int = 2560,
    tools: list[dict[str, Any]] | None = None,
    priority: Priority = Priority.NORMAL,
    on_token: Callable[[str], Awaitable[None]] | None = None,
    wait_timeout: float | None = None,
    route_key: str | None = None,
) -> dict[str, Any]:
    target = resolve_llm_target(route_key)
    try:
        return await _dispatch_chat_completion(
            target,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            priority=priority,
            on_token=on_token,
            wait_timeout=wait_timeout,
        )
    except Exception as exc:
        if not _is_fallback_eligible_error(exc):
            raise
        default_target = resolve_llm_target("default")
        if (default_target.provider_id, default_target.base_url, default_target.model) == (
            target.provider_id,
            target.base_url,
            target.model,
        ):
            raise
        logger.warning(
            "LLM provider %s (route=%s) failed (%s); falling back to default provider %s",
            target.provider_name or target.base_url,
            route_key or "default",
            exc,
            default_target.provider_name or default_target.base_url,
        )
        return await _dispatch_chat_completion(
            default_target,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            priority=priority,
            on_token=on_token,
            wait_timeout=wait_timeout,
        )


async def llm_health() -> bool:
    return (await probe_llm_status()) == "ready"
