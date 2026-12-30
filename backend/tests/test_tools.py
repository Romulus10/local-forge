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


def test_run_command_can_run_from_nested_project_directory(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    client = proj / "client"
    client.mkdir(parents=True)
    (client / "package.json").write_text('{"scripts": {"build": "echo built"}}', encoding="utf-8")

    res = execute_tool(proj, "run_command", {"command": "cd client && npm run build"})

    assert "exit=0" in res
    assert "built" in res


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


def test_replace_in_file_whitespace_normalized_fallback(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    execute_tool(
        proj,
        "write_file",
        {"path": "app.py", "content": "def foo():\n    x = 1   \n    return x\n"},
    )
    # Missing trailing spaces on 'x = 1' should still match via whitespace-normalized fallback
    res = execute_tool(
        proj,
        "replace_in_file",
        {
            "path": "app.py",
            "search": "def foo():\n    x = 1\n    return x",
            "replace": "def foo():\n    x = 2\n    return x",
        },
    )
    assert "whitespace-normalized match" in res
    assert "x = 2" in (proj / "app.py").read_text(encoding="utf-8")


def test_run_agent_turn_malformed_tool_json_returns_error_to_model(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from app import agent, db

    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True, exist_ok=True)
    with db.get_conn() as conn:
        cur = conn.execute("INSERT INTO projects (name, path, created_at) VALUES (?, ?, ?)", ("demo_malformed_json", str(proj), "2026-01-01T00:00:00Z"))
        project_id = cur.lastrowid

    calls = 0
    captured_messages = []

    async def fake_chat_completion(messages, tools=None, priority=None, on_token=None, **kwargs):
        nonlocal calls
        calls += 1
        captured_messages.append(list(messages))
        if calls == 1:
            return {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_bad",
                            "function": {"name": "replace_in_file", "arguments": "{bad json"},
                        }],
                    }
                }]
            }
        return {"choices": [{"message": {"role": "assistant", "content": "Fixed it."}}]}

    monkeypatch.setattr(agent, "chat_completion", fake_chat_completion)
    asyncio.run(agent.run_agent_turn(project_id, None, "Edit something"))
    assert calls == 2
    tool_reply = next(m for m in captured_messages[1] if m.get("role") == "tool")
    assert "malformed JSON arguments for replace_in_file" in tool_reply["content"]




def test_resolve_safe_remaps_main_repo_absolute_path_in_worktree(tmp_path: Path) -> None:
    main_repo = tmp_path / "repo" / "project"
    git_worktree_dir = main_repo / ".git" / "worktrees" / "card-1"
    git_worktree_dir.mkdir(parents=True, exist_ok=True)
    worktree = tmp_path / "worktrees" / "card-1"
    (worktree / "test").mkdir(parents=True, exist_ok=True)
    (worktree / ".git").write_text(f"gitdir: {git_worktree_dir}\n", encoding="utf-8")
    (worktree / "test" / "hello.txt").write_text("from worktree", encoding="utf-8")

    # Absolute path pointing to main_repo/test/hello.txt should remap to worktree/test/hello.txt
    res = execute_tool(worktree, "read_file", {"path": str(main_repo / "test" / "hello.txt")})
    assert "from worktree" in res

    # Absolute path outside both worktree and main_repo must still be blocked
    outside = tmp_path / "outside" / "secret.txt"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("secret", encoding="utf-8")
    blocked = execute_tool(worktree, "read_file", {"path": str(outside)})
    assert "escapes project workspace" in blocked


def test_resolve_safe_strips_redundant_project_prefix(tmp_path: Path) -> None:
    project_root = tmp_path / "ShiftData"
    (project_root / "ClientApp" / "scss").mkdir(parents=True)
    (project_root / "ClientApp" / "scss" / "custom.scss").write_text("body {}", encoding="utf-8")

    # Redundant project-name prefix should resolve to ClientApp/scss/custom.scss
    res = execute_tool(project_root, "read_file", {"path": "ShiftData/ClientApp/scss/custom.scss"})
    assert "body {}" in res

    # Writing a new file with redundant prefix should also work when parent exists
    write_res = execute_tool(
        project_root,
        "write_file",
        {"path": "ShiftData/ClientApp/scss/new.scss", "content": "a {}"},
    )
    assert "Wrote" in write_res
    assert (project_root / "ClientApp" / "scss" / "new.scss").read_text(encoding="utf-8") == "a {}"


