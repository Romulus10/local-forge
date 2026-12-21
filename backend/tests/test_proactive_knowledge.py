"""Tests for proactive running project knowledge (static scan, brief, API)."""
from pathlib import Path
from fastapi.testclient import TestClient

from app.db import get_conn, utc_now
from app.knowledge import (
    get_project_brief,
    merge_reflection_into_brief,
    run_static_scan,
    update_project_brief,
)
from app.main import app


def _create_temp_project(tmp_path: Path, name: str = "demo-proj") -> int:
    proj_dir = tmp_path / name
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "main.py").write_text("def main():\n    return 42\n", encoding="utf-8")
    (proj_dir / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO projects (name, path, description, created_at) VALUES (?, ?, ?, ?)",
            (name, str(proj_dir), "Test project", now),
        )
        return int(cur.lastrowid)


def test_static_scan_and_brief_lifecycle(tmp_path: Path):
    pid = _create_temp_project(tmp_path, "static-proj")
    state = run_static_scan(pid)
    assert state["status"] == "static_only"
    assert state["static_summary"]["file_count"] == 2
    assert "pytest" in state["static_summary"]["commands"]
    assert "main.py" in state["static_summary"]["entrypoints"]

    brief = get_project_brief(pid)
    assert "## Architecture" in brief
    assert "static-proj" in brief

    merge_reflection_into_brief(pid, "Always run pytest with PYTHONPATH=.")
    updated_brief = get_project_brief(pid)
    assert "Always run pytest with PYTHONPATH=." in updated_brief

    edited = update_project_brief(pid, "## Architecture\nCustom brief")
    assert edited["brief_markdown"] == "## Architecture\nCustom brief"


def test_knowledge_api_endpoints(tmp_path: Path):
    pid = _create_temp_project(tmp_path, "api-proj")
    client = TestClient(app)

    res = client.get(f"/api/projects/{pid}/knowledge")
    assert res.status_code == 200
    data = res.json()
    assert data["project_id"] == pid
    assert data["status"] == "static_only"

    res_put = client.put(
        f"/api/projects/{pid}/knowledge",
        json={"brief_markdown": "## Architecture\nEdited via API"},
    )
    assert res_put.status_code == 200
    assert res_put.json()["brief_markdown"] == "## Architecture\nEdited via API"
