import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.planner import decompose_breakdown_card, run_triage_discovery


@pytest.mark.asyncio
async def test_triage_discovery_to_breakdown_to_on_deck_and_promote(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (proj / "test_app.py").write_text("from app import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n", encoding="utf-8")

    observed_passes: list[str] = []

    async def fake_chat(messages, tools=None, **kwargs):
        sys_prompt = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        user_prompt = messages[-1]["content"] if messages else ""

        # Pass 1: Codebase Discovery (read-only tools)
        if "Triage Pass 1 of 4" in sys_prompt:
            if not any(m.get("role") == "tool" for m in messages):
                observed_passes.append("pass1_read")
                return {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "disc_1",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps({"path": "app.py", "start_line": 1, "end_line": 20}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            observed_passes.append("pass1_finish")
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "disc_done",
                                    "function": {
                                        "name": "finish_task",
                                        "arguments": json.dumps({
                                            "summary": "app.py defines greet() returning 'hi' with no parameters."
                                        }),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }

        # Pass 2: Draft Implementation Plan (tool-free, fresh context)
        if "Triage Pass 2 of 4" in sys_prompt:
            assert tools is None
            assert "def greet():" in user_prompt
            observed_passes.append("pass2_draft")
            return {
                "choices": [
                    {
                        "message": {
                            "content": (
                                "### Overview & Goals\nAdd name parameter to greet() while keeping backward compatibility.\n\n"
                                "### Relevant Files & Current Behavior\n- `app.py`: `greet()` takes no arguments and returns `'hi'`.\n\n"
                                "### Architecture & Implementation Approach\nDefault `name: str | None = None` so existing callers still work.\n\n"
                                "### Step-by-Step Implementation Plan\n1. Update `greet(name: str | None = None)` in `app.py`.\n\n"
                                "### Edge Cases & Risks\n- Empty or whitespace-only name strings.\n\n"
                                "### Verification & Test Plan\n- Run `pytest`."
                            )
                        }
                    }
                ]
            }

        # Pass 3: Gap Review & Follow-up Inspection (read-only tools)
        if "Triage Pass 3 of 4" in sys_prompt:
            if not any(m.get("role") == "tool" for m in messages):
                observed_passes.append("pass3_followup_read")
                return {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "rev_1",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps({"path": "test_app.py", "start_line": 1, "end_line": 20}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            observed_passes.append("pass3_finish")
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "rev_done",
                                    "function": {
                                        "name": "finish_task",
                                        "arguments": json.dumps({
                                            "summary": "- Update test_app.py to add test_greet_with_name() covering explicit name and blank string."
                                        }),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }

        # Pass 4: Devil's Advocate Review
        if "Triage Pass 4 of 5" in sys_prompt:
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc_da_1",
                            "function": {
                                "name": "finish_task",
                                "arguments": '{"summary": "Checked edge cases and breaking changes; no blockers."}',
                            },
                        }],
                    }
                }]
            }

        # Pass 5: Final Refined Plan (tool-free, fresh context)
        if "Triage Pass 5 of 5" in sys_prompt:
            assert tools is None
            if "Continue the Markdown plan" in user_prompt:
                assert kwargs["max_tokens"] == 4096
                observed_passes.append("pass4_continue")
                return {
                    "choices": [{"message": {
                        "content": "### Additional Verification\n- Confirm both named and blank inputs preserve the public function behavior.",
                        "finish_reason": "stop",
                    }}]
                }
            assert "test_app.py" in user_prompt
            assert "test_greet_with_name" in user_prompt
            assert kwargs["max_tokens"] == 6144
            observed_passes.append("pass4_final")
            return {
                "choices": [
                    {
                        "message": {
                            "finish_reason": "length",
                            "content": (
                                "### Overview & Goals\nExtend `greet` in `app.py` to accept an optional `name` parameter while preserving existing no-arg behavior.\n\n"
                                "### Relevant Files & Current Behavior\n"
                                "- `app.py`: `greet()` takes no arguments and returns `'hi'`.\n"
                                "- `test_app.py`: `test_greet()` asserts `greet() == 'hi'`.\n\n"
                                "### Architecture & Implementation Approach\n"
                                "Change signature to `def greet(name: str | None = None) -> str:` and strip whitespace before formatting `f'hi, {clean}'`.\n\n"
                                "### Step-by-Step Implementation Plan\n"
                                "1. In `app.py`, update `greet(name: str | None = None) -> str` to return `'hi'` when `name` is None/blank and `f'hi, {name.strip()}'` otherwise.\n"
                                "2. In `test_app.py`, keep `test_greet()` passing and add `test_greet_with_name()` for named and whitespace inputs.\n\n"
                                "### Edge Cases & Risks\n- Whitespace-only strings should fall back to `'hi'`.\n\n"
                                "### Verification & Test Plan\n- Run `pytest test_app.py` and `python3 -m py_compile app.py`."
                            )
                        }
                    }
                ]
            }

        # Breakdown: splits plan into atomic subtasks (with <think> block to test stripping)
        observed_passes.append("breakdown")
        return {
            "choices": [
                {
                    "message": {
                        "content": "<think>Split into [2] atomic steps.</think>\n" + json.dumps(
                            [
                                {
                                    "title": "Update greet signature in app.py",
                                    "target_files": ["app.py"],
                                    "instructions": "Add optional name parameter to greet()",
                                    "verify_cmd": "python3 -m py_compile app.py",
                                }
                            ]
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("app.planner.chat_completion", fake_chat)

    client = TestClient(app)

    # Backlog tickets are ignored by both Triage and Breakdown
    backlog_card = client.post("/api/projects/1/cards", json={"title": "Raw idea", "status": "backlog"}).json()
    assert await run_triage_discovery(backlog_card["id"]) is None
    assert await decompose_breakdown_card(backlog_card["id"]) == []

    # Add to Triage -> run_triage_discovery runs all 4 passes, enriches description, and moves card to 'breakdown'
    triage_card = client.post("/api/projects/1/plan", json={"title": "Big feature", "description": "Initial note"}).json()
    assert triage_card["status"] == "triage"

    # Breakdown must NOT run while card is still in 'triage'
    assert await decompose_breakdown_card(triage_card["id"]) == []

    enriched = await run_triage_discovery(triage_card["id"])
    assert enriched is not None
    assert enriched["status"] == "breakdown"
    assert "## Discovery & Implementation Plan" in enriched["description"]
    assert "Initial note" in enriched["description"]
    assert "test_greet_with_name" in enriched["description"]
    assert "### Architecture & Implementation Approach" in enriched["description"]
    assert observed_passes == [
        "pass1_read",
        "pass1_finish",
        "pass2_draft",
        "pass3_followup_read",
        "pass3_finish",
        "pass4_final",
        "pass4_continue",
    ]
    assert "### Additional Verification" in enriched["description"]

    # Breakdown splits the fleshed-out plan into atomic subtasks and moves parent + subtasks to 'on_deck'
    children = await decompose_breakdown_card(triage_card["id"])
    assert len(children) == 1
    assert children[0]["parent_card_id"] == triage_card["id"]
    assert children[0]["status"] == "on_deck"
    assert "Target files: app.py" in children[0]["description"]

    cards = client.get("/api/projects/1/cards").json()
    parent_on_deck = next(c for c in cards if c["id"] == triage_card["id"])
    assert parent_on_deck["status"] == "on_deck"

    # Promoting subtasks moves children to 'ready' while parent stays in 'on_deck'
    prom = client.post(f"/api/cards/{triage_card['id']}/promote-subtasks")
    assert prom.status_code == 200
    assert prom.json()["promoted"] == 1

    cards_after = client.get("/api/projects/1/cards").json()
    parent_still = next(c for c in cards_after if c["id"] == triage_card["id"])
    child_ready = next(c for c in cards_after if c["id"] == children[0]["id"])
    assert parent_still["status"] == "on_deck"
    assert child_ready["status"] == "ready"


def test_mindmap_file_edit_diff_and_review(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "main.py").write_text("def foo():\n    return 1\n", encoding="utf-8")

    client = TestClient(app)
    mm = client.get("/api/projects/1/mindmap")
    assert mm.status_code == 200
    names = [c["name"] for c in mm.json()["root"]["children"]]
    assert "main.py" in names

    put_res = client.put("/api/projects/1/file", json={"path": "main.py", "content": "def foo():\n    return 2\n"})
    assert put_res.status_code == 200
    assert "return 2" in (proj / "main.py").read_text(encoding="utf-8")

    card = client.post("/api/projects/1/cards", json={"title": "Reviewable", "status": "reviewing"}).json()
    diff_res = client.get(f"/api/cards/{card['id']}/diff")
    assert diff_res.status_code == 200
    assert any(f["path"] == "main.py" for f in diff_res.json()["files"])

    rev = client.post(
        f"/api/cards/{card['id']}/review",
        json={"comments": [{"file_path": "main.py", "line_number": 2, "comment": "Return 42 instead"}], "approve": False},
    )
    assert rev.status_code == 200
    children = rev.json()["created_children"]
    assert len(children) == 1
    assert children[0]["parent_card_id"] == card["id"]
    assert children[0]["status"] == "on_deck"
    assert "[Review] main.py:2" in children[0]["title"]

    approve = client.post(f"/api/cards/{card['id']}/review", json={"comments": [], "approve": True})
    assert approve.status_code == 200
    cards = client.get("/api/projects/1/cards").json()
    parent_after = next(c for c in cards if c["id"] == card["id"])
    assert parent_after["status"] == "shipping"


def test_any_task_can_be_shipped_regardless_of_subtasks() -> None:
    from app.db import get_conn, utc_now

    client = TestClient(app)
    now = utc_now()
    with get_conn() as conn:
        parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, status, created_at, updated_at) VALUES (1, 'Parent', 'reviewing', ?, ?)",
            (now, now),
        ).lastrowid
        child_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, status, created_at, updated_at) VALUES (1, ?, 'Subtask', 'reviewing', ?, ?)",
            (parent_id, now, now),
        ).lastrowid

    child_ship = client.patch(f"/api/cards/{child_id}", json={"status": "shipping"})
    parent_ship = client.patch(f"/api/cards/{parent_id}", json={"status": "shipping"})

    assert child_ship.status_code == 200
    assert child_ship.json()["status"] == "shipping"
    assert parent_ship.status_code == 200
    assert parent_ship.json()["status"] == "shipping"


def test_parent_can_ship_while_any_subtask_is_incomplete() -> None:
    from app.db import get_conn, utc_now

    client = TestClient(app)
    now = utc_now()
    with get_conn() as conn:
        parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, status, created_at, updated_at) VALUES (1, 'Parent', 'reviewing', ?, ?)",
            (now, now),
        ).lastrowid
        conn.executemany(
            "INSERT INTO cards (project_id, parent_card_id, title, status, created_at, updated_at) VALUES (1, ?, ?, ?, ?, ?)",
            [(parent_id, "Done child", "done", now, now), (parent_id, "Open child", "reviewing", now, now)],
        )

    response = client.patch(f"/api/cards/{parent_id}", json={"status": "shipping"})
    assert response.status_code == 200
    assert response.json()["status"] == "shipping"


