from pathlib import Path
import pytest

from app import agent, worker
from app.config import settings
from app.db import init_db


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "data"
    projects_dir = tmp_path / "projects"
    (projects_dir / "demo").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "data_dir", data_dir)
    monkeypatch.setattr(settings, "projects_dir", projects_dir)
    worker._failed_cards.clear()
    worker._current_job = None
    agent.reset_agent_busy_state()
    init_db()
    return tmp_path
