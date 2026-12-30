import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import settings
from .inbox import create_inbox_item

_STUB_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("TODO/FIXME/XXX comment", re.compile(r"(?:#|//|/\*)\s*(?:TODO|FIXME|XXX)\b", re.IGNORECASE)),
    ("NotImplementedError", re.compile(r"\braise\s+NotImplementedError\b")),
    ("bare pass body", re.compile(r"^\s*pass\s*(?:#.*)?$")),
    ("bare ellipsis (...) body", re.compile(r"^\s*\.\.\.\s*(?:#.*)?$")),
]


def scan_stubs_in_text(text: str, rel_path: str = "") -> list[str]:
    """Return a list of stub/incomplete-code warnings found in added/edited text."""
    warnings: list[str] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        for label, pattern in _STUB_PATTERNS:
            if pattern.search(line):
                loc = f"{rel_path}:{idx}" if rel_path else f"line {idx}"
                warnings.append(f"{loc}: {label} ({line.strip()[:80]})")
                break
    return warnings


def _post_edit_check(target: Path, rel_path: str) -> str:
    """Run fast deterministic syntax/JSON/stub checks after a file edit."""
    issues: list[str] = []
    suffix = target.suffix.lower()
    if suffix == ".py":
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "py_compile", str(target)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout).strip()[:400]
                issues.append(f"Python syntax error: {err}")
        except Exception as exc:
            issues.append(f"py_compile check failed: {exc}")
    elif suffix == ".json":
        try:
            json.loads(target.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            issues.append(f"JSON syntax error: {exc}")
    elif suffix in {".js", ".mjs", ".cjs"}:
        if shutil.which("node"):
            try:
                proc = subprocess.run(
                    ["node", "--check", str(target)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout).strip()[:400]
                    issues.append(f"JavaScript syntax error: {err}")
            except Exception as exc:
                issues.append(f"node --check failed: {exc}")
    elif suffix in {".ts", ".tsx", ".mts", ".cts"}:
        if shutil.which("tsc"):
            try:
                proc = subprocess.run(
                    ["tsc", "--noEmit", "--skipLibCheck", str(target)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout).strip()[:400]
                    issues.append(f"TypeScript check error: {err}")
            except Exception as exc:
                issues.append(f"tsc check failed: {exc}")
    elif suffix == ".go":
        if shutil.which("gofmt"):
            try:
                proc = subprocess.run(
                    ["gofmt", "-e", str(target)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout).strip()[:400]
                    issues.append(f"Go syntax error: {err}")
            except Exception as exc:
                issues.append(f"gofmt check failed: {exc}")
    elif suffix == ".rs":
        if shutil.which("rustc"):
            try:
                proc = subprocess.run(
                    ["rustc", "--crate-type", "lib", "--emit=metadata", "-o", os.devnull, str(target)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout).strip()[:400]
                    issues.append(f"Rust check error: {err}")
            except Exception as exc:
                issues.append(f"rustc check failed: {exc}")

    try:
        content = target.read_text(encoding="utf-8", errors="replace")
        stub_hits = scan_stubs_in_text(content, rel_path)
        if stub_hits:
            issues.append("Stubs/placeholders detected: " + "; ".join(stub_hits[:5]))
    except Exception:
        pass

    if not issues:
        return ""
    return "\n[POST-EDIT WARNING — fix before finishing]:\n- " + "\n- ".join(issues)

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files and subdirectories in a single directory (non-recursive). Prefer search_code to find files or symbols across the repo; pass a subdirectory path (e.g. 'src/components') to drill down.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative directory path (default '.')"}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read lines from a file in the project workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "start_line": {"type": "integer", "description": "1-indexed start line (default 1)"},
                    "end_line": {"type": "integer", "description": "1-indexed end line (default 200)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_in_file",
            "description": "Surgically replace an exact block of text in an existing file. Prefer this over write_file when modifying existing files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "search": {"type": "string", "description": "Exact existing lines/text to find (must match uniquely)"},
                    "replace": {"type": "string", "description": "Replacement lines/text"},
                },
                "required": ["path", "search", "replace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create a new file or overwrite an entire file in the project workspace (use replace_in_file for partial edits).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "content": {"type": "string", "description": "Full file content"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Search for a regex/text pattern in the project using ripgrep.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Search pattern"},
                    "path": {"type": "string", "description": "Relative path (default '.')"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command inside the project workspace (default 120s timeout).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute"}
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish_task",
            "description": "Call this as soon as you have finished the current phase (in Triage discovery/review, pass your findings or critique notes; in Execution, pass a concise summary of changes and verification).",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Findings/notes (for Triage) or completion summary (for Execution)."},
                },
                "required": ["summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_inbox_report",
            "description": "Send a structured report, blocker alert, or status update to the user's global Inbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short report subject"},
                    "body": {"type": "string", "description": "Detailed report or blocker summary"},
                    "category": {
                        "type": "string",
                        "description": "Category: 'report', 'blocker', or 'question' (default 'report')",
                    },
                },
                "required": ["title", "body"],
            },
        },
    },
]


def _worktree_main_root(worktree_root: Path) -> Path | None:
    git_entry = worktree_root / ".git"
    if not git_entry.is_file():
        return None
    try:
        content = git_entry.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        return None
    gitdir = Path(content.split(":", 1)[1].strip())
    if not gitdir.is_absolute():
        gitdir = (worktree_root / gitdir).resolve()
    else:
        gitdir = gitdir.resolve()
    # Standard git worktree gitdir: <main_repo>/.git/worktrees/<name>
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return gitdir.parent.parent.parent
    return None