def test_post_edit_check_js_ts_go_rust(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from app.tools import _post_edit_check

    calls: list[tuple[list[str], int | None]] = []

    def fake_which(cmd: str) -> str | None:
        return f"/usr/bin/{cmd}" if cmd in {"node", "tsc", "gofmt", "rustc"} else None

    def fake_run(cmd: list[str], **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        return SimpleNamespace(returncode=1, stderr="syntax error near token", stdout="")

    monkeypatch.setattr("app.tools.shutil.which", fake_which)
    monkeypatch.setattr("app.tools.subprocess.run", fake_run)

    for ext, expected_label in [
        (".js", "JavaScript syntax error"),
        (".ts", "TypeScript check error"),
        (".go", "Go syntax error"),
        (".rs", "Rust check error"),
    ]:
        f = tmp_path / f"sample{ext}"
        f.write_text("bad code", encoding="utf-8")
        out = _post_edit_check(f, f"sample{ext}", tmp_path)
        assert expected_label in out
        assert "POST-EDIT WARNING" in out

    assert calls[0][0][0] == "node" and "--check" in calls[0][0]
    assert calls[1][0][0] == "/usr/bin/tsc" and "--noEmit" in calls[1][0] and "--pretty" in calls[1][0]
    assert calls[2][0][0] == "gofmt" and "-e" in calls[2][0]
    assert calls[3][0][0] == "rustc" and "--crate-type" in calls[3][0] and "--emit=metadata" in calls[3][0]

    # When tool binary is missing, _post_edit_check skips cleanly
    monkeypatch.setattr("app.tools.shutil.which", lambda _cmd: None)
    f_ts = tmp_path / "clean.ts"
    f_ts.write_text("export const x = 1;\n", encoding="utf-8")
    assert _post_edit_check(f_ts, "clean.ts", tmp_path) == ""


def test_post_edit_check_ts_with_tsconfig_filters_errors_and_prefers_local_tsc(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace
    from app.tools import _post_edit_check

    proj = tmp_path / "repo"
    web = proj / "frontend"
    src = web / "src"
    src.mkdir(parents=True)
    tsconfig = web / "tsconfig.json"
    tsconfig.write_text("{}", encoding="utf-8")
    target = src / "App.tsx"
    target.write_text("export const App = () => <div/>;\n", encoding="utf-8")

    local_tsc = web / "node_modules" / ".bin" / "tsc"
    local_tsc.parent.mkdir(parents=True)
    local_tsc.write_text("#!/bin/sh\n", encoding="utf-8")
    local_tsc.chmod(0o755)

    calls: list[tuple[list[str], int | None]] = []
    stdout_text = ""

    def fake_run(cmd: list[str], **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        return SimpleNamespace(returncode=2, stdout=stdout_text, stderr="")

    monkeypatch.setattr("app.tools.shutil.which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr("app.tools.subprocess.run", fake_run)

    # Error only in an unrelated file should be ignored
    stdout_text = "src/Other.tsx(1,1): error TS2322: Type 'string' is not assignable to type 'number'.\n"
    assert _post_edit_check(target, "frontend/src/App.tsx", proj) == ""
    cmd, timeout = calls[-1]
    assert cmd == [
        str(local_tsc),
        "--noEmit",
        "--skipLibCheck",
        "--pretty",
        "false",
        "-p",
        str(tsconfig.resolve()),
    ]
    assert timeout == 15

    # Error in the edited file should be reported (without unrelated file error)
    stdout_text = (
        "src/Other.tsx(1,1): error TS2322: unrelated error\n"
        "src/App.tsx(3,5): error TS1005: ';' expected.\n"
    )
    out = _post_edit_check(target, "frontend/src/App.tsx", proj)
    assert "TypeScript check error" in out
    assert "App.tsx" in out
    assert "unrelated error" not in out

    # Falls back to project_root/node_modules/.bin/tsc if tsconfig.parent has none
    local_tsc.unlink()
    root_tsc = proj / "node_modules" / ".bin" / "tsc"
    root_tsc.parent.mkdir(parents=True)
    root_tsc.write_text("#!/bin/sh\n", encoding="utf-8")
    root_tsc.chmod(0o755)
    stdout_text = "frontend/src/App.tsx(3,5): error TS1005: ';' expected.\n"
    out = _post_edit_check(target, "frontend/src/App.tsx", proj)
    assert "TypeScript check error" in out
    assert calls[-1][0][0] == str(root_tsc.resolve())

    # Respects project_root boundary (ignores tsconfig.json above project_root)
    outer_tsconfig = tmp_path / "tsconfig.json"
    outer_tsconfig.write_text("{}", encoding="utf-8")
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    isolated_file = isolated / "lonely.ts"
    isolated_file.write_text("export const x = 1;\n", encoding="utf-8")
    stdout_text = ""
    _post_edit_check(isolated_file, "lonely.ts", isolated)
    assert "-p" not in calls[-1][0]


def test_post_edit_check_standalone_tsx_flags_and_ts2307_filter(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from app.tools import _post_edit_check

    target = tmp_path / "Widget.tsx"
    target.write_text("import Foo from './foo';\nexport const W = () => <Foo />;\n", encoding="utf-8")

    calls: list[tuple[list[str], int | None]] = []
    stdout_text = ""

    def fake_run(cmd: list[str], **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        return SimpleNamespace(returncode=2, stdout=stdout_text, stderr="")

    monkeypatch.setattr("app.tools.shutil.which", lambda cmd: "/usr/bin/tsc" if cmd == "tsc" else None)
    monkeypatch.setattr("app.tools.subprocess.run", fake_run)

    # TS2307 missing-module errors alone should be ignored
    stdout_text = (
        f"{target}(1,17): error TS2307: Cannot find module './foo' or its corresponding type declarations.\n"
    )
    assert _post_edit_check(target, "Widget.tsx", tmp_path) == ""
    cmd, timeout = calls[-1]
    assert cmd == [
        "/usr/bin/tsc",
        "--noEmit",
        "--skipLibCheck",
        "--pretty",
        "false",
        "--allowJs",
        "--jsx",
        "preserve",
        "--moduleResolution",
        "bundler",
        "--target",
        "esnext",
        "--module",
        "esnext",
        str(target),
    ]
    assert timeout == 10

    # Genuine syntax errors are reported while TS2307 lines are filtered out
    stdout_text = (
        f"{target}(1,17): error TS2307: Cannot find module './foo'.\n"
        f"{target}(2,30): error TS1005: '>' expected.\n"
    )
    out = _post_edit_check(target, "Widget.tsx", tmp_path)
    assert "TypeScript check error" in out
    assert "TS1005" in out
    assert "TS2307" not in out


def test_post_edit_check_rust_cargo_and_standalone(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from app.tools import _post_edit_check

    proj = tmp_path / "rust_proj"
    src = proj / "src"
    src.mkdir(parents=True)
    cargo_toml = proj / "Cargo.toml"
    cargo_toml.write_text("[package]\nname = \"demo\"\n", encoding="utf-8")
    target = src / "lib.rs"
    target.write_text("pub fn ok() {}\n", encoding="utf-8")

    calls: list[tuple[list[str], int | None]] = []
    stderr_text = ""

    def fake_run(cmd: list[str], **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        return SimpleNamespace(returncode=101, stderr=stderr_text, stdout="")

    monkeypatch.setattr(
        "app.tools.shutil.which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in {"cargo", "rustc"} else None,
    )
    monkeypatch.setattr("app.tools.subprocess.run", fake_run)

    # Error only in another file (and warnings in edited file) should be ignored
    stderr_text = (
        "src/other.rs:4:1: error[E0425]: cannot find value `x`\n"
        "src/lib.rs:1:1: warning: unused variable\n"
    )
    assert _post_edit_check(target, "src/lib.rs", proj) == ""
    cmd, timeout = calls[-1]
    assert cmd == ["cargo", "check", "--message-format=short", "--manifest-path", str(cargo_toml.resolve())]
    assert timeout == 15

    # Error in the edited file should be reported
    stderr_text = (
        "src/other.rs:4:1: error[E0425]: unrelated\n"
        "src/lib.rs:2:5: error: expected `;`\n"
    )
    out = _post_edit_check(target, "src/lib.rs", proj)
    assert "Rust check error" in out
    assert "src/lib.rs:2:5: error" in out
    assert "unrelated" not in out

    # Missing cargo binary when Cargo.toml exists skips cleanly without invoking rustc
    calls.clear()
    monkeypatch.setattr("app.tools.shutil.which", lambda cmd: "/usr/bin/rustc" if cmd == "rustc" else None)
    assert _post_edit_check(target, "src/lib.rs", proj) == ""
    assert calls == []

    # Standalone .rs without Cargo.toml invokes rustc
    standalone_dir = tmp_path / "standalone_rs"
    standalone_dir.mkdir()
    standalone = standalone_dir / "solo.rs"
    standalone.write_text("fn bad( {}\n", encoding="utf-8")
    stderr_text = "error: expected parameter name"
    out = _post_edit_check(standalone, "solo.rs", standalone_dir)
    assert "Rust check error" in out
    assert calls[-1][0][0] == "rustc"
    assert "--crate-type" in calls[-1][0] and "lib" in calls[-1][0]
    assert "--emit=metadata" in calls[-1][0]
    assert calls[-1][1] == 10


def test_execute_tool_passes_project_root_to_post_edit_check(tmp_path: Path, monkeypatch) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    seen: list[Path | None] = []

    def fake_check(target: Path, rel_path: str, project_root: Path | None = None) -> str:
        seen.append(project_root)
        return ""

    monkeypatch.setattr("app.tools._post_edit_check", fake_check)

    execute_tool(proj, "write_file", {"path": "a.py", "content": "x = 1\n"})
    execute_tool(proj, "replace_in_file", {"path": "a.py", "search": "x = 1", "replace": "x = 2"})
    execute_tool(proj, "replace_in_file", {"path": "a.py", "search": " x = 2 ", "replace": "x = 3"})
    assert seen == [proj, proj, proj]


