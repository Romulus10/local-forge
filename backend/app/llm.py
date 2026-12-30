import asyncio
import contextvars
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable, Literal, Sequence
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
    ctx_explicit: bool = True
    max_concurrency: int = 1


def is_local_url(base_url: str) -> bool:
    """Return True if base_url points to a local inference endpoint."""
    from urllib.parse import urlparse

    normalized = (base_url or "").strip().rstrip("/")
    if not normalized:
        return True
    if normalized == settings.llm_base_url.rstrip("/"):
        return True
    parsed = urlparse(normalized if "://" in normalized else f"http://{normalized}")
    host = (parsed.hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal", "llama-cpp", "ollama"}


def extract_message_content(resp: dict[str, Any] | None) -> str:
    """Extract assistant message text from an OpenAI-style or flat response dict."""
    if not isinstance(resp, dict):
        return ""
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"]
    content = resp.get("content")
    return content if isinstance(content, str) else ""


def strip_thinking(text: str) -> str:
    """Remove Qwen/reasoning <think>...</think> blocks, unclosed trailing blocks, and stray </think> tags."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    if "<think>" in cleaned:
        cleaned = cleaned.split("<think>", 1)[0]
    cleaned = cleaned.replace("</think>", "")
    return cleaned.strip()


def extract_reasoning_content(resp: dict[str, Any] | None) -> str:
    """Extract assistant reasoning text from an OpenAI-style or flat response dict."""
    if not isinstance(resp, dict):
        return ""
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict):
                for key in ("reasoning_content", "reasoning"):
                    val = msg.get(key)
                    if isinstance(val, str):
                        return val
    for key in ("reasoning_content", "reasoning"):
        val = resp.get(key)
        if isinstance(val, str):
            return val
    return ""


def extract_finish_reason(resp: dict[str, Any] | None) -> str | None:
    """Extract finish_reason from an OpenAI-style response dict if present."""
    if not isinstance(resp, dict):
        return None
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            val = first.get("finish_reason")
            if isinstance(val, str):
                return val
            msg = first.get("message")
            if isinstance(msg, dict):
                val = msg.get("finish_reason")
                if isinstance(val, str):
                    return val
    return None


def extract_json_value(
    text: str,
    *,
    expected_type: type[dict[str, Any]] | type[list[Any]] = dict,
    required_keys: Sequence[str] | None = None,
    validator: Callable[[Any], bool] | None = None,
) -> Any:
    """Extract the last valid JSON dict or list matching constraints after stripping thinking tags."""
    cleaned = strip_thinking(text)
    if not cleaned:
        raise ValueError("empty response after stripping thinking")

    def _matches(val: Any) -> bool:
        if not isinstance(val, expected_type):
            return False
        if expected_type is dict and required_keys:
            if not all(k in val for k in required_keys):
                return False
        if validator is not None and not validator(val):
            return False
        return True

    open_char = "{" if expected_type is dict else "["
    decoder = json.JSONDecoder()

    def _scan_candidates(src: str) -> list[Any]:
        matches: list[Any] = []
        pos = 0
        while True:
            idx = src.find(open_char, pos)
            if idx == -1:
                break
            try:
                val, end = decoder.raw_decode(src, idx)
            except json.JSONDecodeError:
                pos = idx + 1
                continue
            if _matches(val):
                matches.append(val)
                pos = end
            else:
                pos = idx + 1
        return matches

    fenced_candidates: list[Any] = []
    for block_match in re.finditer(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.S | re.I):
        block = block_match.group(1).strip()
        if not block:
            continue
        direct_matched = False
        try:
            direct = json.loads(block)
            if _matches(direct):
                fenced_candidates.append(direct)
                direct_matched = True
        except json.JSONDecodeError:
            pass
        if not direct_matched:
            fenced_candidates.extend(_scan_candidates(block))

    if fenced_candidates:
        return fenced_candidates[-1]

    candidates = _scan_candidates(cleaned)
    if candidates:
        return candidates[-1]

    preview = " ".join(cleaned[:160].split())
    raise ValueError(f"no valid JSON {expected_type.__name__} found (preview={preview!r})")


def default_max_concurrency_for_url(base_url: str) -> int:
    """Default max_concurrency: 1 for local endpoints, 4 for remote/cloud."""
    return 1 if is_local_url(base_url) else 4


@dataclass(frozen=True)
class ContextBudget:
    ctx_size: int
    tool_output_chars: int
    history_limit: int
    repomap_max_chars: int
    memory_max_chars: int
    brief_max_chars: int


def compute_context_budget(ctx_size: int | None = None) -> ContextBudget:
    """Scale context budgets proportionally to ctx_size (16384 baseline)."""
    effective_ctx = max(2048, ctx_size or settings.llm_ctx_size)
    scale = effective_ctx / 16384.0
    return ContextBudget(
        ctx_size=effective_ctx,
        tool_output_chars=max(1800, min(32000, int(3600 * scale))),
        history_limit=max(6, min(60, int(12 * scale))),
        repomap_max_chars=max(2500, min(24000, int(5500 * scale))),
        memory_max_chars=max(1200, min(16000, int(2400 * scale))),
        brief_max_chars=max(800, min(8000, int(1600 * scale))),
    )


_probed_ctx_cache: dict[tuple[str, str], int] = {}
_probed_ctx_miss_until: dict[tuple[str, str], float] = {}
_PROBED_CTX_MISS_TTL_SEC = 60.0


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


def get_provider_concurrency_map() -> dict[int | str, int]:
    """Return configured max_concurrency per provider id, plus 'default': 1."""
    limits: dict[int | str, int] = {"default": 1}
    try:
        from .db import get_conn

        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id, base_url, max_concurrency FROM llm_providers"
            ).fetchall()
            for row in rows:
                max_conc = int(row["max_concurrency"] or 0) or default_max_concurrency_for_url(row["base_url"])
                limits[row["id"]] = max(1, max_conc)
    except Exception:
        return {"default": 1}
    return limits


def resolve_llm_target(route_key: str | None = None) -> ResolvedLLMTarget:
    """Resolve (base_url, api_key, model, ctx_size) for a route_key, falling back to default provider or settings."""
    try:
        from .db import get_conn

        with get_conn() as conn:
            override_id = _override_provider_id.get()
            if override_id is not None:
                prov = conn.execute(
                    "SELECT id, name, base_url, api_key, default_model, ctx_size, max_concurrency FROM llm_providers WHERE id = ?",
                    (override_id,),
                ).fetchone()
                if prov:
                    base_url = prov["base_url"].rstrip("/")
                    model = prov["default_model"] or settings.llm_model
                    raw_ctx = prov["ctx_size"]
                    ctx_val = raw_ctx or _probed_ctx_cache.get((base_url, model)) or settings.llm_ctx_size
                    max_conc = int(prov["max_concurrency"] or 0) or default_max_concurrency_for_url(base_url)
                    return ResolvedLLMTarget(
                        base_url=base_url,
                        api_key=_resolve_api_key(prov["api_key"]),
                        model=model,
                        ctx_size=ctx_val,
                        is_local_default=(base_url == settings.llm_base_url.rstrip("/")),
                        provider_id=prov["id"],
                        provider_name=prov["name"],
                        ctx_explicit=bool(raw_ctx),
                        max_concurrency=max(1, max_conc),
                    )

            keys_to_try = [k for k in (route_key, "default") if k]
            for key in keys_to_try:
                row = conn.execute(
                    """
                    SELECT p.id AS provider_id, p.name AS provider_name,
                           p.base_url, p.api_key, p.ctx_size AS provider_ctx,
                           p.max_concurrency AS provider_max_concurrency,
                           r.model_name, r.ctx_size AS route_ctx
                    FROM llm_routes r
                    JOIN llm_providers p ON p.id = r.provider_id
                    WHERE r.route_key = ?
                    """,
                    (key,),
                ).fetchone()
                if row:
                    base_url = row["base_url"].rstrip("/")
                    model = row["model_name"]
                    raw_ctx = row["route_ctx"] or row["provider_ctx"]
                    ctx_val = raw_ctx or _probed_ctx_cache.get((base_url, model)) or settings.llm_ctx_size
                    max_conc = int(row["provider_max_concurrency"] or 0) or default_max_concurrency_for_url(base_url)
                    return ResolvedLLMTarget(
                        base_url=base_url,
                        api_key=_resolve_api_key(row["api_key"]),
                        model=model,
                        ctx_size=ctx_val,
                        is_local_default=(base_url == settings.llm_base_url.rstrip("/")),
                        provider_id=row["provider_id"],
                        provider_name=row["provider_name"],
                        ctx_explicit=bool(raw_ctx),
                        max_concurrency=max(1, max_conc),
                    )

            prov = conn.execute(
                "SELECT id, name, base_url, api_key, default_model, ctx_size, max_concurrency FROM llm_providers ORDER BY is_default DESC, id ASC LIMIT 1"
            ).fetchone()
            if prov:
                base_url = prov["base_url"].rstrip("/")
                model = prov["default_model"] or settings.llm_model
                raw_ctx = prov["ctx_size"]
                ctx_val = raw_ctx or _probed_ctx_cache.get((base_url, model)) or settings.llm_ctx_size
                max_conc = int(prov["max_concurrency"] or 0) or default_max_concurrency_for_url(base_url)
                return ResolvedLLMTarget(
                    base_url=base_url,
                    api_key=_resolve_api_key(prov["api_key"]),
                    model=model,
                    ctx_size=ctx_val,
                    is_local_default=(base_url == settings.llm_base_url.rstrip("/")),
                    provider_id=prov["id"],
                    provider_name=prov["name"],
                    ctx_explicit=bool(raw_ctx),
                    max_concurrency=max(1, max_conc),
                )
    except Exception:
        pass

    base_url = settings.llm_base_url.rstrip("/")
    model = settings.llm_model
    return ResolvedLLMTarget(
        base_url=base_url,
        api_key="",
        model=model,
        ctx_size=_probed_ctx_cache.get((base_url, model)) or settings.llm_ctx_size,
        is_local_default=True,
        provider_id=None,
        provider_name=None,
        ctx_explicit=False,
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


@dataclass
class _ProviderQueueState:
    queue: asyncio.PriorityQueue[_QueuedRequest]
    workers: list[asyncio.Task[None]] = field(default_factory=list)
    in_flight: int = 0
    max_concurrency: int = 1
    loop: asyncio.AbstractEventLoop | None = None


_provider_queues: dict[str, _ProviderQueueState] = {}
_seq_counter = 0
_COOLDOWN_SEC = 0.0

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
    global _llm_state, _ready_event, _ready_event_loop, _seq_counter
    _llm_state = state
    _ready_event = None
    _ready_event_loop = None
    for q_state in _provider_queues.values():
        for task in q_state.workers:
            if not task.done():
                task.cancel()
    _provider_queues.clear()
    _probed_ctx_cache.clear()
    _probed_ctx_miss_until.clear()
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


async def probe_ctx_size(base_url: str, api_key: str = "", model: str = "") -> int | None:
    """Auto-probe /props (llama.cpp) or /v1/models (vLLM/LM Studio/etc.) for context size."""
    base = base_url.rstrip("/")
    cache_key = (base, model)
    if cache_key in _probed_ctx_cache:
        return _probed_ctx_cache[cache_key]
    if _probed_ctx_miss_until.get(cache_key, 0.0) > time.monotonic():
        return None

    root = base[:-3] if base.endswith("/v1") else base
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    probed: int | None = None

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=0.5)) as client:
            # 1. Try llama.cpp /props
            try:
                resp = await client.get(f"{root}/props", headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    n_ctx = (
                        data.get("default_generation_settings", {}).get("n_ctx")
                        or data.get("n_ctx")
                    )
                    if isinstance(n_ctx, int) and n_ctx >= 1024:
                        probed = n_ctx
            except Exception:
                pass

            # 2. Fallback to /v1/models (or {base}/models)
            if probed is None:
                models_url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
                try:
                    resp = await client.get(models_url, headers=headers)
                    if resp.status_code == 200:
                        items = resp.json().get("data") or []
                        matched = None
                        if model:
                            matched = next((m for m in items if m.get("id") == model), None)
                        if matched is None and items:
                            matched = items[0]
                        if isinstance(matched, dict):
                            for candidate in (
                                matched.get("max_model_len"),
                                matched.get("context_length"),
                                matched.get("ctx_size"),
                                (matched.get("meta") or {}).get("n_ctx_train"),
                            ):
                                if isinstance(candidate, int) and candidate >= 1024:
                                    probed = candidate
                                    break
                except Exception:
                    pass
    except Exception:
        pass

    if probed is not None:
        _probed_ctx_cache[cache_key] = probed
        _probed_ctx_miss_until.pop(cache_key, None)
    else:
        _probed_ctx_miss_until[cache_key] = time.monotonic() + _PROBED_CTX_MISS_TTL_SEC
    return probed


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
    reasoning_parts: list[str] = []
    tool_calls_map: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    seen_sse_data = False
    non_sse_lines: list[str] = []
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
                if not seen_sse_data:
                    stripped = line.strip()
                    if stripped and not stripped.startswith((":", "event:", "id:", "retry:")):
                        non_sse_lines.append(stripped)
                continue
            seen_sse_data = True
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except Exception:
                continue
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            if choice.get("finish_reason") is not None:
                finish_reason = choice["finish_reason"]
            tok = delta.get("content")
            if tok:
                content_parts.append(tok)
                if on_token is not None:
                    await on_token(tok)
            rtok = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(rtok, str) and rtok:
                reasoning_parts.append(rtok)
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

    if not seen_sse_data and non_sse_lines:
        try:
            payload_json = json.loads("\n".join(non_sse_lines))
        except Exception:
            payload_json = None
        if isinstance(payload_json, dict) and isinstance(payload_json.get("choices"), list) and payload_json["choices"]:
            first = payload_json["choices"][0]
            if isinstance(first, dict):
                raw_msg = first.get("message") or {}
                if isinstance(raw_msg, dict):
                    raw_content = raw_msg.get("content")
                    if isinstance(raw_content, str) and raw_content:
                        content_parts.append(raw_content)
                        if on_token is not None:
                            await on_token(raw_content)
                    raw_reasoning = raw_msg.get("reasoning_content") or raw_msg.get("reasoning")
                    if isinstance(raw_reasoning, str) and raw_reasoning:
                        reasoning_parts.append(raw_reasoning)
                    raw_tcs = raw_msg.get("tool_calls")
                    if isinstance(raw_tcs, list):
                        for i, tc in enumerate(raw_tcs):
                            if isinstance(tc, dict):
                                fn = tc.get("function") or {}
                                raw_args = fn.get("arguments")
                                args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {})
                                tool_calls_map[i] = {
                                    "id": tc.get("id") or f"call_{i}",
                                    "type": tc.get("type") or "function",
                                    "function": {
                                        "name": str(fn.get("name") or ""),
                                        "arguments": args_str,
                                    },
                                }
                    finish_reason = first.get("finish_reason") or raw_msg.get("finish_reason")
                else:
                    finish_reason = first.get("finish_reason")

    msg: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
    msg["finish_reason"] = finish_reason
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls_map:
        msg["tool_calls"] = [tool_calls_map[i] for i in sorted(tool_calls_map)]
    return {"choices": [{"message": msg, "finish_reason": finish_reason}]}


async def _provider_queue_worker(provider_key: str, state: _ProviderQueueState) -> None:
    while True:
        item = await state.queue.get()
        if item.future.done():
            state.queue.task_done()
            continue
        deadline = (time.monotonic() + item.wait_timeout) if item.wait_timeout is not None else None
        sent_request = False
        in_flight_counted = False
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

                state.in_flight += 1
                in_flight_counted = True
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
                    state.in_flight = max(0, state.in_flight - 1)
                    in_flight_counted = False
                    not_ready_state = is_llm_not_ready_error(exc) if item.is_local_default else None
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
            if in_flight_counted:
                state.in_flight = max(0, state.in_flight - 1)
            state.queue.task_done()
            if sent_request and _COOLDOWN_SEC > 0:
                await asyncio.sleep(_COOLDOWN_SEC)


def _provider_queue_key(target: ResolvedLLMTarget) -> str:
    if target.provider_id is not None:
        return f"provider:{target.provider_id}"
    return f"url:{target.base_url}"


def _ensure_provider_workers(provider_key: str, max_concurrency: int) -> _ProviderQueueState:
    concurrency = max(1, max_concurrency)
    loop = asyncio.get_running_loop()
    state = _provider_queues.get(provider_key)
    if state is None or state.loop is not loop:
        state = _ProviderQueueState(queue=asyncio.PriorityQueue(), max_concurrency=concurrency, loop=loop)
        _provider_queues[provider_key] = state
    else:
        state.max_concurrency = concurrency
        state.workers = [t for t in state.workers if not t.done()]
    while len(state.workers) < state.max_concurrency:
        state.workers.append(asyncio.create_task(_provider_queue_worker(provider_key, state)))
    return state


def get_queue_stats() -> dict[str, Any]:
    queued = sum(s.queue.qsize() for s in _provider_queues.values())
    in_flight_count = sum(s.in_flight for s in _provider_queues.values())
    return {
        "queued": queued,
        "in_flight": in_flight_count > 0,
        "in_flight_count": in_flight_count,
        "providers": {
            k: {
                "queued": s.queue.qsize(),
                "in_flight": s.in_flight,
                "max_concurrency": s.max_concurrency,
            }
            for k, s in _provider_queues.items()
        },
        "state": _llm_state,
        "connected": _llm_state == "ready",
    }


def _msg_char_len(msg: dict[str, Any]) -> int:
    content = msg.get("content")
    if isinstance(content, list):
        total = 0
        for part in content:
            if not isinstance(part, dict):
                total += len(str(part))
            elif part.get("type") == "text":
                total += len(str(part.get("text") or ""))
            elif part.get("type") == "image_url":
                total += 1000
            else:
                total += len(json.dumps(part))
    else:
        total = len(str(content or ""))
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
        raw_content = compacted[idx].get("content")
        if isinstance(raw_content, list):
            continue
        old = str(raw_content or "")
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
            raw_content = compacted[idx].get("content")
            if isinstance(raw_content, list):
                new_parts: list[Any] = []
                for part in raw_content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        txt = str(part.get("text") or "")
                        if len(txt) > 400:
                            short = txt[:320].rstrip() + "\n...(compacted to fit context)"
                            total_chars -= len(txt) - len(short)
                            new_parts.append({**part, "text": short})
                        else:
                            new_parts.append(part)
                    else:
                        new_parts.append(part)
                compacted[idx]["content"] = new_parts
                continue
            old = str(raw_content or "")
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

    q = _ensure_provider_workers(_provider_queue_key(target), target.max_concurrency).queue
    if not target.ctx_explicit and (target.is_local_default or is_local_url(target.base_url)):
        probed_ctx = await probe_ctx_size(target.base_url, target.api_key, target.model)
        if probed_ctx:
            target.ctx_size = probed_ctx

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
