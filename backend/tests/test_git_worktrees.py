from pathlib import Path
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.git_ops import auto_commit_subtask, ensure_parent_branch
from app.main import app


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def test_branch_only_workflow_subtask_commits_and_diff(tmp_path: Path) -> None:
    proj = tmp_path / "demo-repo"
    proj.mkdir()
    _git(proj, "init", "-b", "main")
    _git(proj, "config", "user.name", "Test User")
    _git(proj, "config", "user.email", "test@example.com")
    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(proj, "add", "-A")
    _git(proj, "commit", "-m", "initial commit")

    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "demo", "path": str(proj)})
    assert p_res.status_code == 200
    project_id = p_res.json()["id"]

    parent1 = client.post("/api/cards", json={"project_id": project_id, "title": "Epic Feature", "description": "Parent 1"}).json()
    sub1 = client.post(
        "/api/cards",
        json={"project_id": project_id, "parent_card_id": parent1["id"], "title": "Step 1", "description": "Part 1"},
    ).json()
    parent2 = client.post("/api/cards", json={"project_id": project_id, "title": "Second Task", "description": "Parent 2"}).json()

    # Provision branch for parent1
    repo_p1 = ensure_parent_branch(sub1["id"])
    assert repo_p1 == proj.resolve()
    assert _git(proj, "rev-parse", "--abbrev-ref", "HEAD") == f"forge/task-{parent1['id']}-epic-feature"

    # Modify file and auto-commit subtask
    (proj / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    sha1 = auto_commit_subtask(sub1["id"], sub1["title"])
    assert sha1 is not None

    # Inspect diff shows the commit and changed file
    diff_res = client.get(f"/api/cards/{parent1['id']}/diff")
    assert diff_res.status_code == 200
    diff_data = diff_res.json()
    assert diff_data["branch_name"] == f"forge/task-{parent1['id']}-epic-feature"
    assert diff_data["base_branch"] == "main"
    assert len(diff_data["commits"]) == 1
    assert any(f["path"] == "app.py" for f in diff_data["files"])

    # Starting parent2 switches back to base_branch ('main') and creates parent2's branch
    ensure_parent_branch(parent2["id"])
    assert _git(proj, "rev-parse", "--abbrev-ref", "HEAD") == f"forge/task-{parent2['id']}-second-task"
    assert (proj / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_ensure_parent_branch_fails_fast_on_dirty_repo(tmp_path: Path) -> None:
    proj = tmp_path / "dirty-repo"
    proj.mkdir()
    _git(proj, "init", "-b", "main")
    _git(proj, "config", "user.name", "Test User")
    _git(proj, "config", "user.email", "test@example.com")
    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(proj, "add", "-A")
    _git(proj, "commit", "-m", "initial")

    client = TestClient(app)
    project_id = client.post("/api/projects", json={"name": "dirty", "path": str(proj)}).json()["id"]
    card = client.post("/api/cards", json={"project_id": project_id, "title": "Task", "description": ""}).json()

    (proj / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="uncommitted changes"):
        ensure_parent_branch(card["id"])
