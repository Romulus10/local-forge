import asyncio
import json
import re
from pathlib import Path

from .repomap import get_repo_map
from typing import Any

from .db import get_conn, utc_now
from .inbox import create_inbox_item
from .llm import Priority, chat_completion
from .tools import TOOL_DEFINITIONS, execute_tool

# Strictly read-only tools (+ finish_task) for Triage discovery runs
DISCOVERY_TOOLS: list[dict[str, Any]] = [
    t for t in TOOL_DEFINITIONS if t["function"]["name"] in {"list_files", "read_file", "search_code", "finish_task"}
]


def _list_project_paths(root: Path, limit: int = 300) -> list[str]:
    ignore = {".git", "node_modules", "__pycache__", "dist", ".venv", "venv"}
    paths: list[str] = []
    for p in sorted(root.rglob("*")):
        if any(part.startswith(".") or part in ignore for part in p.relative_to(root).parts):
            continue
        if p.is_file():
            paths.append(str(p.relative_to(root)))
            if len(paths) >= limit:
                break
    return paths


def _parse_fallback_tool_call(text: str) -> tuple[str, dict[str, Any]] | None:
    match = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
        name = data.get("name")
        args = data.get("arguments", {})
        if isinstance(args, str):
            args = json.loads(args)
        if name in {"list_files", "read_file", "search_code", "finish_task"}:
            return name, args
    except Exception:
        return None
    return None


