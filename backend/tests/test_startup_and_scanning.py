import time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app import planner, repomap, worker
from app.db import get_conn, utc_now
from app.main import app


def test_iter_files_prunes_ignored_directories_without_descending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    for ignored in ("node_modules", ".git", "bin", "obj", ".venv"):
        nested = repo / ignored / "deep" / "sub"
        nested.mkdir(parents=True)
        (nested / "ignored.py").write_text("def nope():\n    pass\n", encoding="utf-8")

    visited_dirs: list[Path] = []
    real_walk = repomap.os.walk

    def spy_walk(top, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(Path(dirpath))
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(repomap.os, "walk", spy_walk)

    files = repomap._iter_files(repo)
    rels = [str(p.relative_to(repo)) for p in files]
    assert rels == ["src/main.py"]
    assert all(
        not any(part in {"node_modules", ".git", "bin", "obj", ".venv"} for part in d.relative_to(repo).parts)
        for d in visited_dirs
    )


def test_get_repo_map_scans_once_on_cache_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
    with get_conn() as conn:
        pid = conn.execute(
            "INSERT INTO projects (name, path, created_at) VALUES ('scan-once', ?, ?)",
            (str(repo), utc_now()),
        ).lastrowid

    walk_calls = 0
    real_iter = repomap._iter_files

    def counting_iter(root: Path, limit: int = repomap.MAX_FILES):
        nonlocal walk_calls
        walk_calls += 1
        return real_iter(root, limit=limit)

    monkeypatch.setattr(repomap, "_iter_files", counting_iter)
    monkeypatch.setattr(planner, "_iter_files", counting_iter)

    files, text = planner._load_project_files_and_map(pid, repo)
    assert files == ["app.py"]
    assert "app.py — run" in text
    assert walk_calls == 1


def test_projects_can_target_and_update_nested_directories(tmp_path: Path) -> None:
    from app.config import settings

    repo = settings.projects_dir
    (repo / ".git").mkdir()
    (repo / "services" / "api").mkdir(parents=True)
    with get_conn() as conn:
        conn.execute("DELETE FROM projects")
    with TestClient(app) as client:
        # A repository mount should not turn each top-level directory into a project.
        assert client.get("/api/projects").json() == []

        root_dirs = client.get("/api/project-directories").json()
        assert root_dirs["current_path"] == ""
        assert root_dirs["parent_path"] is None
        assert root_dirs["directories"] == [
            {"name": "demo", "path": "demo"},
            {"name": "services", "path": "services"},
        ]
        nested_dirs = client.get("/api/project-directories", params={"path": "services"}).json()
        assert [item["path"] for item in nested_dirs["directories"]] == ["services/api"]
        assert nested_dirs["parent_path"] == ""
        assert client.get("/api/project-directories", params={"path": "../outside"}).status_code == 400

        created = client.post("/api/projects", json={"name": "api", "path": "services/api"})
        assert created.status_code == 200
        project = created.json()
        assert project["relative_path"] == "services/api"

        card = client.post(f"/api/projects/{project['id']}/cards", json={"title": "Keep me"}).json()
        (repo / "services" / "worker").mkdir()
        updated = client.put(
            f"/api/projects/{project['id']}/path", json={"name": "", "path": "services/worker"}
        )
        assert updated.status_code == 200
        assert updated.json()["relative_path"] == "services/worker"
        assert client.get(f"/api/projects/{project['id']}/cards").json()[0]["id"] == card["id"]

        assert client.put(
            f"/api/projects/{project['id']}/path", json={"name": "", "path": "../outside"}
        ).status_code == 400
        assert client.put(
            f"/api/projects/{project['id']}/path", json={"name": "", "path": "missing"}
        ).status_code == 400


def test_lifespan_startup_does_not_block_on_worker_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (1, 'Pending triage', '', 'triage', ?, ?)",
            (now, now),
        )

    def slow_recover():
        time.sleep(2.0)
        return []

    monkeypatch.setattr(worker, "recover_interrupted_work", slow_recover)

    t0 = time.perf_counter()
    with TestClient(app) as client:
        startup_elapsed = time.perf_counter() - t0
        resp = client.get("/api/projects")
        assert resp.status_code == 200
    assert startup_elapsed < 0.5
