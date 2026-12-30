import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import agent, llm, repomap
from app.db import get_conn


def test_compute_context_budget_scaling():
    b16 = llm.compute_context_budget(16384)
    assert b16.ctx_size == 16384
    assert b16.tool_output_chars == 3600
    assert b16.history_limit == 12
    assert b16.repomap_max_chars == 5500
    assert b16.memory_max_chars == 2400
    assert b16.brief_max_chars == 1600

    b64 = llm.compute_context_budget(65536)
    assert b64.tool_output_chars == 14400
    assert b64.history_limit == 48
    assert b64.repomap_max_chars == 22000
    assert b64.memory_max_chars == 9600
    assert b64.brief_max_chars == 6400

    b_small = llm.compute_context_budget(4096)
    assert b_small.tool_output_chars == 1800
    assert b_small.history_limit == 6
    assert b_small.repomap_max_chars == 2500
    assert b_small.memory_max_chars == 1200
    assert b_small.brief_max_chars == 800


@pytest.mark.asyncio
async def test_probe_ctx_size_props_and_models():
    llm._probed_ctx_cache.clear()

    props_resp = MagicMock(status_code=200)
    props_resp.json.return_value = {"default_generation_settings": {"n_ctx": 32768}}

    mock_client = AsyncMock()
    mock_client.get.return_value = props_resp
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    with patch("app.llm.httpx.AsyncClient", return_value=mock_client):
        ctx = await llm.probe_ctx_size("http://localhost:8080/v1", model="local-qwen")
    assert ctx == 32768
    assert llm._probed_ctx_cache[("http://localhost:8080/v1", "local-qwen")] == 32768

    # Fallback to /v1/models when /props returns 404
    llm._probed_ctx_cache.clear()
    resp_404 = MagicMock(status_code=404)
    models_resp = MagicMock(status_code=200)
    models_resp.json.return_value = {
        "data": [{"id": "vllm-model", "max_model_len": 65536}]
    }
    mock_client2 = AsyncMock()
    mock_client2.get.side_effect = [resp_404, models_resp]
    mock_client2.__aenter__.return_value = mock_client2
    mock_client2.__aexit__.return_value = False

    with patch("app.llm.httpx.AsyncClient", return_value=mock_client2):
        ctx2 = await llm.probe_ctx_size("http://127.0.0.1:8000/v1", model="vllm-model")
    assert ctx2 == 65536


def test_repomap_scales_with_ctx_size_and_rebuilds_cache(tmp_path: Path):
    for i in range(120):
        (tmp_path / f"module_{i:03d}.py").write_text(f"def func_{i}():\n    pass\n")

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO projects (id, name, path, created_at) VALUES (99, 'p', ?, '2026-01-01')",
            (str(tmp_path),),
        )

    small_map = repomap.get_repo_map(99, tmp_path, ctx_size=8192)
    large_map = repomap.get_repo_map(99, tmp_path, ctx_size=65536)
    assert len(large_map) > len(small_map)


@pytest.mark.asyncio
async def test_agent_turn_scales_tool_output_and_memory_budget(tmp_path: Path):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO projects (id, name, path, created_at) VALUES (77, 'proj', ?, '2026-01-01')",
            (str(tmp_path),),
        )

    long_output = "X" * 6000
    captured_tool_contents: list[str] = []
    captured_memory_max_chars: list[int] = []
    calls = 0

    async def fake_chat_completion(messages, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "call_1",
                            "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})},
                        }],
                    }
                }]
            }
        for m in messages:
            if m.get("role") == "tool":
                captured_tool_contents.append(m["content"])
        return {"choices": [{"message": {"content": "All done", "tool_calls": []}}]}

    def fake_retrieve_context(project_id, query, max_chars=2400, **kwargs):
        captured_memory_max_chars.append(max_chars)
        return {"memories": [], "skills": []}

    target = llm.ResolvedLLMTarget(
        base_url="https://api.example.com/v1",
        api_key="k",
        model="m",
        ctx_size=32768,
        is_local_default=False,
        ctx_explicit=True,
    )

    with (
        patch("app.agent.resolve_llm_target", return_value=target),
        patch("app.agent.chat_completion", side_effect=fake_chat_completion),
        patch("app.agent.execute_tool", return_value=long_output),
        patch("app.agent.retrieve_context", side_effect=fake_retrieve_context),
    ):
        transcript = await agent.run_agent_turn(77, None, "hello")

    assert "Assistant: All done" in transcript
    assert captured_memory_max_chars == [4800]
    assert len(captured_tool_contents) == 1
    assert len(captured_tool_contents[0]) == 6000