def _log_card_message(project_id: int, card_id: int, role: str, content: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO messages (project_id, card_id, role, content, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (project_id, card_id, role, content, utc_now()),
        )
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


async def _emit_card_message(project_id: int, card_id: int, role: str, content: str) -> None:
    msg = _log_card_message(project_id, card_id, role, content)
    from .agent import emit
    await emit({"type": "message", "data": msg})


def _memory_block(project_id: int, query: str) -> str:
    """Relevant project memories (incl. past review feedback) for planning."""
    from .memory import retrieve_context
    ctx = retrieve_context(project_id, query, limit_memories=5, limit_skills=0, max_chars=1200)
    mems = ctx["memories"]
    if not mems:
        return ""
    return "Known project knowledge:\n" + "\n".join(f"- {m['content']}" for m in mems) + "\n\n"


def _clean_plan_text(text: str) -> str:
    """Strip tool-call markup so it never leaks into a saved plan."""
    import re
    t = re.sub(r"<tool_call>.*?(</tool_call>|$)", "", text or "", flags=re.S)
    t = re.sub(r"</?tool_call>|</?think>", "", t).strip()
    if t.startswith("{") and '"name"' in t and '"arguments"' in t:
        return ""
    return t


async def run_triage_discovery(card_id: int) -> dict[str, Any] | None:
    """
    Run a read-only discovery & planning pass on a 'triage' ticket, enrich its description
    with codebase findings and a fleshed-out plan, and advance it to 'breakdown'.
    """
    with get_conn() as conn:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not card or card["status"] != "triage":
            return None
        project_id = card["project_id"]
        title = card["title"]
        original_desc = (card["description"] or "").strip()
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            return None

    project_path = Path(proj["path"])
    files = _list_project_paths(project_path)

    system_msg = (
        f"You are Local Forge's Discovery & Planning Architect for project '{proj['name']}'.\n"
        "You have READ-ONLY tools (search_code, list_files, read_file) and finish_task(summary) to complete Triage.\n"
        "Prefer search_code to find where symbols, routes, or features live across the repo. "
        "list_files only shows one directory at a time—pass a subdirectory path (e.g. 'src/components') to drill down when needed. "
        "Never guess from top-level names alone; read the relevant files.\n"
        "As soon as you have enough context, call finish_task(summary) with a concise, concrete implementation plan "
        "covering: 1) Relevant Files & Current Behavior, 2) Step-by-Step Implementation Plan, and 3) Verification Commands."
    )
    user_msg = (
        f"Ticket: {title}\n"
        f"Initial Details: {original_desc or '(none provided)'}\n\n"
        f"Repo map (files and key symbols, auto-maintained):\n{get_repo_map(project_id, project_path) or chr(10).join(files) or '(empty workspace)'}\n\n"
        f"{_memory_block(project_id, title + ' ' + original_desc)}"
        "Explore any relevant files if needed, then call finish_task with the Discovery & Implementation Plan."
    )

    llm_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]
    await _emit_card_message(project_id, card_id, "user", f"[Triage Prompt]\n{user_msg[:1500]}")

    async def _on_token(delta: str) -> None:
        from .agent import emit
        await emit({"type": "token", "data": {"project_id": project_id, "card_id": card_id, "delta": delta}})

    plan_text = ""
    # Bounded 4-step discovery loop so CPU stays snappy
    for step in range(4):
        use_tools = DISCOVERY_TOOLS if step < 3 else None
        resp = await chat_completion(
            llm_messages,
            temperature=0.15,
            max_tokens=1100,
            tools=use_tools,
            priority=Priority.NORMAL,
            on_token=_on_token,
        )
        choice = resp["choices"][0]["message"]
        content = choice.get("content") or ""
        tool_calls = (choice.get("tool_calls") or []) if use_tools else []

        if not tool_calls and content and use_tools:
            fb = _parse_fallback_tool_call(content)
            if fb:
                tool_calls = [{"id": f"disc_{step}", "function": {"name": fb[0], "arguments": json.dumps(fb[1])}}]

        if not tool_calls:
            plan_text = _clean_plan_text(content)
            break

        finish_tc = next((tc for tc in tool_calls if tc["function"]["name"] == "finish_task"), None)
        if finish_tc is not None:
            raw_args = finish_tc["function"].get("arguments", "{}")
            try:
                f_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                f_args = {}
            summary = _clean_plan_text(str(f_args.get("summary") or ""))
            cleaned_content = _clean_plan_text(content)
            plan_text = summary if len(summary) >= len(cleaned_content) else cleaned_content
            break

        if content.strip():
            await _emit_card_message(project_id, card_id, "assistant", content.strip()[:1500])

        llm_messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            if fn_name not in {"list_files", "read_file", "search_code"}:
                result = f"Error: tool '{fn_name}' is not allowed during read-only Triage discovery."
            else:
                raw_args = tc["function"].get("arguments", "{}")
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    args = {}
                result = await asyncio.to_thread(execute_tool, project_path, fn_name, args)
                await _emit_card_message(project_id, card_id, "tool", f"[triage:{fn_name}] {result[:1200]}")

            llm_messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id", f"call_{step}"),
                "content": result[:2500],
            })

    if not plan_text:
        # Loop ended on tool calls / junk: force a tool-free synthesis from gathered context
        llm_messages.append({"role": "user", "content": (
            "Stop using tools. Using what you've read, write the final report in plain markdown with sections: "
            "Summary, Relevant Files & Current Behavior, Step-by-Step Implementation Plan, Verification Commands, "
            "Risks / Open Questions. Do not emit tool calls.")})
        try:
            resp = await chat_completion(llm_messages, temperature=0.15, max_tokens=1100, tools=None, priority=Priority.NORMAL)
            plan_text = _clean_plan_text(resp["choices"][0]["message"].get("content") or "")
        except Exception:
            plan_text = ""
    if not plan_text:
        read_files = [m["content"][:300] for m in llm_messages if m.get("role") == "tool"]
        plan_text = (
            f"### Summary\n{title}\n\n### Relevant Files\n"
            + "\n".join(f"- {f}" for f in files[:10] or ["(empty workspace)"])
            + "\n\n### Implementation Plan\n1. Implement: " + title
            + "\n2. Verify the change runs and existing tests pass."
            + ("\n\n### Notes from discovery\n" + "\n---\n".join(read_files[:3]) if read_files else "")
        )

    enriched_desc = (
        f"{original_desc}\n\n## Discovery & Implementation Plan\n{plan_text}".strip()
        if original_desc
        else f"## Discovery & Implementation Plan\n{plan_text}"
    )

    now = utc_now()
    with get_conn() as conn:
        current = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not current or current["status"] != "triage":
            return None
        conn.execute(
            "UPDATE cards SET description = ?, status = 'breakdown', updated_at = ? WHERE id = ?",
            (enriched_desc, now, card_id),
        )
        updated_card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone())

    await _emit_card_message(project_id, card_id, "assistant", f"Triage Discovery & Plan completed:\n\n{plan_text}")
    create_inbox_item(
        project_id=project_id,
        card_id=card_id,
        category="triage",
        title=f"Triage Plan Complete: {title}",
        body=f"Discovery and planning finished for ticket #{card_id}. Advancing to Breakdown.\n\n{plan_text}",
    )
    return updated_card


