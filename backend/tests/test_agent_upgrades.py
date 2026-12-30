import json
from pathlib import Path
import pytest

from app.agent import _build_static_system_prompt, execute_kanban_card, run_agent_turn
from app.db import get_conn, utc_now


def test_static_system_prompt_discovers_project_directories() -> None:
    prompt = _build_static_system_prompt("demo", "/workspace/demo")

    assert ".sln/.slnx or .csproj" in prompt
    assert "package.json" in prompt
    assert "select the directory relevant to the task" in prompt
    assert "cd <project-directory> && <command>" in prompt
    assert "Do not assume the repository root is a project" in prompt


@pytest.mark.asyncio
async def test_static_system_prompt_keeps_kv_cache_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO memories (project_id, content, tags, created_at) VALUES (1, 'Always run ruff check', 'ruff,lint', ?)",
            (now,),
        )

    captured_messages: list[list[dict]] = []

    async def fake_chat(messages, **kwargs):
        captured_messages.append(messages)
        return {"choices": [{"message": {"content": "Checked!"}}]}

    monkeypatch.setattr("app.agent.chat_completion", fake_chat)

    await run_agent_turn(1, None, "Please run ruff lint")
    await run_agent_turn(1, None, "Unrelated question about architecture")

    assert captured_messages[0][0]["role"] == "system"
    assert captured_messages[0][0]["content"] == captured_messages[1][0]["content"]
    assert "Always run ruff check" not in captured_messages[0][0]["content"]
    assert "Always run ruff check" in captured_messages[0][-1]["content"]


