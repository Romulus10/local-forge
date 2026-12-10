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
