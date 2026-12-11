import asyncio
from dataclasses import dataclass, field
import json
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import settings
from .db import add_card_dependency, get_conn, utc_now
from .inbox import create_inbox_item
from .llm import Priority, chat_completion
from .repomap import _iter_files, get_repo_map
from .tools import TOOL_DEFINITIONS, execute_tool

_READ_ONLY_TOOLS = {"list_files", "read_file", "search_code"}
_TRIAGE_TOOLS = _READ_ONLY_TOOLS | {"finish_task"}

# Strictly read-only tools (+ finish_task) for Triage discovery & review passes
DISCOVERY_TOOLS: list[dict[str, Any]] = [
    t for t in TOOL_DEFINITIONS if t["function"]["name"] in _TRIAGE_TOOLS
]

_REQUIRED_PLAN_SECTIONS = (
    "### Overview & Goals\n"
    "### Relevant Files & Current Behavior\n"
    "### Architecture & Implementation Approach\n"
    "### Step-by-Step Implementation Plan\n"
    "### Edge Cases & Risks\n"
    "### Verification & Test Plan"
)


def _list_project_paths(root: Path, limit: int = 300) -> list[str]:
    return [str(p.relative_to(root)) for p in _iter_files(root, limit=limit)]


def _load_project_files_and_map(project_id: int, root: Path, limit: int = 300) -> tuple[list[str], str]:
    """Enumerate project files once (pruning ignored dirs) and build/fetch the cached repo map."""
    raw_files = _iter_files(root)
    files = [str(p.relative_to(root)) for p in raw_files[:limit]]
    repo_map = get_repo_map(project_id, root, files=raw_files)
    return files, repo_map