def test_work_queue_orders_single_file(tmp_path, monkeypatch):
    from app import agent
    from app.db import get_conn, utc_now, init_db
    init_db()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('q', ?, ?)", (str(tmp_path), now)).lastrowid
        for t, st in [("a", "ready"), ("b", "triage"), ("c", "breakdown"), ("d", "backlog")]:
            conn.execute("INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                         (pid, t, "", st, now, now))
    q = agent.get_work_queue()
    assert q["current"] is None
    assert [p["stage"] for p in q["pending"]] == ["ready", "triage", "breakdown"]
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (pid, "urgent-triage", "", "triage", 4, now, now),
        )
    q2 = agent.get_work_queue()
    assert [p["title"] for p in q2["pending"]] == ["urgent-triage", "a", "b", "c"]
    assert [p["position"] for p in q["pending"]] == [1, 2, 3]


def test_recover_interrupted_in_progress_cards(tmp_path):
    from app import agent
    from app.db import get_conn, utc_now, init_db
    init_db()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('r', ?, ?)", (str(tmp_path), now)).lastrowid
        a = conn.execute("INSERT INTO cards (project_id, title, description, status, run_attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                         (pid, "fresh", "", "in_progress", 1, now, now)).lastrowid
        b = conn.execute("INSERT INTO cards (project_id, title, description, status, run_attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                         (pid, "stuck", "", "in_progress", 3, now, now)).lastrowid
    agent.recover_interrupted_work()
    with get_conn() as conn:
        assert conn.execute("SELECT status FROM cards WHERE id=?", (a,)).fetchone()["status"] == "ready"
        assert conn.execute("SELECT status FROM cards WHERE id=?", (b,)).fetchone()["status"] == "on_deck"


@pytest.mark.asyncio
async def test_next_job_picks_up_triage_card(tmp_path):
    from app import agent
    from app.db import get_conn, utc_now, init_db
    init_db()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('nj', ?, ?)", (str(tmp_path), now)).lastrowid
        cid = conn.execute("INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                           (pid, "triage-job", "", "triage", now, now)).lastrowid
    job = await agent._next_job()
    assert job is not None
    assert job["card"]["id"] == cid
    assert job["stage"] == "triage"


@pytest.mark.asyncio
async def test_triage_stops_immediately_on_finish_task(tmp_path, monkeypatch):
    """finish_task exits Pass 1 and Pass 3 immediately without burning extra discovery/review steps."""
    from app import planner
    from app.db import get_conn, utc_now, init_db
    init_db()
    empty_proj = tmp_path / "empty_proj"
    empty_proj.mkdir()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('ft', ?, ?)", (str(empty_proj), now)).lastrowid
        cid = conn.execute("INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                           (pid, "Finish early", "", "triage", now, now)).lastrowid

    calls = 0

    async def fake_chat(messages, tools=None, **kwargs):
        nonlocal calls
        calls += 1
        if tools is not None:
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": f"tc{calls}",
                            "function": {
                                "name": "finish_task",
                                "arguments": '{"summary": "Discovery/review complete with concise findings."}',
                            },
                        }],
                    }
                }]
            }
        return {
            "choices": [{
                "message": {
                    "content": (
                        "### Overview & Goals\nImplement Finish early feature cleanly.\n\n"
                        "### Relevant Files & Current Behavior\n- Workspace is currently empty.\n\n"
                        "### Step-by-Step Implementation Plan\n1. Do the thing\n2. Verify the output."
                    )
                }
            }]
        }

    monkeypatch.setattr(planner, "chat_completion", fake_chat)
    res = await planner.run_triage_discovery(cid)
    # Exactly 1 call per pass (Pass 1, Pass 2, Pass 3, Pass 4, Pass 5) — no wasted extra tool iterations
    assert calls == 5
    assert res is not None
    assert res["status"] == "breakdown"
    assert "1. Do the thing" in res["description"]