@pytest.mark.asyncio
async def test_kanban_ready_only_execution_retry_worktree_and_parent_auto_advance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = tmp_path / "projects" / "demo"
    main_file = proj / "mod.py"
    main_file.write_text("def val():\n    return 1\n", encoding="utf-8")

    now = utc_now()
    with get_conn() as conn:
        p_cur = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Parent epic', '', 'on_deck', 5, ?, ?)
            """,
            (now, now),
        )
        parent_id = p_cur.lastrowid

        cur = conn.execute(
            """
            INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, ?, 'Make val return 42', 'Target files: mod.py\nInstructions: Return 42\nVerify: python3 -c "import mod; assert mod.val() == 42"', 'on_deck', 10, ?, ?)
            """,
            (parent_id, now, now),
        )
        on_deck_card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cur.lastrowid,)).fetchone())

    # Cards in 'on_deck' MUST NOT be executed or provision a worktree
    await execute_kanban_card(on_deck_card)
    with get_conn() as conn:
        still_on_deck = conn.execute("SELECT status FROM cards WHERE id = ?", (on_deck_card["id"],)).fetchone()
        parent_before = conn.execute("SELECT branch_name FROM cards WHERE id = ?", (parent_id,)).fetchone()
    assert still_on_deck["status"] == "on_deck"
    assert parent_before["branch_name"] is None

    # Promote subtask to 'ready'
    with get_conn() as conn:
        conn.execute("UPDATE cards SET status = 'ready' WHERE id = ?", (on_deck_card["id"],))
        ready_card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (on_deck_card["id"],)).fetchone())

    turn_count = 0

    async def fake_chat(messages, **kwargs):
        nonlocal turn_count
        if kwargs.get("route_key") == "reviewing":
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"passed": true, "summary": "Looks good", "issues": []}'
                        }
                    }
                ]
            }
        user_last = messages[-1]["content"]
        if "Deterministic verification failed" in user_last:
            turn_count += 1
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "fix_1",
                                    "function": {
                                        "name": "replace_in_file",
                                        "arguments": json.dumps(
                                            {
                                                "path": "mod.py",
                                                "search": "return 1",
                                                "replace": "return 42",
                                            }
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        turn_count += 1
        return {"choices": [{"message": {"content": "Done."}}]}

    monkeypatch.setattr("app.agent.chat_completion", fake_chat)
    monkeypatch.setattr("app.memory.chat_completion", fake_chat)

    await execute_kanban_card(ready_card)

    with get_conn() as conn:
        msgs = [r["content"] for r in conn.execute("SELECT content FROM messages WHERE card_id = ?", (ready_card["id"],)).fetchall()]
        updated_child = conn.execute("SELECT status, commit_sha FROM cards WHERE id = ?", (ready_card["id"],)).fetchone()
        updated_parent = conn.execute("SELECT status, branch_name, worktree_path FROM cards WHERE id = ?", (parent_id,)).fetchone()

    assert updated_parent["worktree_path"] is not None
    wt_file = Path(updated_parent["worktree_path"]) / "mod.py"
    assert "return 42" in wt_file.read_text(encoding="utf-8")
    assert "return 1" in main_file.read_text(encoding="utf-8")
    assert updated_child["commit_sha"] is not None
    assert updated_parent["branch_name"].startswith(f"forge/task-{parent_id}-")

    assert any("[deterministic verify: FAIL]" in m for m in msgs)
    assert any("[deterministic verify: PASS]" in m for m in msgs)
    with get_conn() as conn:
        verify_memories = conn.execute(
            "SELECT content FROM memories WHERE source_card_id = ? AND tags LIKE '%verify,failure,gotcha%'",
            (ready_card["id"],),
        ).fetchall()
    assert verify_memories == []
    assert updated_child["status"] == "reviewing"
    assert updated_parent["status"] == "reviewing"


@pytest.mark.asyncio
async def test_zero_change_execution_loops_back_to_ready(tmp_path, monkeypatch):
    import subprocess
    from app.agent import execute_kanban_card
    from app.db import get_conn

    repo = tmp_path / "repo_noop"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local.dev"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    with get_conn() as conn:
        pid = conn.execute(
            "INSERT INTO projects (name, path, created_at) VALUES (?, ?, ?)",
            ("NoopProj", str(repo), "2026-01-01T00:00:00Z"),
        ).lastrowid
        cid = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'on_deck', ?, ?)",
            (pid, "No-op task", "Do something", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        ).lastrowid
        card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cid,)).fetchone())

    async def fake_chat(messages, tools=None):
        return {"choices": [{"message": {"content": "I did nothing."}}]}

    monkeypatch.setattr("app.agent.chat_completion", fake_chat)
    monkeypatch.setattr("app.memory.chat_completion", fake_chat)

    await execute_kanban_card(card)

    with get_conn() as conn:
        updated = conn.execute("SELECT status, commit_sha FROM cards WHERE id = ?", (cid,)).fetchone()

    assert updated["status"] == "on_deck"
    assert updated["commit_sha"] is None


@pytest.mark.asyncio
async def test_fresh_llm_review_retries_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agent import _run_fresh_llm_review

    # 1. Fails first with invalid JSON, succeeds on retry with <think> block and fenced JSON
    attempts = 0

    async def flaky_chat(messages, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"choices": [{"message": {"content": "not valid json"}}]}
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            "<think>Checking diff carefully...</think>\n"
                            "```json\n"
                            '{"passed": true, "summary": "Looks good", "issues": []}\n'
                            "```"
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("app.agent.chat_completion", flaky_chat)
    res = await _run_fresh_llm_review("Title", "Desc", "diff", [])
    assert attempts == 2
    assert res["passed"] is True
    assert res["summary"] == "Looks good"
    assert res["issues"] == []
    assert res["review_error"] is False

    # 2. Fails on both attempts -> fail-closed (passed=False, flagged for re-check)
    fail_attempts = 0

    async def broken_chat(messages, **kwargs):
        nonlocal fail_attempts
        fail_attempts += 1
        raise RuntimeError("LLM timeout")

    monkeypatch.setattr("app.agent.chat_completion", broken_chat)
    res_fail = await _run_fresh_llm_review("Title", "Desc", "diff", [])
    assert fail_attempts == 2
    assert res_fail["passed"] is False
    assert res_fail["review_error"] is True
    assert "flagged for re-check" in res_fail["summary"]
    assert len(res_fail["issues"]) == 1
    assert "LLM timeout" in res_fail["issues"][0]


@pytest.mark.asyncio
async def test_fresh_llm_review_parses_prose_fenced_and_stray_braces(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agent import _run_fresh_llm_review

    calls = 0

    async def prose_chat(messages, **kwargs):
        nonlocal calls
        calls += 1
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": (
                            "Checking {config} changes first.\n"
                            "```json\n"
                            '{"passed": true, "summary": "Clean change", "issues": []}\n'
                            "```\n"
                            "All done."
                        )
                    },
                }
            ]
        }

    monkeypatch.setattr("app.agent.chat_completion", prose_chat)
    res = await _run_fresh_llm_review("Title", "Desc", "diff", [])
    assert calls == 1
    assert res == {"passed": True, "summary": "Clean change", "issues": [], "review_error": False}


@pytest.mark.asyncio
async def test_fresh_llm_review_extracts_strict_json_from_reasoning_when_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agent import _run_fresh_llm_review

    calls = 0

    async def reasoning_chat(messages, **kwargs):
        nonlocal calls
        calls += 1
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": "",
                        "reasoning_content": (
                            "Checking edge cases... "
                            '{"passed": false, "summary": "Missing check", "issues": ["Validate input"]}'
                        ),
                    },
                }
            ]
        }

    monkeypatch.setattr("app.agent.chat_completion", reasoning_chat)
    res = await _run_fresh_llm_review("Title", "Desc", "diff", [])
    assert calls == 1
    assert res == {
        "passed": False,
        "summary": "Missing check",
        "issues": ["Validate input"],
        "review_error": False,
    }


@pytest.mark.asyncio
async def test_fresh_llm_review_repairs_truncated_reasoning_instead_of_trusting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agent import _run_fresh_llm_review

    seen_calls: list[list[dict]] = []

    async def trunc_chat(messages, **kwargs):
        seen_calls.append(messages)
        if len(seen_calls) == 1:
            return {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": "",
                            "reasoning_content": (
                                'Hypothetical: {"passed": true, "summary": "Looks ok", "issues": []} '
                                "Wait let me check line 42 for null deref..."
                            ),
                        },
                    }
                ]
            }
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '{"passed": false, "summary": "Truncated before null check", "issues": ["Re-check line 42"]}'
                    },
                }
            ]
        }

    monkeypatch.setattr("app.agent.chat_completion", trunc_chat)
    res = await _run_fresh_llm_review("Title", "Desc", "x" * 7000, [])
    assert len(seen_calls) == 2
    assert "Convert the provided code review notes" in seen_calls[1][0]["content"]
    assert "Wait let me check line 42" in seen_calls[1][1]["content"]
    assert "x" * 500 not in seen_calls[1][1]["content"]
    assert res["passed"] is False
    assert res["review_error"] is False
    assert res["issues"] == ["Re-check line 42"]


@pytest.mark.asyncio
async def test_fresh_llm_review_repairs_prose_without_resending_full_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agent import _run_fresh_llm_review

    seen_calls: list[list[dict]] = []
    big_diff = "D" * 7500

    async def prose_then_repair(messages, **kwargs):
        seen_calls.append(messages)
        if len(seen_calls) == 1:
            return {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "Overall the refactor looks fine with no bugs found."},
                    }
                ]
            }
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"passed": true, "summary": "No bugs found", "issues": []}'},
                }
            ]
        }

    monkeypatch.setattr("app.agent.chat_completion", prose_then_repair)
    res = await _run_fresh_llm_review("Title", "Desc", big_diff, [])
    assert len(seen_calls) == 2
    assert "D" * 1000 in seen_calls[0][1]["content"]
    assert "Convert the provided code review notes" in seen_calls[1][0]["content"]
    assert "Overall the refactor looks fine" in seen_calls[1][1]["content"]
    assert "D" * 1000 not in seen_calls[1][1]["content"]
    assert res == {"passed": True, "summary": "No bugs found", "issues": [], "review_error": False}


@pytest.mark.asyncio
async def test_fresh_llm_review_retries_tighter_diff_on_empty_and_logs_diagnostics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    from app.agent import _run_fresh_llm_review

    seen_calls: list[list[dict]] = []
    big_diff = "A" * 8000

    async def empty_chat(messages, **kwargs):
        seen_calls.append(messages)
        return {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"content": "", "reasoning_content": ""},
                }
            ]
        }

    monkeypatch.setattr("app.agent.chat_completion", empty_chat)
    with caplog.at_level(logging.WARNING, logger="app.agent"):
        res = await _run_fresh_llm_review("Title", "Desc", big_diff, [])

    assert len(seen_calls) == 2
    assert "A" * 8000 in seen_calls[0][1]["content"]
    assert "A" * 8001 not in seen_calls[0][1]["content"]
    assert "A" * 4000 in seen_calls[1][1]["content"]
    assert "A" * 4001 not in seen_calls[1][1]["content"]
    assert res["passed"] is False
    assert res["review_error"] is True
    assert "empty content" in res["summary"]
    assert "finish_reason=length" in res["summary"]
    assert "reasoning_chars=0" in res["summary"]
    assert "Expecting value" not in res["summary"]
    assert any("attempt=1/2" in rec.message for rec in caplog.records)
    assert any("attempt=2/2" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_pre_review_gate_stops_without_agent_turn_on_reviewer_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from app import agent

    repo = tmp_path / "repo_gate_err"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute(
            "INSERT INTO projects (name, path, created_at) VALUES (?, ?, ?)",
            ("GateErrProj", str(repo), now),
        ).lastrowid
        cid = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'ready', ?, ?)",
            (pid, "Gate err task", "Details", now, now),
        ).lastrowid
        card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cid,)).fetchone())

    agent_prompts: list[str] = []
    review_calls = 0

    async def fake_turn(project_id, card_id, user_text, used_skill_ids=None):
        agent_prompts.append(user_text)
        return "Done."

    async def fake_review(title, desc, diff_text, check_results):
        nonlocal review_calls
        review_calls += 1
        return {
            "passed": False,
            "summary": "Fresh-context review failed/unavailable (empty); flagged for re-check.",
            "issues": ["Fresh-context LLM review error: empty"],
            "review_error": True,
        }

    async def fake_reflect(*args, **kwargs):
        return None

    monkeypatch.setattr(agent, "run_agent_turn", fake_turn)
    monkeypatch.setattr(agent, "_run_fresh_llm_review", fake_review)
    monkeypatch.setattr(agent, "_run_automated_checks", lambda _p: [])
    monkeypatch.setattr(agent, "reflect_and_learn", fake_reflect)
    monkeypatch.setattr(agent.settings, "execution_review_passes", 0)

    await execute_kanban_card(card)

    assert review_calls == 1
    # Only the initial execution turn ran; the gate must NOT feed reviewer errors back to run_agent_turn
    assert len(agent_prompts) == 1
    with get_conn() as conn:
        row = conn.execute("SELECT pre_review_report_json FROM cards WHERE id = ?", (cid,)).fetchone()
    report = json.loads(row["pre_review_report_json"])
    assert report["passed"] is False
    assert report["attempts"] == 1
    assert report["llm_review"]["review_error"] is True


@pytest.mark.asyncio
async def test_pre_review_gate_fixes_failed_checks_without_reviewer_error_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from app import agent

    repo = tmp_path / "repo_gate_check_fail"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute(
            "INSERT INTO projects (name, path, created_at) VALUES (?, ?, ?)",
            ("GateCheckFailProj", str(repo), now),
        ).lastrowid
        cid = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'ready', ?, ?)",
            (pid, "Gate check fail", "Details", now, now),
        ).lastrowid
        card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cid,)).fetchone())

    agent_prompts: list[str] = []
    check_calls = 0

    async def fake_turn(project_id, card_id, user_text, used_skill_ids=None):
        agent_prompts.append(user_text)
        return "Fixed."

    def fake_checks(_p):
        nonlocal check_calls
        check_calls += 1
        if check_calls == 1:
            return [{"name": "pytest", "command": "pytest -q", "passed": False, "output": "AssertionError: boom"}]
        return [{"name": "pytest", "command": "pytest -q", "passed": True, "output": "1 passed"}]

    async def fake_review(title, desc, diff_text, check_results):
        return {
            "passed": False,
            "summary": "Fresh-context review failed/unavailable (empty); flagged for re-check.",
            "issues": ["Fresh-context LLM review error: empty"],
            "review_error": True,
        }

    async def fake_reflect(*args, **kwargs):
        return None

    monkeypatch.setattr(agent, "run_agent_turn", fake_turn)
    monkeypatch.setattr(agent, "_run_fresh_llm_review", fake_review)
    monkeypatch.setattr(agent, "_run_automated_checks", fake_checks)
    monkeypatch.setattr(agent, "reflect_and_learn", fake_reflect)
    monkeypatch.setattr(agent.settings, "execution_review_passes", 0)

    await execute_kanban_card(card)

    assert len(agent_prompts) == 2
    fix_prompt = agent_prompts[1]
    assert "AssertionError: boom" in fix_prompt
    assert "Fresh-context LLM review error" not in fix_prompt
    assert "Code Review Issues:" not in fix_prompt
