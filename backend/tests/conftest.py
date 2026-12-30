from pathlib import Path
import pytest

from app import agent, git_ops, llm, mcp_client, permissions, rag, scheduler, worker
from app.config import settings
from app.db import init_db

ORIG_GENERATE_BRANCH_SLUG_LLM = git_ops._generate_branch_slug_llm
ORIG_GENERATE_COMMIT_MESSAGE_LLM = git_ops._generate_commit_message_llm


async def _noop_llm(*args, **kwargs):
    return None


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "data"
    projects_dir = tmp_path / "projects"
    (projects_dir / "demo").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "data_dir", data_dir)
    monkeypatch.setattr(settings, "projects_dir", projects_dir)
    monkeypatch.setattr(settings, "qdrant_url", "")
    monkeypatch.setattr(settings, "embedding_base_url", "")
    monkeypatch.setattr(git_ops, "_generate_branch_slug_llm", _noop_llm)
    monkeypatch.setattr(git_ops, "_generate_commit_message_llm", _noop_llm)
    worker.reset_retry_state()
    worker._active_jobs.clear()
    worker._current_job = None
    agent.reset_agent_busy_state()
    permissions.approval_manager.reset()
    scheduler.cancel_registry.reset()
    mcp_client.mcp_manager.reset()
    rag.reset_rag_store()
    llm.reset_llm_state("ready")
    init_db()
    return tmp_path
