from pathlib import Path
from app.tools import execute_tool


def test_write_read_list_and_search(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    res = execute_tool(proj, "write_file", {"path": "src/hello.py", "content": "def greet():\n    return 'hi'\n"})
    assert "Wrote" in res

    listed = execute_tool(proj, "list_files", {"path": "src"})
    assert "hello.py" in listed

    read = execute_tool(proj, "read_file", {"path": "src/hello.py", "start_line": 1, "end_line": 5})
    assert "1: def greet():" in read

    search = execute_tool(proj, "search_code", {"pattern": "greet"})
    assert "hello.py" in search


def test_replace_in_file_surgical_and_edge_cases(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    execute_tool(
        proj,
        "write_file",
        {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a + b\n"},
    )

    # Ambiguous match (appears twice) should reject cleanly
    ambig = execute_tool(proj, "replace_in_file", {"path": "calc.py", "search": "return a + b", "replace": "return a - b"})
    assert "matched 2 locations" in ambig

    # Missing match should give actionable error
    missing = execute_tool(proj, "replace_in_file", {"path": "calc.py", "search": "def mul(", "replace": "def mult("})
    assert "not found" in missing

    # Unique surgical replacement succeeds without touching add()
    ok = execute_tool(
        proj,
        "replace_in_file",
        {"path": "calc.py", "search": "def sub(a, b):\n    return a + b", "replace": "def sub(a, b):\n    return a - b"},
    )
    assert "Replaced 1 block" in ok
    final_text = (proj / "calc.py").read_text(encoding="utf-8")
    assert "def add(a, b):\n    return a + b" in final_text
    assert "def sub(a, b):\n    return a - b" in final_text


def test_path_escape_blocked(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    res = execute_tool(proj, "read_file", {"path": "../../etc/passwd"})
    assert "escapes project workspace" in res


def test_run_command(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    res = execute_tool(proj, "run_command", {"command": "echo ok_test"})
    assert "exit=0" in res
    assert "ok_test" in res


def test_run_command_uses_configured_timeout(tmp_path: Path, monkeypatch) -> None:
    from app.config import settings

    assert settings.run_command_timeout == 120
    monkeypatch.setattr(settings, "run_command_timeout", 1)
    proj = tmp_path / "projects" / "demo"
    res = execute_tool(proj, "run_command", {"command": "sleep 3"})
    assert "Tool error (run_command)" in res
    assert "timed out" in res


def test_resolve_safe_blocks_symlink_escape(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")

    symlink_path = proj / "leak.txt"
    symlink_path.symlink_to(outside)

    read_res = execute_tool(proj, "read_file", {"path": "leak.txt"})
    assert "escapes project workspace" in read_res

    write_res = execute_tool(proj, "write_file", {"path": "leak.txt", "content": "overwrite"})
    assert "escapes project workspace" in write_res
    assert outside.read_text(encoding="utf-8") == "TOP_SECRET"


def test_write_skill_markdown_and_put_skill_block_path_traversal(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    from app.memory import _write_skill_markdown

    _write_skill_markdown("../../etc/passwd", "desc", "trig", "instr")
    # Sanitized name stays inside settings.skills_dir
    assert not (settings.skills_dir.parent.parent / "etc" / "passwd").exists()
    sanitized = settings.skills_dir / "etc-passwd" / "SKILL.md"
    assert sanitized.exists()

    client = TestClient(app)
    res = client.put(
        "/api/skills/..%2F..%2Fevil",
        json={"description": "d", "triggers": "t", "instructions": "i"},
    )
    # Either 404 (path rejected by router) or 200 (sanitized inside skills_dir), never escaping skills_dir
    assert res.status_code in (200, 404)
    assert not (settings.skills_dir.parent.parent / "evil").exists()