@pytest.mark.asyncio
async def test_triage_nudges_inspection_and_dedupes_repeated_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import planner
    from app.db import get_conn, utc_now

    proj = tmp_path / "projects" / "demo"
    (proj / "service.py").write_text("def compute(x):\n    return x + 1\n", encoding="utf-8")
    now = utc_now()
    with get_conn() as conn:
        cid = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (1, 'Multiply in compute', '', 'triage', ?, ?)",
            (now, now),
        ).lastrowid

    pass1_step = 0
    saw_nudge = False
    saw_dedupe_hint = False

    async def fake_chat(messages, tools=None, **kwargs):
        nonlocal pass1_step, saw_nudge, saw_dedupe_hint
        sys_prompt = messages[0]["content"] if messages else ""
        if "Triage Pass 1 of 4" in sys_prompt:
            pass1_step += 1
            if pass1_step == 1:
                # Model tries to finish immediately without reading any file
                return {
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "id": "premature_finish",
                                "function": {"name": "finish_task", "arguments": '{"summary": "Just update service.py"}'},
                            }],
                        }
                    }]
                }
            if pass1_step == 2:
                # Should receive inspection-required nudge as tool response
                saw_nudge = any("Inspection required before finishing" in (m.get("content") or "") for m in messages if m.get("role") == "tool")
                return {
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "id": "read_1",
                                "function": {"name": "read_file", "arguments": json.dumps({"path": "service.py"})},
                            }],
                        }
                    }]
                }
            if pass1_step == 3:
                # Repeat exact same read_file call to verify deduplication
                return {
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "id": "read_dup",
                                "function": {"name": "read_file", "arguments": json.dumps({"path": "service.py"})},
                            }],
                        }
                    }]
                }
            saw_dedupe_hint = any("Already inspected this exact file/query earlier" in (m.get("content") or "") for m in messages if m.get("role") == "tool")
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "done_1",
                            "function": {"name": "finish_task", "arguments": '{"summary": "Read service.py: compute(x) returns x + 1."}'},
                        }],
                    }
                }]
            }

        if "Triage Pass 3 of 4" in sys_prompt:
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "done_3",
                            "function": {"name": "finish_task", "arguments": '{"summary": "- Add unit test for negative inputs."}'},
                        }],
                    }
                }]
            }

        return {
            "choices": [{
                "message": {
                    "content": (
                        "### Overview & Goals\nUpdate `compute(x)` in `service.py` to support multiplication.\n\n"
                        "### Relevant Files & Current Behavior\n- `service.py`: `compute(x)` currently returns `x + 1`.\n\n"
                        "### Step-by-Step Implementation Plan\n1. Update `compute(x, factor=1)` in `service.py` to multiply before adding.\n2. Verify negative inputs.\n\n"
                        "### Verification & Test Plan\n- Run `pytest`."
                    )
                }
            }]
        }

    monkeypatch.setattr(planner, "chat_completion", fake_chat)
    res = await planner.run_triage_discovery(cid)
    assert res is not None
    assert saw_nudge is True
    assert saw_dedupe_hint is True
    assert "service.py" in res["description"]


