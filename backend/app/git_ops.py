import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .config import settings
from .db import get_conn, utc_now


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return (slug[:28].rstrip("-")) or "task"


def get_git_auth_config() -> dict[str, str]:
    author_name = settings.git_author_name
    author_email = settings.git_author_email
    https_token = settings.git_https_token

    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings_kv WHERE key LIKE 'git_%'").fetchall()
        kv = {r["key"]: r["value"] for r in rows}

    if kv.get("git_author_name"):
        author_name = kv["git_author_name"]
    if kv.get("git_author_email"):
        author_email = kv["git_author_email"]
    if "git_https_token" in kv:
        https_token = kv["git_https_token"]

    return {
        "author_name": author_name,
        "author_email": author_email,
        "https_token": https_token,
    }


def get_public_git_settings() -> dict[str, Any]:
    cfg = get_git_auth_config()
    tok = cfg["https_token"]
    return {
        "author_name": cfg["author_name"],
        "author_email": cfg["author_email"],
        "has_token": bool(tok),
        "token_preview": f"{tok[:4]}…{tok[-3:]}" if len(tok) > 8 else ("configured" if tok else ""),
    }


def save_git_settings(
    author_name: str | None = None,
    author_email: str | None = None,
    https_token: str | None = None,
) -> dict[str, Any]:
    with get_conn() as conn:
        if author_name is not None and author_name.strip():
            conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES ('git_author_name', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (author_name.strip(),),
            )
        if author_email is not None and author_email.strip():
            conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES ('git_author_email', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (author_email.strip(),),
            )
        if https_token is not None:
            conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES ('git_https_token', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (https_token.strip(),),
            )
    return get_public_git_settings()


