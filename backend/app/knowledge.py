"""Proactive running project knowledge: fast static scan + background LLM synthesis + living brief."""
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from .db import get_conn, utc_now
from .llm import Priority, chat_completion
from .memory import add_memory, extract_existing_paths
from .repomap import _iter_files, _signature, build_repo_map, get_repo_map

MAX_BRIEF_CHARS = 2200

LANG_BY_EXT = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript/React",
    ".js": "JavaScript",
    ".jsx": "JavaScript/React",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".cs": "C#",
    ".rb": "Ruby",
    ".sql": "SQL",
}

ENTRYPOINT_NAMES = {
    "main.py",
    "app.py",
    "server.py",
    "manage.py",
    "index.ts",
    "index.tsx",
    "main.ts",
    "main.tsx",
    "app.tsx",
    "server.ts",
    "index.js",
    "main.go",
    "main.rs",
    "program.cs",
}

MANIFEST_NAMES = {
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "cargo.toml",
    "go.mod",
    "makefile",
    "compose.yaml",
    "docker-compose.yml",
    "dockerfile",
    "readme.md",
}


def _infer_commands(root: Path, files: list[Path]) -> list[str]:
    cmds: list[str] = []
    names = {p.name.lower(): p for p in files}
    if "package.json" in names:
        try:
            pkg = json.loads(names["package.json"].read_text(encoding="utf-8", errors="ignore"))
            scripts = pkg.get("scripts") or {}
            for key in ("test", "build", "lint", "dev"):
                if key in scripts:
                    cmds.append(f"npm run {key}" if key != "test" else "npm test")
        except Exception:
            pass
    if "pyproject.toml" in names or "requirements.txt" in names:
        cmds.append("pytest")
    if "go.mod" in names:
        cmds.append("go test ./...")
    if "cargo.toml" in names:
        cmds.append("cargo test")
    if any(p.suffix.lower() == ".csproj" for p in files):
        cmds.append("dotnet test")
    return list(dict.fromkeys(cmds))


def _build_static_brief(project_name: str, summary: dict[str, Any]) -> str:
    langs = ", ".join(f"{k} ({v})" for k, v in summary.get("languages", {}).items()) or "Unknown"
    dirs = ", ".join(summary.get("top_dirs", [])) or "(root)"
    cmds = "\n".join(f"- `{c}`" for c in summary.get("commands", [])) or "- (none detected)"
    entries = "\n".join(f"- `{e}`" for e in summary.get("entrypoints", [])) or "- (none detected)"
    return (
        f"## Architecture\n"
        f"- Project: `{project_name}` ({summary.get('file_count', 0)} files)\n"
        f"- Top-level directories: {dirs}\n\n"
        f"## Tech Stack & Commands\n"
        f"- Languages: {langs}\n"
        f"{cmds}\n\n"
        f"## Key Entrypoints\n"
        f"{entries}\n\n"
        f"## Conventions & Gotchas\n"
        f"- (Pending background LLM synthesis; static scan completed.)\n"
    )


