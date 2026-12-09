from pathlib import Path

from app import memory
from app.db import get_conn, init_db, utc_now
from app.repomap import build_repo_map, get_repo_map


def _project(tmp_path):
    init_db()
    with get_conn() as conn:
        return conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('k', ?, ?)",
                            (str(tmp_path), utc_now())).lastrowid


def test_repo_map_symbols_and_cache(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("class Foo:\n    pass\n\ndef bar():\n    pass\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("export function nope() {}")
    text = build_repo_map(tmp_path)
    assert "pkg/mod.py — Foo, bar" in text and "node_modules" not in text
    pid = _project(tmp_path)
    assert get_repo_map(pid, tmp_path) == get_repo_map(pid, tmp_path)
    (tmp_path / "new.py").write_text("def added():\n    pass\n")
    assert "added" in get_repo_map(pid, tmp_path)


def test_memory_goes_stale_when_anchored_file_changes(tmp_path):
    f = tmp_path / "svc.py"
    f.write_text("v1")
    pid = _project(tmp_path)
    assert memory.extract_existing_paths("fix in svc.py and ghost.py", tmp_path) == ["svc.py"]
    memory.add_memory(pid, "svc handler needs retries configured", "svc", None, ["svc.py"], tmp_path)
    fresh = memory.retrieve_context(pid, "svc handler retries")["memories"][0]
    assert not fresh["stale"]
    f.write_text("v2")
    stale = memory.retrieve_context(pid, "svc handler retries")["memories"][0]
    assert stale["stale"] and stale["content"].startswith("[unverified")


def test_review_feedback_becomes_memory(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import app
    (tmp_path / "a.py").write_text("x=1")
    pid = _project(tmp_path)
    now = utc_now()
    with get_conn() as conn:
        cid = conn.execute("INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                           (pid, "t", "", "reviewing", now, now)).lastrowid
    c = TestClient(app)
    r = c.post(f"/api/cards/{cid}/review", json={"approve": False, "comments": [
        {"file_path": "a.py", "line_number": 1, "comment": "Always use snake_case names"}]})
    assert r.status_code == 200
    mems = memory.retrieve_context(pid, "snake_case names")["memories"]
    assert mems and "Reviewer feedback on a.py:1" in mems[0]["content"]
