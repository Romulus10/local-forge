from pathlib import Path
import pytest

from app.config import settings
from app.db import init_db


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "data"
    projects_dir = tmp_path / "projects"
    (projects_dir / "demo").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "data_dir", data_dir)
    monkeypatch.setattr(settings, "projects_dir", projects_dir)
    init_db()
    return tmp_path