def run_static_scan(project_id: int, root: Path | None = None) -> dict[str, Any]:
    """Fast, zero-LLM static scan of the project. Updates project_knowledge."""
    with get_conn() as conn:
        proj = conn.execute("SELECT name, path FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            return {}
        project_name = proj["name"]
        root_path = root or Path(proj["path"])
        existing = conn.execute(
            "SELECT brief_markdown, repo_sig, status, last_scanned_at FROM project_knowledge WHERE project_id = ?",
            (project_id,),
        ).fetchone()

    if not root_path.exists():
        return {}

    files = _iter_files(root_path)
    sig = _signature(root_path, files)

    lang_counts: Counter[str] = Counter()
    entrypoints: list[str] = []
    manifests: list[str] = []
    top_dirs_set: set[str] = set()

    for p in files:
        rel = p.relative_to(root_path)
        if len(rel.parts) > 1:
            top_dirs_set.add(rel.parts[0])
        lang = LANG_BY_EXT.get(p.suffix.lower())
        if lang:
            lang_counts[lang] += 1
        if p.name.lower() in ENTRYPOINT_NAMES and len(entrypoints) < 8:
            entrypoints.append(str(rel))
        if p.name.lower() in MANIFEST_NAMES:
            manifests.append(str(rel))

    summary = {
        "file_count": len(files),
        "languages": dict(lang_counts.most_common(5)),
        "top_dirs": sorted(top_dirs_set)[:12],
        "entrypoints": entrypoints,
        "manifests": manifests[:10],
        "commands": _infer_commands(root_path, files),
    }

    now = utc_now()
    if existing and existing["brief_markdown"].strip() and existing["status"] in ("fresh", "stale"):
        new_status = "fresh" if existing["repo_sig"] == sig else "stale"
        brief = existing["brief_markdown"]
        last_scanned = existing["last_scanned_at"]
    else:
        new_status = "static_only"
        brief = _build_static_brief(project_name, summary)
        last_scanned = now

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO project_knowledge
                (project_id, brief_markdown, static_summary_json, repo_sig, status, last_scanned_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE SET
                brief_markdown = excluded.brief_markdown,
                static_summary_json = excluded.static_summary_json,
                repo_sig = excluded.repo_sig,
                status = excluded.status,
                last_scanned_at = COALESCE(excluded.last_scanned_at, project_knowledge.last_scanned_at),
                updated_at = excluded.updated_at
            """,
            (project_id, brief, json.dumps(summary), sig, new_status, last_scanned, now),
        )
    return get_project_knowledge(project_id)


def get_project_knowledge(project_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM project_knowledge WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if not row:
            proj = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
            if not proj:
                return {}
        else:
            mems = conn.execute(
                "SELECT id, content, tags, file_paths, created_at FROM memories "
                "WHERE project_id = ? AND tags LIKE '%scan%' ORDER BY id DESC LIMIT 12",
                (project_id,),
            ).fetchall()
            return {
                "project_id": row["project_id"],
                "brief_markdown": row["brief_markdown"],
                "static_summary": json.loads(row["static_summary_json"] or "{}"),
                "repo_sig": row["repo_sig"],
                "status": row["status"],
                "last_scanned_at": row["last_scanned_at"],
                "updated_at": row["updated_at"],
                "module_memories": [dict(m) for m in mems],
            }
    return run_static_scan(project_id)


def get_project_brief(project_id: int, max_chars: int = MAX_BRIEF_CHARS) -> str:
    data = get_project_knowledge(project_id)
    brief = (data.get("brief_markdown") or "").strip()
    if not brief:
        return ""
    if len(brief) > max_chars:
        brief = brief[:max_chars].rsplit("\n", 1)[0] + "\n..."
    return brief


def update_project_brief(project_id: int, brief_markdown: str) -> dict[str, Any]:
    now = utc_now()
    clean = brief_markdown.strip()[:MAX_BRIEF_CHARS]
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT project_id FROM project_knowledge WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE project_knowledge SET brief_markdown = ?, updated_at = ? WHERE project_id = ?",
                (clean, now, project_id),
            )
        else:
            conn.execute(
                "INSERT INTO project_knowledge (project_id, brief_markdown, static_summary_json, repo_sig, status, updated_at) "
                "VALUES (?, ?, '{}', '', 'fresh', ?)",
                (project_id, clean, now),
            )
    return get_project_knowledge(project_id)


def merge_reflection_into_brief(project_id: int, memory_content: str) -> None:
    """Append a newly learned gotcha/convention into the Project Brief's Conventions & Gotchas section."""
    clean = memory_content.strip()
    if not clean:
        return
    data = get_project_knowledge(project_id)
    brief = data.get("brief_markdown", "")
    if not brief or clean.lower() in brief.lower():
        return
    bullet = f"- {clean}"
    header = "## Conventions & Gotchas"
    if header in brief:
        idx = brief.index(header) + len(header)
        # Remove placeholder if present
        rest = brief[idx:].replace("- (Pending background LLM synthesis; static scan completed.)", "").strip()
        updated = brief[:idx] + "\n" + bullet + ("\n" + rest if rest else "")
    else:
        updated = brief.rstrip() + f"\n\n{header}\n{bullet}\n"
    if len(updated) > MAX_BRIEF_CHARS:
        updated = updated[:MAX_BRIEF_CHARS].rsplit("\n", 1)[0]
    with get_conn() as conn:
        conn.execute(
            "UPDATE project_knowledge SET brief_markdown = ?, updated_at = ? WHERE project_id = ?",
            (updated, utc_now(), project_id),
        )


async def synthesize_project_knowledge(project_id: int) -> dict[str, Any]:
    """Run static scan + LLM synthesis to produce a living Project Brief and granular module memories."""
    state = run_static_scan(project_id)
    if not state:
        return {}

    with get_conn() as conn:
        proj = conn.execute("SELECT name, path FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            return state
        root = Path(proj["path"])
        project_name = proj["name"]
        conn.execute(
            "UPDATE project_knowledge SET status = 'scanning', updated_at = ? WHERE project_id = ?",
            (utc_now(), project_id),
        )

    repo_map = get_repo_map(project_id, root, max_chars=4500) or build_repo_map(root, max_chars=4500)
    doc_snippets: list[str] = []
    for doc_name in ("README.md", "package.json", "pyproject.toml"):
        p = root / doc_name
        if p.exists() and p.is_file():
            try:
                doc_snippets.append(f"--- {doc_name} ---\n{p.read_text(encoding='utf-8', errors='ignore')[:1000]}")
            except OSError:
                pass

    prompt = (
        f"You are analyzing the codebase '{project_name}' to build a concise, accurate Project Brief.\n\n"
        f"Static Summary:\n{json.dumps(state.get('static_summary', {}), indent=2)}\n\n"
        f"Repo Map:\n{repo_map}\n\n"
        f"{chr(10).join(doc_snippets)}\n\n"
        "Respond ONLY with valid JSON:\n"
        "{\n"
        '  "brief_markdown": "Concise markdown (~300-450 words) with sections: ## Architecture, ## Tech Stack & Commands, ## Key Entrypoints, ## Conventions & Gotchas",\n'
        '  "modules": [\n'
        '    {"summary": "1-2 sentence description of a key module/subsystem and its files", "tags": "comma,separated,keywords"}\n'
        "  ]\n"
        "}\n"
        "Include at most 4 entries in modules."
    )

    try:
        resp = await chat_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=1400,
            priority=Priority.LOW,
            route_key="memory",
        )
        raw = resp["choices"][0]["message"]["content"] or ""
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            raise ValueError("No JSON in LLM synthesis response")
        data = json.loads(match.group(0))
        brief = str(data.get("brief_markdown") or "").strip()[:MAX_BRIEF_CHARS]
        if not brief:
            raise ValueError("Empty brief_markdown")

        for mod in (data.get("modules") or [])[:4]:
            if isinstance(mod, dict) and mod.get("summary"):
                summary_text = str(mod["summary"]).strip()
                tags = ",".join(dict.fromkeys(["scan", "module"] + [t.strip() for t in str(mod.get("tags", "")).split(",") if t.strip()]))
                paths = extract_existing_paths(summary_text, root)
                add_memory(project_id, summary_text, tags=tags, file_paths=paths, root=root)

        now = utc_now()
        with get_conn() as conn:
            conn.execute(
                "UPDATE project_knowledge SET brief_markdown = ?, status = 'fresh', last_scanned_at = ?, updated_at = ? WHERE project_id = ?",
                (brief, now, now, project_id),
            )
    except Exception:
        with get_conn() as conn:
            conn.execute(
                "UPDATE project_knowledge SET status = 'static_only', updated_at = ? WHERE project_id = ?",
                (utc_now(), project_id),
            )

    return get_project_knowledge(project_id)