async def decompose_breakdown_card(card_id: int) -> list[dict[str, Any]]:
    """Decompose a ticket ONLY if it is currently in 'breakdown', then move parent and atomic subtasks to 'on_deck'."""
    with get_conn() as conn:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not card or card["status"] != "breakdown":
            return []
        project_id = card["project_id"]
        title = card["title"]
        description = card["description"] or ""
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            return []

    files = _list_project_paths(Path(proj["path"]))

    prompt = (
        "You are an Aider-style task decomposer for a low-RAM, CPU-bound 9B coding agent.\n"
        "Convert the fleshed-out implementation plan below into the SMALLEST POSSIBLE atomic subtasks.\n"
        "Rules:\n"
        "- Each subtask must touch at most 1-2 files and have 1 clear, single-responsibility goal.\n"
        "- Order subtasks sequentially (dependencies first).\n"
        "- Include exact target file paths and a deterministic shell verify_cmd whenever possible.\n\n"
        f"Repo map (files and key symbols):\n{get_repo_map(project_id, Path(proj['path'])) or chr(10).join(files) or '(empty)'}\n\n"
        f"{_memory_block(project_id, title + ' ' + description[:300])}"
        f"Parent Ticket: {title}\n"
        f"Fleshed-Out Plan:\n{description}\n\n"
        "Respond ONLY with a JSON array:\n"
        '[{"title": "short atomic action", "target_files": ["path/file"], "instructions": "exact surgical change", "verify_cmd": "optional command"}]'
    )

    resp = await chat_completion(
        [{"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=1200,
        priority=Priority.NORMAL,
    )
    raw = resp["choices"][0]["message"]["content"] or "[]"
    match = re.search(r"\[.*\]", raw, re.DOTALL)
    try:
        items = json.loads(match.group(0)) if match else []
    except Exception:
        items = []

    if not isinstance(items, list) or not items:
        items = [{"title": title, "target_files": [], "instructions": description or title, "verify_cmd": ""}]

    now = utc_now()
    created: list[dict[str, Any]] = []
    total = len(items)
    with get_conn() as conn:
        # Re-check that the card is still in 'breakdown'
        current = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not current or current["status"] != "breakdown":
            return []

        for idx, item in enumerate(items):
            sub_title = str(item.get("title", f"Step {idx + 1}"))[:80]
            targets = ", ".join(item.get("target_files") or [])
            instr = str(item.get("instructions", ""))
            verify = str(item.get("verify_cmd", ""))
            sub_desc = (
                f"Target files: {targets or 'auto'}\n"
                f"Instructions: {instr}\n"
                + (f"Verify: {verify}" if verify else "")
            ).strip()
            prio = 100 + (total - idx)
            cur = conn.execute(
                """
                INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'on_deck', ?, ?, ?)
                """,
                (project_id, card_id, sub_title, sub_desc, prio, now, now),
            )
            created.append(dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cur.lastrowid,)).fetchone()))

        conn.execute("UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ?", (now, card_id))

    bullets = "\n".join(f"{idx + 1}. {c['title']}" for idx, c in enumerate(created))
    create_inbox_item(
        project_id=project_id,
        card_id=card_id,
        category="breakdown",
        title=f"Breakdown Complete: {title} ({len(created)} atomic subtasks)",
        body=(
            f"Split plan for ticket #{card_id} into {len(created)} atomic subtasks staged in On Deck:\n\n"
            f"{bullets}\n\n"
            "Review and promote subtasks to Ready when you want execution to begin."
        ),
    )

    return created