def _resolve_safe(project_root: Path, rel_path: str) -> Path:
    root = project_root.resolve()
    candidate = Path(rel_path)
    target = (root / candidate).resolve()
    if target == root or root in target.parents:
        if (
            not candidate.is_absolute()
            and not target.exists()
            and len(candidate.parts) > 1
            and candidate.parts[0] == root.name
        ):
            stripped = Path(*candidate.parts[1:])
            stripped_target = (root / stripped).resolve()
            if (stripped_target == root or root in stripped_target.parents) and (
                stripped_target.exists() or stripped_target.parent.exists()
            ):
                return stripped_target
        return target
    if candidate.is_absolute():
        main_root = _worktree_main_root(root)
        if main_root is not None:
            resolved_candidate = candidate.resolve()
            if resolved_candidate == main_root or main_root in resolved_candidate.parents:
                mapped = (root / resolved_candidate.relative_to(main_root)).resolve()
                if mapped == root or root in mapped.parents:
                    return mapped
    raise ValueError(f"Path '{rel_path}' escapes project workspace")


def execute_tool(
    project_root: Path,
    name: str,
    args: dict[str, Any],
    project_id: int | None = None,
    card_id: int | None = None,
) -> str:
    try:
        if name == "send_inbox_report":
            if project_id is None:
                return "Error: send_inbox_report requires an active project."
            cat = str(args.get("category") or "report").strip().lower()
            item = create_inbox_item(
                project_id=project_id,
                card_id=card_id,
                category=cat,
                title=str(args["title"]).strip()[:140],
                body=str(args["body"]).strip(),
            )
            return f"Dispatched Inbox report #{item['id']}: {item['title']}"

        if name == "list_files":
            target = _resolve_safe(project_root, args.get("path", "."))
            if not target.exists():
                return f"Error: path does not exist: {args.get('path', '.')}"
            if not target.is_dir():
                return f"{args.get('path', '.')} (file)"
            items = []
            for p in sorted(target.iterdir()):
                if p.name.startswith(".") and p.name not in {".env.example"}:
                    continue
                suffix = "/" if p.is_dir() else ""
                items.append(f"{p.name}{suffix}")
            return "\n".join(items[:200]) or "(empty directory)"

        if name == "read_file":
            target = _resolve_safe(project_root, args["path"])
            if target.is_dir():
                return f"Error: '{args['path']}' is a directory; use list_files to inspect it."
            if not target.is_file():
                return f"Error: file not found: {args['path']}"
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, int(args.get("start_line", 1)))
            end = min(len(lines), int(args.get("end_line", 200)))
            numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
            return "\n".join(numbered) or "(empty file)"

        if name == "replace_in_file":
            target = _resolve_safe(project_root, args["path"])
            if target.is_dir():
                return f"Error: '{args['path']}' is a directory; cannot edit a directory."
            if not target.is_file():
                return f"Error: file not found: {args['path']}"
            original = target.read_text(encoding="utf-8", errors="replace")
            search = args["search"]
            replace = args["replace"]
            if not search:
                return "Error: 'search' string cannot be empty."
            count = original.count(search)
            if count == 0:
                orig_lines = original.splitlines(keepends=True)
                search_lines = search.splitlines()
                if search_lines and len(search_lines) <= len(orig_lines):
                    trimmed_search = [ln.strip() for ln in search_lines]
                    matches: list[int] = []
                    n = len(search_lines)
                    for i in range(len(orig_lines) - n + 1):
                        if [orig_lines[i + j].strip() for j in range(n)] == trimmed_search:
                            matches.append(i)
                    if len(matches) == 1:
                        idx = matches[0]
                        repl_text = replace
                        if orig_lines[idx + n - 1].endswith("\n") and not repl_text.endswith("\n"):
                            repl_text += "\n"
                        updated = "".join(orig_lines[:idx]) + repl_text + "".join(orig_lines[idx + n :])
                        target.write_text(updated, encoding="utf-8")
                        check_msg = _post_edit_check(target, args["path"])
                        return f"Replaced 1 block in {args['path']} (whitespace-normalized match){check_msg}"
                    if len(matches) > 1:
                        return f"Error: whitespace-normalized search block matched {len(matches)} locations in {args['path']}; include more surrounding context lines."
                return f"Error: exact search block not found in {args['path']}. Use read_file to inspect exact lines."
            if count > 1:
                return f"Error: search block matched {count} locations in {args['path']}; include more surrounding context lines."
            updated = original.replace(search, replace, 1)
            target.write_text(updated, encoding="utf-8")
            check_msg = _post_edit_check(target, args["path"])
            return f"Replaced 1 block in {args['path']} ({len(search)} -> {len(replace)} chars){check_msg}"

        if name == "write_file":
            target = _resolve_safe(project_root, args["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(args["content"], encoding="utf-8")
            check_msg = _post_edit_check(target, args["path"])
            return f"Wrote {len(args['content'])} bytes to {args['path']}{check_msg}"

        if name == "search_code":
            target = _resolve_safe(project_root, args.get("path", "."))
            proc = subprocess.run(
                ["rg", "-n", "--max-count", "50", args["pattern"], str(target)],
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=15,
            )
            out = proc.stdout.strip() or proc.stderr.strip()
            return out[:4000] if out else "No matches found."

        if name == "run_command":
            proc = subprocess.run(
                args["command"],
                shell=True,
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=settings.run_command_timeout,
            )
            combined = f"exit={proc.returncode}\n"
            if proc.stdout:
                combined += f"STDOUT:\n{proc.stdout}\n"
            if proc.stderr:
                combined += f"STDERR:\n{proc.stderr}\n"
            return combined[:4000]

        return f"Unknown tool: {name}"
    except Exception as exc:
        return f"Tool error ({name}): {exc}"