def _git_env(cfg: dict[str, str] | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    c = cfg or get_git_auth_config()
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = c["author_name"]
    env["GIT_AUTHOR_EMAIL"] = c["author_email"]
    env["GIT_COMMITTER_NAME"] = c["author_name"]
    env["GIT_COMMITTER_EMAIL"] = c["author_email"]
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Trust mounted repositories regardless of host/container UID mismatch
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    env[f"GIT_CONFIG_KEY_{count}"] = "safe.directory"
    env[f"GIT_CONFIG_VALUE_{count}"] = "*"
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    if extra:
        env.update(extra)
    return env


def _run_git(cwd: Path, args: list[str], env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env or _git_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def get_root_card(card_id: int) -> dict[str, Any] | None:
    """Walk parent_card_id up to the top-level ancestor card."""
    with get_conn() as conn:
        curr = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not curr:
            return None
        visited: set[int] = {curr["id"]}
        while curr["parent_card_id"] is not None:
            parent_id = curr["parent_card_id"]
            if parent_id in visited:
                break
            visited.add(parent_id)
            parent = conn.execute("SELECT * FROM cards WHERE id = ?", (parent_id,)).fetchone()
            if not parent:
                break
            curr = parent
        return dict(curr)


def ensure_repo_initialized(repo_root: Path) -> str:
    """Ensure repo_root is a Git repository with at least 1 commit so git worktree add succeeds."""
    env = _git_env()
    check = _run_git(repo_root, ["rev-parse", "--is-inside-work-tree"], env=env)
    if check.returncode != 0:
        _run_git(repo_root, ["init", "-b", "main"], env=env)

    head_check = _run_git(repo_root, ["rev-parse", "--verify", "HEAD"], env=env)
    if head_check.returncode != 0:
        _run_git(repo_root, ["add", "-A"], env=env)
        _run_git(repo_root, ["commit", "--allow-empty", "-m", "Initial commit"], env=env)

    branch_proc = _run_git(repo_root, ["symbolic-ref", "--short", "HEAD"], env=env)
    base_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    return base_branch or "HEAD"


def ensure_parent_worktree(card_id: int) -> Path:
    """
    Provision (or reuse) an isolated Git worktree for the top-level parent of card_id.
    Called ONLY when execution begins in 'ready' so Triage/Breakdown remain read-only on main.
    """
    root = get_root_card(card_id)
    if not root:
        raise ValueError(f"Card {card_id} not found")

    if root.get("worktree_path"):
        existing_wt = Path(root["worktree_path"])
        if existing_wt.exists():
            return existing_wt

    with get_conn() as conn:
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (root["project_id"],)).fetchone()
        if not proj:
            raise ValueError(f"Project {root['project_id']} not found")

    repo_root = Path(proj["path"]).resolve()
    base_branch = ensure_repo_initialized(repo_root)

    branch_name = root.get("branch_name") or f"forge/task-{root['id']}-{_slugify(root['title'])}"
    wt_dir = (settings.worktrees_dir / f"proj-{root['project_id']}" / f"task-{root['id']}").resolve()
    wt_dir.parent.mkdir(parents=True, exist_ok=True)

    env = _git_env()
    _run_git(repo_root, ["worktree", "prune"], env=env)

    if not wt_dir.exists():
        branch_exists = _run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{branch_name}"], env=env).returncode == 0
        if branch_exists:
            add_proc = _run_git(repo_root, ["worktree", "add", str(wt_dir), branch_name], env=env)
        else:
            add_proc = _run_git(repo_root, ["worktree", "add", "-b", branch_name, str(wt_dir), base_branch], env=env)
        if add_proc.returncode != 0:
            raise RuntimeError(f"Failed to create git worktree: {add_proc.stderr.strip() or add_proc.stdout.strip()}")

    with get_conn() as conn:
        conn.execute(
            "UPDATE cards SET worktree_path = ?, branch_name = ?, base_branch = ?, updated_at = ? WHERE id = ?",
            (str(wt_dir), branch_name, base_branch, utc_now(), root["id"]),
        )

    return wt_dir


def resolve_card_workspace(project_id: int, card_id: int | None) -> Path:
    """Return the active parent worktree if provisioned on disk, else the main project path."""
    if card_id is not None:
        root = get_root_card(card_id)
        if root and root.get("worktree_path"):
            wt = Path(root["worktree_path"])
            if wt.exists():
                return wt

    with get_conn() as conn:
        proj = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            raise ValueError(f"Project {project_id} not found")
        return Path(proj["path"]).resolve()


def auto_commit_subtask(card_id: int, title: str) -> str | None:
    """Auto-commit any changes in the card's worktree onto the task branch and record commit_sha."""
    root = get_root_card(card_id)
    if not root or not root.get("worktree_path"):
        return None
    wt = Path(root["worktree_path"])
    if not wt.exists():
        return None

    env = _git_env()
    status = _run_git(wt, ["status", "--porcelain"], env=env)
    if not status.stdout.strip():
        return None

    _run_git(wt, ["add", "-A"], env=env)
    msg = f"task(#{card_id}): {title}"
    commit = _run_git(wt, ["commit", "-m", msg], env=env)
    if commit.returncode != 0:
        return None

    sha_proc = _run_git(wt, ["rev-parse", "--short", "HEAD"], env=env)
    sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else None
    if sha:
        with get_conn() as conn:
            conn.execute("UPDATE cards SET commit_sha = ?, updated_at = ? WHERE id = ?", (sha, utc_now(), card_id))
    return sha


def inspect_card_diff(card_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not card:
            raise ValueError("Card not found")
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (card["project_id"],)).fetchone()
        if not proj:
            raise ValueError("Project not found")

    root = get_root_card(card_id)
    assert root is not None
    repo_root = Path(proj["path"]).resolve()
    wt_str = root.get("worktree_path")
    active_dir = Path(wt_str).resolve() if (wt_str and Path(wt_str).exists()) else repo_root

    env = _git_env()
    is_git = _run_git(active_dir, ["rev-parse", "--is-inside-work-tree"], env=env).returncode == 0
    has_origin = False
    commits: list[str] = []
    files: list[dict[str, Any]] = []

    if is_git:
        remotes = _run_git(repo_root, ["remote"], env=env).stdout.splitlines()
        has_origin = "origin" in [r.strip() for r in remotes]
        base_ref = root.get("base_branch") or "HEAD"

        if root.get("branch_name") and base_ref != "HEAD":
            log_proc = _run_git(active_dir, ["log", "--oneline", f"{base_ref}..HEAD"], env=env)
            if log_proc.returncode == 0 and log_proc.stdout.strip():
                commits = [line.strip() for line in log_proc.stdout.splitlines()]

        # Subtask with its own commit_sha and clean tree -> show that subtask's commit diff;
        # Parent card (or dirty tree / no commit_sha) -> show full cumulative diff against base_ref!
        is_child_with_sha = card["parent_card_id"] is not None and bool(card["commit_sha"])
        dirty_lines = _run_git(active_dir, ["status", "--porcelain"], env=env).stdout.splitlines()

        changed_paths: dict[str, str] = {}
        if is_child_with_sha and not dirty_lines:
            sha = card["commit_sha"]
            ns = _run_git(active_dir, ["show", "--name-status", "--format=", sha], env=env)
            for line in ns.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    st, rel = parts[0].strip(), parts[-1].strip()
                    changed_paths[rel] = st
            for rel, st in changed_paths.items():
                d_proc = _run_git(active_dir, ["show", "--format=", sha, "--", rel], env=env)
                target = active_dir / rel
                content = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
                files.append({"path": rel, "status": st, "diff": d_proc.stdout or "(binary or empty)", "content": content})
        else:
            compare_target = base_ref if (wt_str and base_ref) else "HEAD"
            ns = _run_git(active_dir, ["diff", "--name-status", compare_target], env=env)
            for line in ns.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    changed_paths[parts[-1].strip()] = parts[0].strip()

            for line in dirty_lines:
                if len(line) >= 4:
                    rel = line[3:].strip().strip('"')
                    if " -> " in rel:
                        rel = rel.split(" -> ", 1)[1]
                    changed_paths.setdefault(rel, line[:2].strip() or "M")

            for rel, st in changed_paths.items():
                d_proc = _run_git(active_dir, ["diff", compare_target, "--", rel], env=env)
                target = active_dir / rel
                content = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
                files.append({
                    "path": rel,
                    "status": st,
                    "diff": d_proc.stdout or "(untracked or new file)",
                    "content": content,
                })
    else:
        from .repomap import _iter_files
        candidates = _iter_files(active_dir)
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in candidates[:15]:
            rel = str(p.relative_to(active_dir))
            files.append({
                "path": rel,
                "status": "recent",
                "diff": "(non-git project: showing current file)",
                "content": p.read_text(encoding="utf-8", errors="replace"),
            })

    return {
        "is_git": is_git,
        "is_root_card": card["parent_card_id"] is None,
        "root_card_id": root["id"],
        "worktree_active": bool(wt_str and Path(wt_str).exists()),
        "worktree_path": wt_str,
        "branch_name": root.get("branch_name"),
        "base_branch": root.get("base_branch"),
        "commit_sha": card["commit_sha"],
        "has_origin": has_origin,
        "commits": commits,
        "files": files,
    }


def _push_with_askpass(cwd: Path, remote: str, refspec: str) -> subprocess.CompletedProcess[str]:
    cfg = get_git_auth_config()
    tok = cfg["https_token"]
    if not tok:
        return _run_git(cwd, ["push", "-u", remote, refspec], env=_git_env(cfg), timeout=45)

    with tempfile.TemporaryDirectory() as tmpdir:
        askpass_path = Path(tmpdir) / "askpass.sh"
        # Git prompts for Username then Password on HTTPS remotes; x-access-token works across GitHub/GitLab/Gitea
        askpass_path.write_text(
            '#!/bin/sh\ncase "$1" in\n  *Username*) echo "x-access-token" ;;\n  *) echo "$GIT_FORGE_TOKEN" ;;\nesac\n',
            encoding="utf-8",
        )
        askpass_path.chmod(stat.S_IRWXU)
        env = _git_env(
            cfg,
            extra={
                "GIT_ASKPASS": str(askpass_path),
                "GIT_FORGE_TOKEN": tok,
            },
        )
        return _run_git(cwd, ["push", "-u", remote, refspec], env=env, timeout=45)


def ship_card_worktree(
    card_id: int,
    commit_message: str,
    merge_to_base: bool = True,
    squash: bool = False,
    push_to_origin: bool = False,
    cleanup_worktree: bool = True,
) -> dict[str, Any]:
    root = get_root_card(card_id)
    if not root:
        raise ValueError("Card not found")

    with get_conn() as conn:
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (root["project_id"],)).fetchone()
        if not proj:
            raise ValueError("Project not found")

    repo_root = Path(proj["path"]).resolve()
    wt_str = root.get("worktree_path")
    wt_dir = Path(wt_str).resolve() if (wt_str and Path(wt_str).exists()) else None
    branch_name = root.get("branch_name")
    base_branch = root.get("base_branch") or "main"
    env = _git_env()

    final_msg = commit_message.strip() or f"feat: {root['title']} (#{root['id']})"
    target_dir = wt_dir or repo_root

    # 1. Commit any uncommitted/inline-edited changes in the worktree (or repo)
    dirty = _run_git(target_dir, ["status", "--porcelain"], env=env).stdout.strip()
    if dirty:
        _run_git(target_dir, ["add", "-A"], env=env)
        c_proc = _run_git(target_dir, ["commit", "-m", final_msg], env=env)
        if c_proc.returncode != 0:
            raise RuntimeError(f"Git commit failed: {c_proc.stderr.strip() or c_proc.stdout.strip()}")

    merged = False
    pushed_ref = None

    # 2. Optional merge (or squash-merge) back into base_branch in main repo
    if merge_to_base and wt_dir and branch_name:
        co = _run_git(repo_root, ["checkout", base_branch], env=env)
        if co.returncode != 0:
            raise RuntimeError(f"Cannot checkout base branch '{base_branch}': {co.stderr.strip()}")

        if squash:
            m_proc = _run_git(repo_root, ["merge", "--squash", branch_name], env=env)
            if m_proc.returncode != 0:
                _run_git(repo_root, ["reset", "--hard", "HEAD"], env=env)
                raise RuntimeError(f"Squash merge conflict: {m_proc.stderr.strip() or m_proc.stdout.strip()}")
            sq_status = _run_git(repo_root, ["status", "--porcelain"], env=env).stdout.strip()
            if sq_status:
                sc = _run_git(repo_root, ["commit", "-m", final_msg], env=env)
                if sc.returncode != 0:
                    raise RuntimeError(f"Squash commit failed: {sc.stderr.strip()}")
        else:
            m_proc = _run_git(repo_root, ["merge", "--no-ff", "-m", final_msg, branch_name], env=env)
            if m_proc.returncode != 0:
                _run_git(repo_root, ["merge", "--abort"], env=env)
                raise RuntimeError(f"Merge conflict into '{base_branch}': {m_proc.stderr.strip() or m_proc.stdout.strip()}")
        merged = True

    # 3. Optional push to origin (pushes base_branch if merged, else pushes feature branch_name)
    if push_to_origin:
        push_cwd = repo_root if merged or not wt_dir else wt_dir
        ref_to_push = base_branch if (merged or not branch_name) else branch_name
        p_proc = _push_with_askpass(push_cwd, "origin", ref_to_push)
        if p_proc.returncode != 0:
            raise RuntimeError(f"Git push to origin/{ref_to_push} failed: {p_proc.stderr.strip() or p_proc.stdout.strip()}")
        pushed_ref = f"origin/{ref_to_push}"

    # 4. Optional worktree cleanup & mark root + child subtasks Done
    cleaned = False
    if cleanup_worktree and wt_dir and wt_dir.exists():
        rm_proc = _run_git(repo_root, ["worktree", "remove", "--force", str(wt_dir)], env=env)
        if rm_proc.returncode == 0:
            cleaned = True

    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE cards SET status = 'done', worktree_path = CASE WHEN ? THEN NULL ELSE worktree_path END, updated_at = ? WHERE id = ?",
            (1 if cleaned else 0, now, root["id"]),
        )
        conn.execute(
            "UPDATE cards SET status = 'done', updated_at = ? WHERE parent_card_id = ?",
            (now, root["id"]),
        )

    return {
        "ok": True,
        "root_card_id": root["id"],
        "branch_name": branch_name,
        "base_branch": base_branch,
        "merged": merged,
        "pushed_ref": pushed_ref,
        "worktree_cleaned": cleaned,
    }
