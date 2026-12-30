import os
from fastapi.testclient import TestClient

from app import llm
from app.main import app


def test_default_provider_seeded_and_crud(monkeypatch) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret-env-value")
    with TestClient(app) as client:
        # 1. Default provider seeded
        res = client.get("/api/llm/providers")
        assert res.status_code == 200
        providers = res.json()
        assert len(providers) >= 1
        assert providers[0]["is_default"] is True
        assert providers[0]["max_concurrency"] == 1

        # 2. Create a new provider with literal key
        res = client.post(
            "/api/llm/providers",
            json={
                "name": "OpenRouter",
                "base_url": "https://openrouter.ai/api/v1/",
                "api_key": "sk-or-v1-1234567890",
                "default_model": "anthropic/claude-3.5-sonnet",
                "ctx_size": 128000,
                "is_default": False,
            },
        )
        assert res.status_code == 200
        or_prov = res.json()
        assert or_prov["base_url"] == "https://openrouter.ai/api/v1"
        assert or_prov["api_key_masked"] == "••••7890"
        assert or_prov["has_api_key"] is True
        assert or_prov["max_concurrency"] == 4

        # 3. Create a provider with $ENV_VAR key and explicit max_concurrency
        res = client.post(
            "/api/llm/providers",
            json={
                "name": "EnvProvider",
                "base_url": "https://api.example.com/v1",
                "api_key": "$TEST_PROVIDER_KEY",
                "default_model": "gpt-4o",
                "max_concurrency": 6,
            },
        )
        assert res.status_code == 200
        env_prov = res.json()
        assert env_prov["api_key_masked"] == "$TEST_PROVIDER_KEY"
        assert env_prov["max_concurrency"] == 6

        # Update max_concurrency via PATCH
        patch_res = client.patch(
            f"/api/llm/providers/{env_prov['id']}",
            json={"max_concurrency": 2},
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["max_concurrency"] == 2

        # 4. Route triage to OpenRouter and verify resolve_llm_target
        res = client.put(
            "/api/llm/routes/triage",
            json={
                "provider_id": or_prov["id"],
                "model_name": "openai/gpt-4o-mini",
                "ctx_size": 64000,
            },
        )
        assert res.status_code == 200
        target = llm.resolve_llm_target("triage")
        assert target.base_url == "https://openrouter.ai/api/v1"
        assert target.api_key == "sk-or-v1-1234567890"
        assert target.model == "openai/gpt-4o-mini"
        assert target.ctx_size == 64000
        assert target.is_local_default is False

        # 5. Route chat to EnvProvider and verify $ENV_VAR resolution
        res = client.put(
            "/api/llm/routes/chat",
            json={
                "provider_id": env_prov["id"],
                "model_name": "gpt-4o",
            },
        )
        assert res.status_code == 200
        chat_target = llm.resolve_llm_target("chat")
        assert chat_target.api_key == "secret-env-value"
        assert chat_target.model == "gpt-4o"

        # 6. Delete route override
        res = client.delete("/api/llm/routes/triage")
        assert res.status_code == 200
        fallback_target = llm.resolve_llm_target("triage")
        assert fallback_target.is_local_default is True

        # 7. Delete created providers
        assert client.delete(f"/api/llm/providers/{or_prov['id']}").status_code == 200
        assert client.delete(f"/api/llm/providers/{env_prov['id']}").status_code == 200