@pytest.mark.asyncio
async def test_triage_preserves_substantive_draft_when_refinement_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import planner
    from app.db import get_conn, utc_now

    proj = tmp_path / "projects" / "demo"
    (proj / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    now = utc_now()
    with get_conn() as conn:
        cid = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (1, 'Expose config value', '', 'triage', ?, ?)",
            (now, now),
        ).lastrowid

    draft_body = (
        "### Overview & Goals\nExpose `VALUE` through an accessor function so callers can override it in tests.\n\n"
        "### Relevant Files & Current Behavior\n- `core.py`: defines module constant `VALUE = 1`.\n\n"
        "### Architecture & Implementation Approach\nAdd `get_value()` reading env override with fallback to `VALUE`.\n\n"
        "### Step-by-Step Implementation Plan\n1. Add `get_value() -> int` in `core.py`.\n\n"
        "### Verification & Test Plan\n- Run `python3 -c 'import core; assert core.get_value() == 1'`."
    )

    async def fake_chat(messages, tools=None, **kwargs):
        sys_prompt = messages[0]["content"] if messages else ""
        if "Triage Pass 1 of 4" in sys_prompt:
            if not any(m.get("role") == "tool" for m in messages):
                return {
                    "choices": [{"message": {"content": "", "tool_calls": [
                        {"id": "r1", "function": {"name": "read_file", "arguments": '{"path": "core.py"}'}}
                    ]}}]
                }
            return {
                "choices": [{"message": {"content": "", "tool_calls": [
                    {"id": "f1", "function": {"name": "finish_task", "arguments": '{"summary": "core.py sets VALUE = 1."}'}}
                ]}}]
            }
        if "Triage Pass 2 of 4" in sys_prompt:
            return {"choices": [{"message": {"content": f"<think>Drafting carefully...</think>\n{draft_body}"}}]}
        if "Triage Pass 3 of 4" in sys_prompt:
            return {
                "choices": [{"message": {"content": "", "tool_calls": [
                    {"id": "f3", "function": {"name": "finish_task", "arguments": '{"summary": "- Validate non-integer env var raises ValueError with clear message."}'}}
                ]}}]
            }
        # Pass 4 produces only unclosed thinking (simulating max_tokens exhaustion)
        return {"choices": [{"message": {"content": "<think>I am still thinking and ran out of tokens..."}}]}

    monkeypatch.setattr(planner, "chat_completion", fake_chat)
    res = await planner.run_triage_discovery(cid)
    assert res is not None
    assert res["status"] == "breakdown"
    # Preserved Pass 2's rich draft + Pass 3 critique rather than bare title + file list!
    assert "Expose `VALUE` through an accessor function" in res["description"]
    assert "Validate non-integer env var" in res["description"]
    assert "<think>" not in res["description"]