def _strip_thinking(text: str) -> str:
    """Remove Qwen/reasoning <think>...</think> blocks (including unclosed trailing ones)."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    if "<think>" in cleaned:
        cleaned = cleaned.split("<think>", 1)[0]
    cleaned = cleaned.replace("</think>", "")
    return cleaned.strip()


def _parse_fallback_tool_calls(text: str) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    for match in re.finditer(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text or "", re.DOTALL):
        try:
            data = json.loads(match.group(1))
            name = data.get("name")
            args = data.get("arguments", {})
            if isinstance(args, str):
                args = json.loads(args)
            if name in _TRIAGE_TOOLS and isinstance(args, dict):
                calls.append((name, args))
        except Exception:
            continue
    return calls


def _parse_fallback_tool_call(text: str) -> tuple[str, dict[str, Any]] | None:
    calls = _parse_fallback_tool_calls(text)
    return calls[0] if calls else None


def _clean_plan_text(text: str) -> str:
    """Strip reasoning & tool-call markup, rescuing finish_task summaries if wrapped as a tool call."""
    raw = text or ""
    for fn_name, args in _parse_fallback_tool_calls(raw):
        if fn_name == "finish_task":
            rescued = str(args.get("summary") or "").strip()
            if rescued:
                return _strip_thinking(rescued)

    t = _strip_thinking(raw)
    t = re.sub(r"<tool_call>.*?(</tool_call>|$)", "", t, flags=re.S)
    t = re.sub(r"</?tool_call>", "", t).strip()

    if t.startswith("{") and '"name"' in t and '"arguments"' in t:
        try:
            data = json.loads(t)
            if data.get("name") == "finish_task":
                args = data.get("arguments", {})
                if isinstance(args, str):
                    args = json.loads(args)
                if isinstance(args, dict):
                    rescued = str(args.get("summary") or "").strip()
                    if rescued:
                        return _strip_thinking(rescued)
        except Exception:
            pass
        return ""
    return t


def _is_substantive_plan(text: str, title: str) -> bool:
    """Check whether a generated plan has real detail rather than a stub or bare title."""
    cleaned = (text or "").strip()
    if len(cleaned) < 160:
        return False
    non_empty_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(non_empty_lines) < 3:
        return False
    norm_title = re.sub(r"\W+", "", title.lower())
    norm_body = re.sub(r"\W+", "", cleaned.lower())
    if norm_title and norm_body == norm_title:
        return False
    return True


@dataclass
class _EvidenceLedger:
    """Tracks read-only codebase inspection outputs across triage passes without duplication."""

    entries: list[dict[str, str]] = field(default_factory=list)
    files_read: list[str] = field(default_factory=list)
    searches: list[str] = field(default_factory=list)
    seen_calls: set[str] = field(default_factory=set)

    @staticmethod
    def canonical_key(fn_name: str, args: dict[str, Any]) -> str:
        return f"{fn_name}:{json.dumps(args, sort_keys=True, default=str)}"

    def has_seen(self, fn_name: str, args: dict[str, Any]) -> bool:
        return self.canonical_key(fn_name, args) in self.seen_calls

    def record(self, pass_tag: str, fn_name: str, args: dict[str, Any], output: str) -> None:
        self.seen_calls.add(self.canonical_key(fn_name, args))
        if fn_name == "read_file":
            path = str(args.get("path") or "").strip()
            start = args.get("start_line", 1)
            end = args.get("end_line", 200)
            target = f"{path} (L{start}-L{end})"
            if path and not output.startswith("Error:") and path not in self.files_read:
                self.files_read.append(path)
        elif fn_name == "search_code":
            pattern = str(args.get("pattern") or "")
            scope = str(args.get("path") or ".")
            target = f"pattern={pattern!r} path={scope}"
            if pattern and pattern not in self.searches:
                self.searches.append(pattern)
        else:
            target = str(args.get("path") or ".")

        self.entries.append(
            {
                "pass": pass_tag,
                "tool": fn_name,
                "target": target,
                "output": (output or "").strip()[:6000],
            }
        )

    def format_inventory(self) -> str:
        lines: list[str] = []
        if self.files_read:
            lines.append("Files already read: " + ", ".join(self.files_read))
        else:
            lines.append("Files already read: (none)")
        if self.searches:
            lines.append("Search patterns run: " + ", ".join(repr(s) for s in self.searches))
        return "\n".join(lines)

    def format_for_prompt(self, max_chars: int = 12000, pass_filter: str | None = None) -> str:
        selected = [e for e in self.entries if pass_filter is None or e["pass"] == pass_filter]
        if not selected:
            return "(No files or searches inspected yet.)"

        has_reads = any(e["tool"] == "read_file" for e in selected)
        if has_reads:
            # Drop superseded directory listings once we have actual file reads
            selected = [e for e in selected if e["tool"] != "list_files"]

        # Prioritize read_file (most recent first) over search_code
        reads = [e for e in reversed(selected) if e["tool"] == "read_file"]
        searches = [e for e in selected if e["tool"] != "read_file"]
        ranked = reads + searches

        chunks: list[str] = []
        total = 0
        remaining_entries = len(ranked)
        for e in ranked:
            remaining_budget = max(0, max_chars - total)
            if remaining_budget < 200 and chunks:
                break
            if e["tool"] == "search_code" and has_reads:
                cap = min(500, remaining_budget)
            else:
                cap = max(1200, remaining_budget // max(1, remaining_entries))
            body = e["output"]
            if len(body) > cap:
                body = body[:cap].rstrip() + "\n...(truncated)"
            chunk = f"#### [{e['tool']}] {e['target']}\n{body}"
            if total + len(chunk) > max_chars and chunks:
                break
            chunks.append(chunk)
            total += len(chunk) + 2
            remaining_entries -= 1
        return "\n\n".join(chunks)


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


async def _update_triage_stage(card_id: int, label: str) -> None:
    from .worker import update_current_job_label
    await update_current_job_label(card_id, label)


def _memory_block(project_id: int, query: str) -> str:
    """Relevant project memories (incl. past review feedback) for planning."""
    from .memory import retrieve_context
    ctx = retrieve_context(project_id, query, limit_memories=6, limit_skills=0, max_chars=1600)
    mems = ctx["memories"]
    if not mems:
        return ""
    return "Known project knowledge:\n" + "\n".join(f"- {m['content']}" for m in mems) + "\n\n"


async def _run_readonly_pass(
    *,
    project_id: int,
    card_id: int,
    project_path: Path,
    pass_tag: str,
    system_msg: str,
    user_msg: str,
    max_tool_steps: int,
    ledger: _EvidenceLedger,
    on_token: Callable[[str], Awaitable[None]],
    require_inspection: bool = False,
    finalize_prompt: str | None = None,
) -> str:
    """Run a bounded read-only tool loop (Pass 1 Discovery or Pass 3 Gap Review)."""
    llm_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]
    notes_text = ""
    nudged = False

    for step in range(max_tool_steps):
        resp = await chat_completion(
            llm_messages,
            temperature=0.15,
            max_tokens=1600,
            tools=DISCOVERY_TOOLS,
            priority=Priority.NORMAL,
            on_token=on_token,
        )
        choice = resp["choices"][0]["message"]
        content = choice.get("content") or ""
        tool_calls = list(choice.get("tool_calls") or [])

        if not tool_calls and content:
            fb_calls = _parse_fallback_tool_calls(content)
            if fb_calls:
                tool_calls = [
                    {"id": f"{pass_tag}_{step}_{idx}", "function": {"name": name, "arguments": json.dumps(args)}}
                    for idx, (name, args) in enumerate(fb_calls)
                ]

        if not tool_calls:
            has_pass_entries = any(e["pass"] == pass_tag for e in ledger.entries)
            if require_inspection and not has_pass_entries and not nudged and step + 1 < max_tool_steps:
                nudged = True
                llm_messages.append({"role": "assistant", "content": content})
                llm_messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You have not inspected any files yet. Use search_code or read_file to inspect "
                            "at least 1-2 relevant files before finishing discovery."
                        ),
                    }
                )
                continue
            notes_text = _clean_plan_text(content)
            break

        finish_tc = next((tc for tc in tool_calls if tc["function"]["name"] == "finish_task"), None)
        if finish_tc is not None:
            has_pass_entries = any(e["pass"] == pass_tag for e in ledger.entries)
            if require_inspection and not has_pass_entries and not nudged and step + 1 < max_tool_steps:
                nudged = True
                llm_messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
                for tc in tool_calls:
                    llm_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", f"{pass_tag}_{step}"),
                            "content": (
                                "Inspection required before finishing: use search_code or read_file to read "
                                "at least 1-2 relevant files first, then call finish_task."
                            ),
                        }
                    )
                continue

            raw_args = finish_tc["function"].get("arguments", "{}")
            try:
                f_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                f_args = {}
            summary = _clean_plan_text(str((f_args or {}).get("summary") or ""))
            cleaned_content = _clean_plan_text(content)
            notes_text = summary if len(summary) >= len(cleaned_content) else cleaned_content
            break

        cleaned_thought = _clean_plan_text(content)
        if cleaned_thought:
            await _emit_card_message(project_id, card_id, "assistant", cleaned_thought[:1500])

        llm_messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        prepared: list[tuple[int, dict[str, Any], str, dict[str, Any], str | None]] = []
        pending_indices: list[int] = []
        for idx, tc in enumerate(tool_calls):
            fn_name = tc["function"]["name"]
            if fn_name not in _READ_ONLY_TOOLS:
                prepared.append((idx, tc, fn_name, {}, f"Error: tool '{fn_name}' is not allowed during read-only Triage."))
                continue
            raw_args = tc["function"].get("arguments", "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}
            if ledger.has_seen(fn_name, args):
                prepared.append(
                    (
                        idx,
                        tc,
                        fn_name,
                        args,
                        "Already inspected this exact file/query earlier. Inspect a different file/line range "
                        "or call finish_task with your findings.",
                    )
                )
            else:
                pending_indices.append(len(prepared))
                prepared.append((idx, tc, fn_name, args, None))

        if pending_indices:
            fetched = await asyncio.gather(
                *[
                    asyncio.to_thread(execute_tool, project_path, prepared[i][2], prepared[i][3])
                    for i in pending_indices
                ]
            )
            for i, result in zip(pending_indices, fetched):
                idx, tc, fn_name, args, _ = prepared[i]
                ledger.record(pass_tag, fn_name, args, result)
                await _emit_card_message(
                    project_id,
                    card_id,
                    "tool",
                    f"[triage:{pass_tag}:{fn_name}] {result[:1200]}",
                )
                prepared[i] = (idx, tc, fn_name, args, result)

        for idx, tc, _fn_name, _args, result in prepared:
            llm_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"{pass_tag}_{step}_{idx}"),
                    "content": (result or "")[:5000],
                }
            )

    if not notes_text and finalize_prompt:
        llm_messages.append({"role": "user", "content": finalize_prompt})
        resp = await chat_completion(
            llm_messages,
            temperature=0.15,
            max_tokens=1400,
            tools=None,
            priority=Priority.NORMAL,
            on_token=on_token,
        )
        notes_text = _extract_synthesis_text(resp["choices"][0]["message"])

    return notes_text


def _extract_synthesis_text(msg: dict[str, Any]) -> str:
    content = _clean_plan_text(msg.get("content") or "")
    if content:
        return content
    for tc in msg.get("tool_calls") or []:
        if (tc.get("function") or {}).get("name") == "finish_task":
            raw_args = tc["function"].get("arguments", "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                args = {}
            if isinstance(args, dict):
                rescued = _clean_plan_text(str(args.get("summary") or ""))
                if rescued:
                    return rescued
    return ""


async def _run_synthesis_pass(
    *,
    system_msg: str,
    user_msg: str,
    on_token: Callable[[str], Awaitable[None]],
    max_tokens: int | None = None,
) -> str:
    """Run a clean, tool-free Markdown synthesis or refinement pass."""
    resp = await chat_completion(
        [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.15,
        max_tokens=max_tokens or settings.triage_max_tokens,
        tools=None,
        priority=Priority.NORMAL,
        on_token=on_token,
    )
    return _extract_synthesis_text(resp["choices"][0]["message"])


def _build_evidence_fallback(
    title: str,
    original_desc: str,
    files: list[str],
    ledger: _EvidenceLedger,
    discovery_notes: str,
    critique_notes: str,
) -> str:
    """Last-resort structured plan grounded in whatever evidence/notes were gathered."""
    inspected = ledger.files_read or files[:12]
    file_bullets = "\n".join(f"- `{f}`" for f in inspected) if inspected else "- (empty workspace)"
    parts = [
        f"### Overview & Goals\n{title}" + (f"\n\n{original_desc}" if original_desc else ""),
        f"### Relevant Files & Current Behavior\n{file_bullets}",
    ]
    if discovery_notes:
        parts.append(f"### Discovery Findings\n{discovery_notes}")
    if critique_notes:
        parts.append(f"### Review Notes & Gaps\n{critique_notes}")
    parts.append(
        "### Step-by-Step Implementation Plan\n"
        f"1. Inspect the relevant files listed above and implement: {title}\n"
        "2. Add or update tests covering the new behavior and edge cases.\n"
        "3. Run the project test suite and build/lint checks to verify."
    )
    if ledger.entries:
        parts.append(f"### Inspected Code Excerpts\n{ledger.format_for_prompt(max_chars=2400)}")
    return "\n\n".join(parts)


_PREFETCH_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when", "where",
        "what", "which", "should", "could", "would", "have", "has", "had", "not",
        "are", "was", "were", "been", "being", "will", "can", "all", "any", "but",
        "use", "using", "used", "add", "update", "fix", "make", "get", "set", "new",
    }
)


def _prefetch_ticket_context(
    project_path: Path,
    files: list[str],
    title: str,
    description: str,
    ledger: _EvidenceLedger,
) -> str:
    """Deterministically pre-fetch likely relevant files based on ticket keywords."""
    if not files:
        return ""
    raw_tokens = re.findall(r"[A-Za-z0-9_./-]{3,}", f"{title} {description}")
    keywords: list[str] = []
    seen_kw: set[str] = set()
    for tok in raw_tokens:
        low = tok.lower().strip("./-_")
        if len(low) < 3 or low in _PREFETCH_STOPWORDS or low in seen_kw:
            continue
        seen_kw.add(low)
        keywords.append(tok)

    if not keywords:
        return ""

    # Score files by keyword matches in their path
    scored: list[tuple[int, str]] = []
    for fpath in files:
        low_path = fpath.lower()
        score = sum(2 if kw.lower() in low_path else 0 for kw in keywords[:10])
        if score > 0:
            scored.append((score, fpath))
    scored.sort(key=lambda item: (-item[0], len(item[1])))
    candidate_files = [fpath for _, fpath in scored[:3]]

    # If path matching found fewer than 2 files, run a quick search_code for the top keyword
    if len(candidate_files) < 2 and keywords:
        top_kw = max(keywords[:6], key=lambda k: (1 if "_" in k or "/" in k else 0, len(k)))
        search_res = execute_tool(project_path, "search_code", {"pattern": top_kw, "path": "."})
        ledger.record("prefetch", "search_code", {"pattern": top_kw, "path": "."}, search_res)
        for line in search_res.splitlines():
            m = re.match(r"^([^\s:]+):\d+:", line)
            if m:
                cand = m.group(1)
                if cand in files and cand not in candidate_files:
                    candidate_files.append(cand)
                    if len(candidate_files) >= 3:
                        break

    for fpath in candidate_files[:3]:
        args = {"path": fpath, "start_line": 1, "end_line": 150}
        if not ledger.has_seen("read_file", args):
            out = execute_tool(project_path, "read_file", args)
            ledger.record("prefetch", "read_file", args, out)

    return ledger.format_for_prompt(max_chars=6000, pass_filter="prefetch")


async def run_triage_discovery(card_id: int) -> dict[str, Any] | None:
    """
    Run a 4-pass read-only discovery, drafting, gap-review, and refinement pipeline on a 'triage'
    ticket, enrich its description with thorough implementation notes, and advance it to 'breakdown'.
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
    files, raw_repo_map = await asyncio.to_thread(_load_project_files_and_map, project_id, project_path)
    repo_map = raw_repo_map or "\n".join(files) or "(empty workspace)"
    compact_repo_map = repo_map[:3000]
    memory_block = await asyncio.to_thread(_memory_block, project_id, f"{title} {original_desc}")
    ledger = _EvidenceLedger()
    prefetch_block = await asyncio.to_thread(
        _prefetch_ticket_context, project_path, files, title, original_desc, ledger
    )

    async def _on_token(delta: str) -> None:
        from .agent import emit
        await emit({"type": "token", "data": {"project_id": project_id, "card_id": card_id, "delta": delta}})

    # ------------------------------------------------------------------
    # Pass 1/4: Codebase Discovery (read-only exploration)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 1/4: Discovery")
    pass1_system = (
        f"You are Local Forge's Discovery Architect for project '{proj['name']}' (Triage Pass 1 of 4).\n"
        "Your ONLY job in this pass is to investigate the codebase thoroughly using READ-ONLY tools "
        "(search_code, list_files, read_file) and gather real code context for the ticket.\n"
        "Rules:\n"
        "- Prefer search_code to locate symbols, routes, components, and usages across the repo.\n"
        "- Use read_file to inspect the actual implementations, data models/types, and existing tests or build configs.\n"
        "- Never guess behavior from filenames alone. Do not re-read the exact same line range twice.\n"
        "- Once you have inspected the relevant files, call finish_task(summary) with factual discovery notes "
        "(exact files read, key symbols/functions, how the code currently works, and constraints found)."
    )
    prefetch_section = (
        f"Pre-fetched relevant files (already read; do not re-read these same ranges):\n{prefetch_block}\n\n"
        if prefetch_block
        else ""
    )
    pass1_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {original_desc or '(none provided)'}\n\n"
        f"Repo map (files and key symbols):\n{repo_map}\n\n"
        f"{prefetch_section}"
        f"{memory_block}"
        "Inspect any remaining relevant source files, callers, and test/config files, then call finish_task with your discovery notes."
    )
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        f"[Triage Pass 1/4 · Discovery]\nTicket: {title}\n{original_desc or '(no initial details)'}",
    )
    discovery_notes = await _run_readonly_pass(
        project_id=project_id,
        card_id=card_id,
        project_path=project_path,
        pass_tag="pass1",
        system_msg=pass1_system,
        user_msg=pass1_user,
        max_tool_steps=max(1, settings.triage_discovery_steps),
        ledger=ledger,
        on_token=_on_token,
        require_inspection=bool(files),
    )
    if discovery_notes:
        await _emit_card_message(
            project_id,
            card_id,
            "assistant",
            f"[Triage Pass 1/4 Findings]\n{discovery_notes[:1800]}",
        )

    # ------------------------------------------------------------------
    # Pass 2/4: Technical Analysis & Draft Implementation Plan (tool-free)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 2/4: Drafting Plan")
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        f"[Triage Pass 2/4 · Drafting Implementation Plan]\nSynthesizing plan from {len(ledger.entries)} inspection result(s).",
    )
    pass2_system = (
        f"You are a Senior Staff Software Architect for project '{proj['name']}' (Triage Pass 2 of 4).\n"
        "Write thorough, concrete, well-structured Implementation Notes in plain Markdown.\n"
        "Strict rules:\n"
        "- Respond ONLY in clean Markdown. Do NOT emit tool calls or JSON.\n"
        "- Ground every statement in the actual files and code evidence provided—never invent filenames or symbols.\n"
        "- Do NOT just repeat the ticket title or dump bare filenames. Explain what each relevant file currently does "
        "and exactly what logic, signatures, data flow, API/UI behavior, or tests need to change.\n"
        f"- Use these exact section headings:\n{_REQUIRED_PLAN_SECTIONS}"
    )
    pass2_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {original_desc or '(none provided)'}\n\n"
        f"{memory_block}"
        f"Repo map (compact):\n{compact_repo_map}\n\n"
        f"Discovery Notes (Pass 1):\n{discovery_notes or '(See inspected code evidence below.)'}\n\n"
        f"Codebase Evidence Inspected:\n{ledger.format_for_prompt(max_chars=12000)}\n\n"
        "Write a detailed, concrete draft Implementation Plan covering all 6 required sections:\n"
        "1. Overview & Goals: problem statement, desired behavior, scope boundaries.\n"
        "2. Relevant Files & Current Behavior: specific files, key symbols/functions, and how they currently work.\n"
        "3. Architecture & Implementation Approach: design choices, data flow, interfaces/schemas/UI contracts.\n"
        "4. Step-by-Step Implementation Plan: numbered steps with exact file paths, symbols to edit/add, and specific logic changes.\n"
        "5. Edge Cases & Risks: error handling, backward compatibility, state/concurrency constraints, open questions.\n"
        "6. Verification & Test Plan: exact commands to run (tests, typecheck, lint/build) and specific test cases to add or verify."
    )
    draft_plan = ""
    try:
        draft_plan = await _run_synthesis_pass(
            system_msg=pass2_system,
            user_msg=pass2_user,
            on_token=_on_token,
        )
    except Exception as exc:
        await _emit_card_message(project_id, card_id, "assistant", f"[Triage Pass 2/4 warning] Draft pass failed: {exc}")
        if not discovery_notes and not ledger.entries:
            raise

    if draft_plan:
        await _emit_card_message(
            project_id,
            card_id,
            "assistant",
            f"[Triage Pass 2/4 Draft Plan]\n{draft_plan[:1800]}",
        )

    # ------------------------------------------------------------------
    # Pass 3/4: Plan Critique & Targeted Gap-Check (read-only follow-up)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 3/4: Gap Review")
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        "[Triage Pass 3/4 · Gap Review & Verification]\nAuditing draft for missing callers, types, edge cases, vague steps, or test gaps.",
    )
    pass3_system = (
        f"You are a Principal Engineer reviewing a draft implementation plan for project '{proj['name']}' (Triage Pass 3 of 4).\n"
        "Inspect the draft for gaps before it goes to Breakdown:\n"
        "1. Any uninspected callers, types, schemas, routes, UI components, or test files that the plan touches or depends on.\n"
        "2. Any vague or shallow steps (e.g., 'update X' without specifying exact functions, parameters, or behavior).\n"
        "3. Missing edge cases, error handling, or missing/inaccurate verification commands.\n"
        "You have read-only tools (search_code, read_file, list_files) to check 1-3 missing files if needed. "
        "As soon as you have checked any gaps (or immediately if no more reads are needed), call finish_task(summary) "
        "with a concrete, bulleted critique of specific additions and corrections to fold into the final plan."
    )
    pass3_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {original_desc or '(none provided)'}\n\n"
        f"Inspection Inventory:\n{ledger.format_inventory()}\n\n"
        f"Repo map (compact):\n{repo_map[:2800]}\n\n"
        f"Draft Implementation Plan (Pass 2):\n{(draft_plan or discovery_notes or '(empty draft)')[:7500]}\n\n"
        "Verify any missing files/callers/tests if needed, then call finish_task(summary) with specific critique & enrichment items."
    )
    critique_notes = ""
    try:
        critique_notes = await _run_readonly_pass(
            project_id=project_id,
            card_id=card_id,
            project_path=project_path,
            pass_tag="pass3",
            system_msg=pass3_system,
            user_msg=pass3_user,
            max_tool_steps=max(1, settings.triage_followup_steps),
            ledger=ledger,
            on_token=_on_token,
            require_inspection=False,
            finalize_prompt=(
                "Stop using tools. Write a concise bulleted critique listing specific missing details, "
                "corrections, edge cases, and test commands to fold into the final implementation plan."
            ),
        )
    except Exception as exc:
        await _emit_card_message(project_id, card_id, "assistant", f"[Triage Pass 3/4 warning] Review pass skipped: {exc}")

    if critique_notes:
        await _emit_card_message(
            project_id,
            card_id,
            "assistant",
            f"[Triage Pass 3/4 Critique]\n{critique_notes[:1800]}",
        )

    # ------------------------------------------------------------------
    # Pass 4/4: Final Plan Refinement & Enrichment (tool-free)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 4/4: Refining Plan")
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        "[Triage Pass 4/4 · Finalizing Implementation Notes]\nMerging draft plan, review critique, and follow-up code findings.",
    )
    pass3_evidence = ledger.format_for_prompt(max_chars=6000, pass_filter="pass3")
    has_pass3_reads = any(e["pass"] == "pass3" for e in ledger.entries)
    extra_evidence_block = (
        f"Newly Inspected Code Evidence (Pass 3):\n{pass3_evidence}\n\n"
        if has_pass3_reads
        else (
            f"Key Inspected Code Evidence (Pass 1):\n{ledger.format_for_prompt(max_chars=6000)}\n\n"
            if not _is_substantive_plan(draft_plan, title)
            else ""
        )
    )
    pass4_system = (
        f"You are a Senior Staff Software Architect producing the FINAL authoritative Implementation Notes for project '{proj['name']}' (Triage Pass 4 of 4).\n"
        "Merge the Draft Plan, the Principal Engineer's Review Critique, and any newly inspected code into a single cohesive, "
        "deeply filled-out technical specification ready for Breakdown into atomic coding subtasks.\n"
        "Strict rules:\n"
        "- Respond ONLY in clean Markdown with no preamble ('Here is the updated plan...') and NO tool calls.\n"
        "- Every section must be concrete and substantive: cite exact file paths, function/class/component names, "
        "behavioral changes, data flow, edge cases, and runnable verification commands.\n"
        "- Expand any terse or generic bullet points into explicit implementation guidance.\n"
        f"- Use these exact section headings:\n{_REQUIRED_PLAN_SECTIONS}"
    )
    pass4_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {original_desc or '(none provided)'}\n\n"
        f"Draft Implementation Plan (Pass 2):\n{(draft_plan or discovery_notes or '(no draft produced)')[:8000]}\n\n"
        f"Review Critique & Additions (Pass 3):\n{critique_notes or '(no additional critique notes)'}\n\n"
        f"{extra_evidence_block}"
        "Produce the final, complete, thoroughly filled-out Implementation Plan in clean Markdown."
    )
    final_plan = ""
    try:
        final_plan = await _run_synthesis_pass(
            system_msg=pass4_system,
            user_msg=pass4_user,
            on_token=_on_token,
        )
    except Exception as exc:
        await _emit_card_message(project_id, card_id, "assistant", f"[Triage Pass 4/4 warning] Refinement pass failed: {exc}")

    # ------------------------------------------------------------------
    # Select the richest valid plan (never regress from a good draft!)
    # ------------------------------------------------------------------
    plan_text = ""
    if _is_substantive_plan(final_plan, title):
        plan_text = final_plan
    elif _is_substantive_plan(draft_plan, title):
        plan_text = draft_plan
        if critique_notes and len(critique_notes) > 40:
            plan_text = f"{draft_plan}\n\n### Review Notes & Follow-Up Considerations\n{critique_notes}"
    else:
        candidates = [c for c in (final_plan, draft_plan, discovery_notes) if c.strip()]
        if candidates:
            plan_text = max(candidates, key=len)

    if not plan_text:
        plan_text = _build_evidence_fallback(
            title=title,
            original_desc=original_desc,
            files=files,
            ledger=ledger,
            discovery_notes=discovery_notes,
            critique_notes=critique_notes,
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
        body=f"Multi-pass discovery and planning finished for ticket #{card_id}. Advancing to Breakdown.\n\n{plan_text}",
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

    project_path = Path(proj["path"])
    files, raw_repo_map = await asyncio.to_thread(_load_project_files_and_map, project_id, project_path)
    repo_map = raw_repo_map or "\n".join(files) or "(empty)"
    memory_block = await asyncio.to_thread(_memory_block, project_id, title + " " + description[:300])

    prompt = (
        "You are an Aider-style task decomposer for a low-RAM, CPU-bound 9B coding agent.\n"
        "Convert the fleshed-out implementation plan below into the SMALLEST POSSIBLE atomic subtasks.\n"
        "Rules:\n"
        "- Each subtask must touch at most 1-2 files and have 1 clear, single-responsibility goal.\n"
        "- Order subtasks sequentially (dependencies first).\n"
        "- Include exact target file paths and a deterministic shell verify_cmd whenever possible.\n"
        "- If a subtask depends on earlier subtasks, list their 0-based indices in \"depends_on\" (e.g. [0]).\n\n"
        f"Repo map (files and key symbols):\n{repo_map}\n\n"
        f"{memory_block}"
        f"Parent Ticket: {title}\n"
        f"Fleshed-Out Plan:\n{description}\n\n"
        "Respond ONLY with a JSON array:\n"
        '[{"title": "short atomic action", "target_files": ["path/file"], "instructions": "exact surgical change", "verify_cmd": "optional command", "depends_on": [0]}]'
    )

    resp = await chat_completion(
        [{"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=2560,
        priority=Priority.NORMAL,
    )
    raw = _strip_thinking(resp["choices"][0]["message"]["content"] or "[]")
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
            prio = card["priority"]
            cur = conn.execute(
                """
                INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'on_deck', ?, ?, ?)
                """,
                (project_id, card_id, sub_title, sub_desc, prio, now, now),
            )
            created.append(dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cur.lastrowid,)).fetchone()))

        for idx, item in enumerate(items):
            deps = item.get("depends_on") or []
            if isinstance(deps, list):
                for dep_idx in deps:
                    if isinstance(dep_idx, int) and 0 <= dep_idx < len(created) and dep_idx != idx:
                        try:
                            add_card_dependency(conn, created[idx]["id"], created[dep_idx]["id"])
                        except ValueError:
                            pass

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