def test_clean_plan_text_strips_think_and_rescues_finish_task() -> None:
    from app.planner import _clean_plan_text

    # Strips closed <think> blocks
    assert _clean_plan_text("<think>internal reasoning</think>\n### Overview\nReal plan") == "### Overview\nReal plan"
    # Strips unclosed trailing <think>
    assert _clean_plan_text("<think>cut off mid-thought") == ""
    # Rescues finish_task summary emitted inside <tool_call>
    wrapped = '<think>done</think><tool_call>{"name": "finish_task", "arguments": {"summary": "### Plan\\nDetailed steps"}}</tool_call>'
    assert _clean_plan_text(wrapped) == "### Plan\nDetailed steps"
    # Strips non-finish tool calls
    assert _clean_plan_text('<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>') == ""


def test_list_all_cards_across_projects(tmp_path: Path) -> None:
    client = TestClient(app)
    p2 = client.post("/api/projects", json={"name": "beta-service"}).json()

    c1 = client.post("/api/projects/1/cards", json={"title": "Demo task", "status": "in_progress", "priority": 2}).json()
    c2 = client.post(f"/api/projects/{p2['id']}/cards", json={"title": "Beta task", "status": "reviewing", "priority": 5}).json()

    resp = client.get("/api/cards")
    assert resp.status_code == 200
    all_cards = resp.json()
    by_id = {c["id"]: c for c in all_cards}
    assert c1["id"] in by_id and c2["id"] in by_id
    assert by_id[c1["id"]]["project_name"] == "demo"
    assert by_id[c2["id"]]["project_name"] == "beta-service"
    # Higher priority card appears first
    ids = [c["id"] for c in all_cards]
    assert ids.index(c2["id"]) < ids.index(c1["id"])

    filtered = client.get(f"/api/cards?project_id={p2['id']}").json()
    assert [c["id"] for c in filtered] == [c2["id"]]
    assert filtered[0]["project_name"] == "beta-service"
