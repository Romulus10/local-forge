import asyncio
import concurrent.futures
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .config import settings
from .db import get_conn, utc_now

logger = logging.getLogger(__name__)


class DirtyWorktreeError(RuntimeError):
    """A task cannot safely switch or commit branches while the worktree is dirty."""


def _run_async_coro(coro: Any) -> Any:
    """Run an async coroutine from a synchronous context."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _generate_branch_slug_llm(title: str, description: str = "") -> str | None:
    """Ask the configured LLM for a concise 2-4 word kebab-case branch slug."""
    from .llm import chat_completion, extract_message_content, is_llm_ready

    if not is_llm_ready():
        return None

    prompt = (
        "Generate a concise 2-4 word lowercase kebab-case git branch slug for this task.\n"
        "Output ONLY the slug (e.g. auth-fix, oauth-login, dark-mode-toggle). "
        "No prefix, no slashes, no task ID, no quotes, no explanation.\n\n"
        f"Title: {title.strip()}"
    )
    if description and description.strip():
        prompt += f"\nDescription: {description.strip()[:400]}"

    try:
        resp = await asyncio.wait_for(
            chat_completion(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=32,
                wait_timeout=0.0,
            ),
            timeout=10.0,
        )
        raw = extract_message_content(resp).strip()
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
        if not raw:
            return None
        first_line = next((line.strip("`\"' ") for line in raw.splitlines() if line.strip()), "")
        if not first_line:
            return None
        slug = _slugify(first_line)[:30].strip("-")
        return slug or None
    except Exception as exc:
        logger.debug("LLM branch slug generation failed, using fallback: %s", exc)
        return None


def _resolve_branch_name(root: dict[str, Any], repo_root: Path, env: dict[str, str]) -> str:
    """Resolve or generate a concise branch name for a root card, handling collisions."""
    if root.get("branch_name"):
        return str(root["branch_name"])

    slug = _run_async_coro(_generate_branch_slug_llm(root["title"], root.get("description") or ""))
    if slug:
        candidate = f"forge/{slug}"
        if _run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{candidate}"], env=env).returncode == 0:
            return f"forge/{slug}-{root['id']}"
        return candidate

    return f"forge/task-{root['id']}-{_slugify(root['title'])}"


async def _generate_commit_message_llm(title: str, diff_summary: str) -> str | None:
    """Ask the configured LLM for a Conventional Commit message (type(scope): subject + short body)."""
    from .llm import chat_completion, extract_message_content, is_llm_ready

    if not is_llm_ready():
        return None

    prompt = (
        "Write a git commit message in Conventional Commits format based on the task title and staged diff.\n"
        "Format:\n"
        "type(scope): concise subject (max 72 chars, imperative mood, no card ID)\n\n"
        "Short 1-3 sentence paragraph body explaining what changed and why.\n\n"
        "Output ONLY the commit message, with no markdown code fences or extra commentary.\n\n"
        f"Task title: {title.strip()}\n\n"
        f"Staged changes:\n{diff_summary[:6000]}"
    )

    try:
        resp = await asyncio.wait_for(
            chat_completion(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=256,
                wait_timeout=0.0,
            ),
            timeout=15.0,
        )
        raw = extract_message_content(resp).strip()
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
        if raw.startswith("```"):
            lines = raw.splitlines()
            if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                raw = "\n".join(lines[1:-1]).strip()
        return raw or None
    except Exception as exc:
        logger.debug("LLM commit message generation failed, using fallback: %s", exc)
        return None


_repo_locks_guard = threading.Lock()
_repo_locks: dict[str, threading.RLock] = {}


def _repo_lock(repo_root: Path) -> threading.RLock:
    key = str(repo_root.resolve())
    with _repo_locks_guard:
        return _repo_locks.setdefault(key, threading.RLock())


def _git_failure(operation: str, proc: subprocess.CompletedProcess[str]) -> RuntimeError:
    """Build a useful git error while retaining Git's diagnostic and safe recovery steps."""
    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
    lowered = detail.lower()
    advice = ""
    if "index.lock" in lowered or "unable to create" in lowered and "lock" in lowered:
        advice = (
            " A Git lock is present. Stop other Git processes and IDE background Git tasks, then "
            "check that no process is using this repository. Remove .git/index.lock only if no Git "
            "process is active; preserve it if a process may still be running. Retry after that."
        )
    elif "cannot run ssh" in lowered:
        advice = (
            " SSH client ('ssh') is not available in this environment. Install openssh-client "
            "(or rebuild the backend container) or switch the repository's 'origin' remote to HTTPS."
        )
    elif "permission denied (publickey)" in lowered or "host key verification failed" in lowered:
        advice = (
            " SSH authentication or host key verification failed. Ensure your SSH keys are mounted "
            "(e.g. ~/.ssh:/root/.ssh-host:ro in compose.yaml) and authorized for this remote, or use HTTPS."
        )
    elif "pathspec" in lowered and ("did not match" in lowered or "no such" in lowered):
        advice = (
            " Git could not resolve that branch name. Check `git branch --list` and "
            "`git worktree list`; restore or recreate the task branch from its base branch, then retry."
        )
    elif "not a git repository" in lowered:
        advice = " Verify the configured project path points to the repository root and is accessible."
    return RuntimeError(f"{operation} failed: {detail}.{advice}")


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
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new")
    # Trust mounted repositories regardless of host/container UID mismatch
    # and enable index preloading / untracked cache for bind-mounted filesystems.
    git_configs = [
        ("safe.directory", "*"),
        ("core.preloadIndex", "true"),
        ("core.untrackedCache", "true"),
    ]
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    for key, val in git_configs:
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = val
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    if extra:
        env.update(extra)
    return env


_GIT_LOCK_RETRY_ATTEMPTS = 3
_GIT_LOCK_RETRY_DELAY_SECONDS = 0.5
_GIT_LOCK_STALE_AGE_SECONDS = 5.0


def _is_git_lock_error(proc: subprocess.CompletedProcess[str]) -> bool:
    detail = f"{proc.stderr}\n{proc.stdout}".lower()
    return "index.lock" in detail or ("unable to create" in detail and "lock" in detail)


def _resolve_index_lock_path(cwd: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-path", "index.lock"],
            cwd=cwd,
            env=_git_env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw:
                p = Path(raw)
                return p if p.is_absolute() else (cwd / p).resolve()
    except Exception:
        pass
    fallback = cwd / ".git" / "index.lock"
    return fallback if fallback.exists() else None


def _has_active_git_process(cwd: Path) -> bool:
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "git"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except Exception:
        # If we cannot verify whether a git process is running, err on the side of caution.
        return True


def _try_remove_stale_index_lock(
    cwd: Path, stale_age_seconds: float = _GIT_LOCK_STALE_AGE_SECONDS
) -> bool:
    lock_path = _resolve_index_lock_path(cwd)
    if not lock_path or not lock_path.exists():
        return False
    try:
        age = time.time() - lock_path.stat().st_mtime
    except OSError:
        return False
    if age < stale_age_seconds:
        return False
    if _has_active_git_process(cwd):
        return False
    try:
        lock_path.unlink(missing_ok=True)
        logger.warning("Removed stale git lock file %s (age=%.1fs)", lock_path, age)
        return True
    except OSError as exc:
        logger.warning("Failed to remove stale git lock file %s: %s", lock_path, exc)
        return False


def _run_git(
    cwd: Path,
    args: list[str],
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    with _repo_lock(cwd):
        effective_timeout = settings.git_command_timeout if timeout is None else timeout
        effective_env = env or _git_env()

        def _exec() -> subprocess.CompletedProcess[str]:
            try:
                return subprocess.run(
                    ["git", *args],
                    cwd=cwd,
                    env=effective_env,
                    capture_output=True,
                    text=True,
                    timeout=effective_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"git {' '.join(args)} timed out after {effective_timeout} seconds; "
                    "verify no Git process is active before handling any lock file."
                ) from exc

        proc = _exec()
        if proc.returncode != 0 and _is_git_lock_error(proc):
            for _ in range(_GIT_LOCK_RETRY_ATTEMPTS):
                time.sleep(_GIT_LOCK_RETRY_DELAY_SECONDS)
                proc = _exec()
                if proc.returncode == 0 or not _is_git_lock_error(proc):
                    return proc
            if _try_remove_stale_index_lock(cwd):
                proc = _exec()
        return proc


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


def _remove_branch_worktree(
    repo_root: Path,
    branch_name: str,
    env: dict[str, str] | None = None,
    *,
    require_clean: bool = False,
) -> None:
    """Force-remove any leftover worktree (other than repo_toplevel) that has branch_name checked out."""
    wt_list = _run_git(repo_root, ["worktree", "list", "--porcelain"], env=env)
    if wt_list.returncode != 0:
        raise _git_failure("git worktree list --porcelain", wt_list)

    top_proc = _run_git(repo_root, ["rev-parse", "--show-toplevel"], env=env)
    repo_toplevel = Path(top_proc.stdout.strip()).resolve() if (top_proc.returncode == 0 and top_proc.stdout.strip()) else repo_root.resolve()

    target_ref = f"refs/heads/{branch_name}"
    target_worktrees: list[Path] = []
    current_wt: Path | None = None
    for line in wt_list.stdout.splitlines():
        if line.startswith("worktree "):
            current_wt = Path(line[len("worktree "):].strip()).resolve()
        elif line.startswith("branch ") and current_wt is not None:
            ref = line[len("branch "):].strip()
            if ref == target_ref and current_wt != repo_toplevel:
                target_worktrees.append(current_wt)
        elif line == "":
            current_wt = None

    for worktree_path in target_worktrees:
        if require_clean and worktree_path.exists():
            dirty_proc = _run_git(worktree_path, ["status", "--porcelain"], env=env)
            if dirty_proc.returncode != 0:
                raise _git_failure("git status --porcelain", dirty_proc)
            if dirty_proc.stdout.strip():
                raise DirtyWorktreeError(
                    f"Branch '{branch_name}' is checked out in worktree '{worktree_path}' with uncommitted changes. "
                    "Commit or discard them before finalizing."
                )
        removed = _run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)], env=env)
        if removed.returncode != 0:
            # A deleted/moved worktree can leave only its administrative entry behind.
            pruned = _run_git(repo_root, ["worktree", "prune"], env=env)
            if pruned.returncode != 0:
                raise _git_failure(f"git worktree remove {worktree_path}", removed)

    remaining = _run_git(repo_root, ["worktree", "list", "--porcelain"], env=env)
    if remaining.returncode != 0:
        raise _git_failure("git worktree list --porcelain after cleanup", remaining)
    if remaining.returncode == 0:
        current_wt = None
        for line in remaining.stdout.splitlines():
            if line.startswith("worktree "):
                current_wt = Path(line[len("worktree "):].strip()).resolve()
            elif line.startswith("branch ") and current_wt is not None:
                if line[len("branch "):].strip() == target_ref and current_wt != repo_toplevel:
                    raise RuntimeError(
                        f"Branch '{branch_name}' is still checked out in worktree '{current_wt}'. "
                        "Close that worktree or remove it before retrying."
                    )
            elif line == "":
                current_wt = None


def ensure_parent_worktree(card_id: int) -> Path:
    """
    Provision (or reuse) an isolated Git worktree for the top-level parent of card_id.
    """
    root = get_root_card(card_id)
    if not root:
        raise ValueError(f"Card {card_id} not found")

    with get_conn() as conn:
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (root["project_id"],)).fetchone()
        if not proj:
            raise ValueError(f"Project {root['project_id']} not found")

    repo_root = Path(proj["path"]).resolve()
    workspace_type = proj["workspace_type"] if "workspace_type" in proj.keys() else "git"
    if workspace_type == "general":
        return repo_root
    with _repo_lock(repo_root):
        return _ensure_parent_worktree_locked(card_id, root, repo_root)


ensure_parent_branch = ensure_parent_worktree


def detect_default_branch(repo_root: Path, env: dict[str, str] | None = None) -> str:
    """Detect the repository's actual default branch (origin/HEAD -> current HEAD -> main/master -> HEAD)."""
    git_env = env or _git_env()
    init_branch = ensure_repo_initialized(repo_root)

    origin_head = _run_git(repo_root, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], env=git_env)
    if origin_head.returncode == 0:
        ref_name = origin_head.stdout.strip()
        if ref_name.startswith("origin/"):
            ref_name = ref_name[len("origin/"):]
        if ref_name and _run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{ref_name}"], env=git_env).returncode == 0:
            return ref_name

    if init_branch and init_branch != "HEAD":
        if _run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{init_branch}"], env=git_env).returncode == 0:
            return init_branch

    for candidate in ("main", "master"):
        if _run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{candidate}"], env=git_env).returncode == 0:
            return candidate

    return "HEAD"


def _is_valid_worktree(path: Path, env: dict[str, str] | None = None) -> bool:
    return path.exists() and _run_git(path, ["rev-parse", "--is-inside-work-tree"], env=env or _git_env()).returncode == 0


def _ensure_parent_worktree_locked(card_id: int, root: dict[str, Any], repo_root: Path) -> Path:
    from .config import settings

    env = _git_env()
    base_branch = root.get("base_branch")
    if base_branch:
        if _run_git(repo_root, ["rev-parse", "--verify", f"{base_branch}^{{commit}}"], env=env).returncode != 0:
            base_branch = None
    if not base_branch:
        base_branch = detect_default_branch(repo_root, env=env)

    branch_name = _resolve_branch_name(root, repo_root, env)
    worktree_path = (
        Path(root["worktree_path"]).resolve()
        if root.get("worktree_path")
        else (settings.worktrees_dir / f"project-{root['project_id']}" / f"card-{root['id']}").resolve()
    )

    if _is_valid_worktree(worktree_path, env=env):
        wt_branch_proc = _run_git(worktree_path, ["rev-parse", "--abbrev-ref", "HEAD"], env=env)
        wt_branch = wt_branch_proc.stdout.strip() if wt_branch_proc.returncode == 0 else ""
        if wt_branch != branch_name:
            co = _run_git(worktree_path, ["checkout", branch_name], env=env)
            if co.returncode != 0:
                raise _git_failure(f"git checkout {branch_name} in worktree", co)
        if base_branch and base_branch != branch_name:
            dirty = _run_git(worktree_path, ["status", "--porcelain", "--untracked-files=no"], env=env).stdout.strip()
            if not dirty:
                is_anc = _run_git(worktree_path, ["merge-base", "--is-ancestor", base_branch, "HEAD"], env=env)
                if is_anc.returncode != 0:
                    merge_proc = _run_git(worktree_path, ["merge", "--no-edit", base_branch], env=env)
                    if merge_proc.returncode != 0:
                        _run_git(worktree_path, ["merge", "--abort"], env=env)
    else:
        if worktree_path.exists():
            shutil.rmtree(worktree_path)
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        _run_git(repo_root, ["worktree", "prune"], env=env)

        # If repo_root currently has branch_name checked out (e.g. legacy branch-only card),
        # switch repo_root back to base_branch if clean so worktree add can check out branch_name.
        cur_proc = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"], env=env)
        current_branch = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ""
        if current_branch == branch_name and base_branch != branch_name:
            dirty = _run_git(repo_root, ["status", "--porcelain", "--untracked-files=no"], env=env).stdout.strip()
            if dirty:
                raise DirtyWorktreeError(
                    f"Repository has uncommitted changes on '{current_branch}'. "
                    f"Commit or discard them before creating worktree for task #{root['id']}."
                )
            co_base = _run_git(repo_root, ["checkout", base_branch], env=env)
            if co_base.returncode != 0:
                raise _git_failure(f"git checkout {base_branch}", co_base)

        branch_exists = _run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{branch_name}"], env=env).returncode == 0
        if branch_exists:
            _remove_branch_worktree(repo_root, branch_name, env=env)
            wt_add = _run_git(repo_root, ["worktree", "add", str(worktree_path), branch_name], env=env)
        else:
            wt_add = _run_git(repo_root, ["worktree", "add", "-b", branch_name, str(worktree_path), base_branch], env=env)

        if wt_add.returncode != 0:
            raise _git_failure(f"git worktree add {worktree_path}", wt_add)

    with get_conn() as conn:
        conn.execute(
            "UPDATE cards SET branch_name = ?, base_branch = ?, worktree_path = ?, updated_at = ? WHERE id = ?",
            (branch_name, base_branch, str(worktree_path), utc_now(), root["id"]),
        )

    return worktree_path


_SKIP_SEARCH_DIRS = {".git", "node_modules", ".venv", "__pycache__"}


def _find_matching_subdir(worktree_path: Path, target_name: str, expected_depth: int | None = None) -> Path | None:
    """Search worktree_path for a directory named target_name, skipping ignored dirs."""
    matches: list[Path] = []
    for root, dirs, _ in os.walk(worktree_path):
        dirs[:] = [d for d in dirs if d not in _SKIP_SEARCH_DIRS]
        if target_name in dirs:
            matches.append(Path(root) / target_name)
    if not matches:
        return None
    matches.sort(
        key=lambda p: (
            abs(len(p.relative_to(worktree_path).parts) - expected_depth) if expected_depth is not None else 0,
            len(p.relative_to(worktree_path).parts),
            str(p),
        )
    )
    if len(matches) > 1:
        logger.warning(
            "Multiple directories named %r found in worktree %s; using %s",
            target_name,
            worktree_path,
            matches[0],
        )
    return matches[0]


def _scope_worktree_to_project(worktree_path: Path, project_path: Path) -> Path:
    """
    If project_path is a subdirectory of a parent git repository, return the
    corresponding subdirectory inside worktree_path rather than the repo root.
    """
    rel: Path | None = None
    res = _run_git(project_path, ["rev-parse", "--show-toplevel"])
    if res.returncode == 0 and res.stdout.strip():
        toplevel = Path(res.stdout.strip()).resolve()
        try:
            rel = project_path.resolve().relative_to(toplevel)
        except ValueError:
            rel = Path(".")
        if rel == Path("."):
            return worktree_path
        scoped = worktree_path / rel
        if scoped.is_dir():
            return scoped
        logger.warning(
            "Expected project subdirectory %s not found in worktree %s; searching for %r",
            rel,
            worktree_path,
            project_path.name,
        )
    elif worktree_path.name == project_path.name:
        return worktree_path
    else:
        logger.warning(
            "Could not determine git toplevel for %s; searching worktree %s for %r",
            project_path,
            worktree_path,
            project_path.name,
        )

    if project_path.name:
        expected_depth = len(rel.parts) if rel is not None else None
        match = _find_matching_subdir(worktree_path, project_path.name, expected_depth=expected_depth)
        if match is not None:
            logger.warning("Resolved project subdirectory %s via fallback search in worktree", match)
            return match

    raise ValueError(
        f"Project subdirectory '{project_path.name}' not found in worktree '{worktree_path}'. "
        "Ensure it is tracked on the parent repository's default branch (not untracked, gitignored, or only on another branch)."
    )


def resolve_card_workspace(project_id: int, card_id: int | None) -> Path:
    """Return the card's isolated worktree path (lazily creating it if needed), or the main project path."""
    with get_conn() as conn:
        proj = conn.execute("SELECT path, workspace_type FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            raise ValueError(f"Project {project_id} not found")
        repo_root = Path(proj["path"]).resolve()
        workspace_type = proj["workspace_type"] if "workspace_type" in proj.keys() else "git"

    if workspace_type == "general":
        return repo_root

    if card_id is not None:
        root = get_root_card(card_id)
        if root:
            wt = root.get("worktree_path")
            if wt and _is_valid_worktree(Path(wt)):
                return _scope_worktree_to_project(Path(wt).resolve(), repo_root)
            if repo_root.exists():
                wt_root = ensure_parent_worktree(root["id"])
                return _scope_worktree_to_project(wt_root, repo_root)

    return repo_root


def auto_commit_subtask(card_id: int, title: str) -> str | None:
    """Auto-commit any changes in the card's worktree onto the task branch and record commit_sha."""
    root = get_root_card(card_id)
    if not root or not root.get("branch_name"):
        return None

    with get_conn() as conn:
        proj = conn.execute("SELECT path, workspace_type FROM projects WHERE id = ?", (root["project_id"],)).fetchone()
        if not proj:
            return None
        workspace_type = proj["workspace_type"] if "workspace_type" in proj.keys() else "git"
    if workspace_type == "general":
        return None
    repo_root = Path(proj["path"]).resolve()
    if not repo_root.exists():
        return None

    worktree_path = Path(root["worktree_path"]).resolve() if root.get("worktree_path") else None
    if not worktree_path or not _is_valid_worktree(worktree_path):
        worktree_path = ensure_parent_worktree(root["id"])

    with _repo_lock(repo_root):
        return _auto_commit_subtask_locked(card_id, title, root, worktree_path)


def _auto_commit_subtask_locked(
    card_id: int, title: str, root: dict[str, Any], worktree_path: Path
) -> str | None:
    env = _git_env()
    branch_proc = _run_git(worktree_path, ["rev-parse", "--abbrev-ref", "HEAD"], env=env)
    current_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    branch_name = root["branch_name"]
    if current_branch != branch_name:
        raise DirtyWorktreeError(
            f"Cannot commit task #{card_id} on branch '{current_branch or 'unknown'}'; "
            f"expected task branch '{branch_name}'."
        )

    status = _run_git(worktree_path, ["status", "--porcelain"], env=env)
    if status.returncode != 0:
        raise RuntimeError(f"git status failed: {status.stderr.strip() or status.stdout.strip()}")
    if not status.stdout.strip():
        return None

    staged = _run_git(worktree_path, ["add", "-A"], env=env)
    if staged.returncode != 0:
        raise _git_failure("git add -A", staged)

    # Capture diff snapshot before committing so code review never needs to touch the live working tree
    snapshot_files: list[dict[str, Any]] = []
    ns = _run_git(worktree_path, ["diff", "--cached", "--name-status"], env=env)
    if ns.returncode != 0:
        raise _git_failure("git diff --cached --name-status", ns)
    for line in ns.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            st, rel = parts[0].strip(), parts[-1].strip()
            d_proc = _run_git(worktree_path, ["diff", "--cached", "--", rel], env=env)
            if d_proc.returncode != 0:
                raise _git_failure(f"git diff --cached -- {rel}", d_proc)
            target = worktree_path / rel
            content = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
            snapshot_files.append({
                "path": rel,
                "status": st,
                "diff": d_proc.stdout or "(binary or empty)",
                "content": content,
            })

    diff_summary = "\n".join(
        f"[{f['status']}] {f['path']}\n{f['diff'][:1200]}" for f in snapshot_files
    )
    msg = _run_async_coro(_generate_commit_message_llm(title, diff_summary)) or f"task(#{card_id}): {title}"
    commit = _run_git(worktree_path, ["commit", "-m", msg], env=env)
    if commit.returncode != 0:
        raise _git_failure("git commit", commit)

    sha_proc = _run_git(worktree_path, ["rev-parse", "--short", "HEAD"], env=env)
    if sha_proc.returncode != 0:
        raise _git_failure("git rev-parse --short HEAD after commit", sha_proc)
    sha = sha_proc.stdout.strip()
    if sha:
        import json
        snapshot_json = json.dumps({"files": snapshot_files}) if snapshot_files else None
        with get_conn() as conn:
            conn.execute(
                "UPDATE cards SET commit_sha = ?, diff_snapshot = ?, updated_at = ? WHERE id = ?",
                (sha, snapshot_json, utc_now(), card_id),
            )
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
    workspace_type = proj["workspace_type"] if "workspace_type" in proj.keys() else "git"
    if workspace_type == "general":
        return {
            "is_git": False,
            "editable": True,
            "is_root_card": card["parent_card_id"] is None,
            "root_card_id": root["id"],
            "branch_name": None,
            "base_branch": None,
            "commit_sha": None,
            "has_origin": False,
            "commits": [],
            "files": [],
        }
    repo_root = Path(proj["path"]).resolve()
    wt_str = root.get("worktree_path")
    inspect_root = Path(wt_str).resolve() if (wt_str and Path(wt_str).exists()) else repo_root

    env = _git_env()
    is_git = _run_git(inspect_root, ["rev-parse", "--is-inside-work-tree"], env=env).returncode == 0
    has_origin = False
    commits: list[str] = []
    files: list[dict[str, Any]] = []

    editable = True
    if is_git:
        remotes = _run_git(inspect_root, ["remote"], env=env).stdout.splitlines()
        has_origin = "origin" in [r.strip() for r in remotes]
        base_ref = root.get("base_branch") or "HEAD"
        branch_name = root.get("branch_name")
        cur_proc = _run_git(inspect_root, ["rev-parse", "--abbrev-ref", "HEAD"], env=env)
        current_branch = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ""
        editable = (not branch_name) or (current_branch == branch_name)

        if branch_name and base_ref != "HEAD":
            log_proc = _run_git(inspect_root, ["log", "--oneline", f"{base_ref}..{branch_name}"], env=env)
            if log_proc.returncode == 0 and log_proc.stdout.strip():
                commits = [line.strip() for line in log_proc.stdout.splitlines()]

        # Serve stored diff_snapshot if present and either we're on another branch or it's a committed subtask
        is_child_with_sha = card["parent_card_id"] is not None and bool(card["commit_sha"])
        dirty_lines = _run_git(inspect_root, ["status", "--porcelain"], env=env).stdout.splitlines()
        changed_paths: dict[str, str] = {}
        if card["diff_snapshot"] and (not editable or (is_child_with_sha and not dirty_lines)):
            import json
            snap = json.loads(card["diff_snapshot"])
            files = snap.get("files", [])
        elif is_child_with_sha and not dirty_lines:
            sha = card["commit_sha"]
            ns = _run_git(inspect_root, ["show", "--name-status", "--format=", sha], env=env)
            for line in ns.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    st, rel = parts[0].strip(), parts[-1].strip()
                    changed_paths[rel] = st
            for rel, st in changed_paths.items():
                d_proc = _run_git(inspect_root, ["show", "--format=", sha, "--", rel], env=env)
                target = inspect_root / rel
                content = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
                files.append({"path": rel, "status": st, "diff": d_proc.stdout or "(binary or empty)", "content": content})
        else:
            cur_proc = _run_git(inspect_root, ["rev-parse", "--abbrev-ref", "HEAD"], env=env)
            current_branch = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ""
            if branch_name and base_ref and current_branch != branch_name:
                compare_target = f"{base_ref}..{branch_name}"
            else:
                compare_target = base_ref if (branch_name and base_ref) else "HEAD"

            ns = _run_git(inspect_root, ["diff", "--name-status", compare_target], env=env)
            if ns.returncode != 0:
                raise _git_failure(f"git diff --name-status {compare_target}", ns)
            for line in ns.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    changed_paths[parts[-1].strip()] = parts[0].strip()

            if not branch_name or current_branch == branch_name:
                for line in dirty_lines:
                    if len(line) >= 4:
                        rel = line[3:].strip().strip('"')
                        if " -> " in rel:
                            rel = rel.split(" -> ", 1)[1]
                        changed_paths.setdefault(rel, line[:2].strip() or "M")

            for rel, st in changed_paths.items():
                d_proc = _run_git(inspect_root, ["diff", compare_target, "--", rel], env=env)
                target = inspect_root / rel
                content = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
                files.append({
                    "path": rel,
                    "status": st,
                    "diff": d_proc.stdout or "(untracked or new file)",
                    "content": content,
                })
    else:
        from .repomap import _iter_files
        candidates = _iter_files(repo_root)
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in candidates[:15]:
            rel = str(p.relative_to(repo_root))
            files.append({
                "path": rel,
                "status": "recent",
                "diff": "(non-git project: showing current file)",
                "content": p.read_text(encoding="utf-8", errors="replace"),
            })

    return {
        "is_git": is_git,
        "editable": editable,
        "is_root_card": card["parent_card_id"] is None,
        "root_card_id": root["id"],
        "branch_name": root.get("branch_name"),
        "base_branch": root.get("base_branch"),
        "commit_sha": card["commit_sha"],
        "has_origin": has_origin,
        "commits": commits,
        "files": files,
    }


def fetch_and_detect_upstream(repo_root: Path, base_branch: str | None = None) -> str:
    """Fetch origin and return the upstream ref (e.g. 'origin/main' or 'origin/master')."""
    env = _git_env()
    remote_proc = _run_git(repo_root, ["remote", "get-url", "origin"], env=env)
    if remote_proc.returncode != 0:
        err = remote_proc.stderr.strip() or remote_proc.stdout.strip()
        if "No such remote" in err:
            raise RuntimeError("No 'origin' remote configured; cannot ship.")
        raise _git_failure("git remote get-url origin", remote_proc)

    fetch_proc = _run_git(repo_root, ["fetch", "origin"], env=env)
    if fetch_proc.returncode != 0:
        raise _git_failure("git fetch origin", fetch_proc)

    candidates: list[str] = []
    if base_branch and base_branch not in ("main", "master"):
        candidates.append(base_branch)
    candidates.extend(["main", "master"])
    if base_branch and base_branch in ("main", "master") and candidates[0] != base_branch:
        candidates.insert(0, base_branch)

    for candidate in candidates:
        ref = f"refs/remotes/origin/{candidate}"
        if _run_git(repo_root, ["show-ref", "--verify", ref], env=env).returncode == 0:
            return f"origin/{candidate}"

    remote_branches = _run_git(repo_root, ["branch", "--remotes", "--list", "origin/*"], env=env)
    found = remote_branches.stdout.strip() if remote_branches.returncode == 0 else ""
    detail = f" Found remote branches: {found}." if found else " The fetch succeeded but no origin branches were listed."
    raise RuntimeError(
        f"Could not find upstream branch for base branch '{base_branch or '(unset)'}' "
        f"(expected origin/{base_branch or 'main'}, origin/main, or origin/master).{detail} "
        "Set the card's base branch to an existing branch and verify the origin remote, then retry shipping."
    )


def get_conflicted_files(repo_root: Path) -> list[str]:
    """Return list of files currently in an unmerged/conflicted state."""
    env = _git_env()
    proc = _run_git(repo_root, ["diff", "--name-only", "--diff-filter=U"], env=env)
    if proc.returncode != 0:
        raise _git_failure("git diff --name-only --diff-filter=U", proc)
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def merge_upstream_branch(repo_root: Path, upstream_ref: str) -> list[str]:
    """Merge upstream_ref into current branch. Returns list of conflicted files (empty if clean)."""
    env = _git_env()
    proc = _run_git(repo_root, ["merge", "--no-edit", upstream_ref], env=env)
    if proc.returncode == 0:
        return []
    conflicts = get_conflicted_files(repo_root)
    if conflicts:
        return conflicts
    raise _git_failure(f"git merge --no-edit {upstream_ref}", proc)


def abort_merge(repo_root: Path) -> None:
    """Abort an in-progress git merge."""
    env = _git_env()
    proc = _run_git(repo_root, ["merge", "--abort"], env=env)
    if proc.returncode != 0:
        raise _git_failure("git merge --abort", proc)


def ensure_local_forge_remote(repo_root: Path | str) -> Path:
    """Ensure a bare local-forge remote exists under projects_dir/.local-forge-remotes and is configured."""
    env = _git_env()
    repo_root = Path(repo_root)
    resolved_root = repo_root.resolve()
    common_proc = _run_git(resolved_root, ["rev-parse", "--git-common-dir"], env=env)
    if common_proc.returncode == 0 and common_proc.stdout.strip():
        common_dir = Path(common_proc.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = (resolved_root / common_dir).resolve()
        repo_name = common_dir.parent.name if common_dir.name == ".git" else resolved_root.name
    else:
        repo_name = resolved_root.name
    remotes_dir = settings.projects_dir.resolve() / ".local-forge-remotes"
    bare_repo = remotes_dir / f"{repo_name}.git"
    if not (bare_repo / "HEAD").exists():
        remotes_dir.mkdir(parents=True, exist_ok=True)
        init_proc = _run_git(remotes_dir, ["init", "--bare", str(bare_repo)], env=env)
        if init_proc.returncode != 0:
            raise _git_failure(f"git init --bare {bare_repo}", init_proc)

    remote_url = str(bare_repo)
    get_url = _run_git(repo_root, ["remote", "get-url", "local-forge"], env=env)
    if get_url.returncode != 0:
        add_proc = _run_git(repo_root, ["remote", "add", "local-forge", remote_url], env=env)
        if add_proc.returncode != 0:
            raise _git_failure(f"git remote add local-forge {remote_url}", add_proc)
    elif get_url.stdout.strip() != remote_url:
        set_proc = _run_git(repo_root, ["remote", "set-url", "local-forge", remote_url], env=env)
        if set_proc.returncode != 0:
            raise _git_failure(f"git remote set-url local-forge {remote_url}", set_proc)
    return bare_repo


class ShippingWorktree:
    """Keep Shipping on the card's isolated checkout without switching or cleaning it."""

    def __init__(self, root: dict[str, Any], project_id: int):
        from .config import settings

        if root["project_id"] != project_id:
            raise RuntimeError("Shipping card belongs to a different project.")
        with get_conn() as conn:
            project = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
        self.branch = root["branch_name"]
        self.path = Path(root.get("worktree_path") or (
            settings.worktrees_dir / f"project-{project_id}" / f"card-{root['id']}"
        )).resolve()
        repo = Path(project["path"]).resolve()
        self.common = Path(self._git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        if Path(self._git(repo, "rev-parse", "--show-toplevel")).resolve() == self.path:
            raise RuntimeError("Shipping requires an isolated task worktree.")
        if not self.path.exists():
            self._git(repo, "show-ref", "--verify", f"refs/heads/{self.branch}")
            self._git(repo, "worktree", "add", str(self.path), self.branch)
            with get_conn() as conn:
                conn.execute("UPDATE cards SET worktree_path = ? WHERE id = ?", (str(self.path), root["id"]))
        self.clean_head()

    @staticmethod
    def _git(path: Path, *args: str) -> str:
        result = _run_git(path, list(args))
        if result.returncode:
            raise _git_failure(f"Shipping git {args[0]}", result)
        return result.stdout.rstrip("\n")

    def _head(self) -> str:
        git = self._git
        path = self.path
        if (
            Path(git(path, "rev-parse", "--show-toplevel")).resolve() != path
            or Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != self.common
            or Path(git(path, "rev-parse", "--absolute-git-dir")).resolve().parent != self.common / "worktrees"
            or git(path, "symbolic-ref", "HEAD") != f"refs/heads/{self.branch}"
        ):
            raise RuntimeError("Incorrect Shipping worktree or branch.")
        return git(path, "rev-parse", "HEAD")

    def clean_head(self, expected: str | None = None) -> str:
        head = self._head()
        if expected and head != expected:
            raise RuntimeError("Shipping HEAD changed during QA.")
        if self._git(self.path, "status", "--porcelain", "-uall", "--ignore-submodules=none"):
            raise RuntimeError("Shipping worktree or index has uncommitted changes.")
        return head

    def resolve_upstream(self, ref: str) -> str:
        return self._git(self.path, "rev-parse", "--verify", f"{ref}^{{commit}}")

    def persist_repair(self, before: str, upstream: str) -> str:
        path = self.path
        git = self._git

        def files(revision: str) -> set[str]:
            return set(git(path, "diff", "--no-renames", "--name-only", "-z", revision).split("\0")) - {""}

        allowed = files(f"{upstream}...{before}")
        if self._head() == before:
            changed = files(before)
            if (git(path, "diff", "--cached", "--name-only")
                    or git(path, "ls-files", "--others", "--exclude-standard")
                    or not changed <= allowed):
                raise RuntimeError("Unsafe QA repair: staged, untracked or unrelated changes.")
            if changed:
                self._head_checked_commit(before, changed)

        after = self.clean_head()
        if git(path, "rev-parse", f"{before}^{{tree}}") == git(path, "rev-parse", f"{after}^{{tree}}"):
            raise RuntimeError("QA repair made no content changes.")
        if git(path, "rev-parse", f"{after}^@") != before or not files(f"{before}..{after}") <= allowed:
            raise RuntimeError("QA repair changed unrelated files or unexpected history.")
        return after

    def _head_checked_commit(self, before: str, changed: set[str]) -> None:
        if self._head() != before:
            raise RuntimeError("Shipping HEAD changed before repair commit.")
        self._git(self.path, "--literal-pathspecs", "commit", "--only", "-m",
                  "Fix pre-push QA findings", "--", *sorted(changed))


def push_branch_to_origin(repo_root: Path | str, branch_name: str, *, revision: str = "HEAD") -> None:
    """Push branch_name's current HEAD to origin, falling back to a local-forge bare remote."""
    env = _git_env()
    repo_root = Path(repo_root)
    has_origin = _run_git(repo_root, ["remote", "get-url", "origin"], env=env).returncode == 0
    if has_origin:
        proc = _run_git(repo_root, ["push", "-u", "origin", f"{revision}:refs/heads/{branch_name}"], env=env)
        if proc.returncode == 0:
            return
        logger.warning("Push to origin failed for %s (%s); falling back to local-forge remote", repo_root, proc.stderr.strip())
    else:
        logger.info("No origin remote for %s; falling back to local-forge remote", repo_root)

    ensure_local_forge_remote(repo_root)
    fallback_proc = _run_git(repo_root, ["push", "-u", "local-forge", f"{revision}:refs/heads/{branch_name}"], env=env)
    if fallback_proc.returncode != 0:
        raise _git_failure(f"git push -u local-forge HEAD:refs/heads/{branch_name}", fallback_proc)
    fetch_proc = _run_git(repo_root, ["fetch", "local-forge"], env=env)
    if fetch_proc.returncode != 0:
        logger.warning("Fetch from local-forge failed for %s: %s", repo_root, fetch_proc.stderr.strip())


def get_git_diff(repo_root: Path | str, rev_spec: str, *, stat: bool = False) -> str:
    """Return stripped git diff output (or --stat overview) using _run_git and raising on failure."""
    cwd = Path(repo_root)
    args = ["diff", "--stat", rev_spec] if stat else ["diff", rev_spec]
    proc = _run_git(cwd, args)
    if proc.returncode != 0:
        raise _git_failure(f"git {' '.join(args)}", proc)
    return proc.stdout.strip()


def _ensure_existing_branch_worktree_locked(root: dict[str, Any], repo_root: Path) -> Path:
    """Attach/reuse a clean isolated worktree on an existing branch without creating a new branch."""
    env = _git_env()
    branch_name = str(root["branch_name"])
    repo_root_resolved = repo_root.resolve()
    top_proc = _run_git(repo_root_resolved, ["rev-parse", "--show-toplevel"], env=env)
    repo_toplevel = (
        Path(top_proc.stdout.strip()).resolve()
        if (top_proc.returncode == 0 and top_proc.stdout.strip())
        else repo_root_resolved
    )
    common_proc = _run_git(repo_root_resolved, ["rev-parse", "--git-common-dir"], env=env)
    if common_proc.returncode != 0 or not common_proc.stdout.strip():
        raise _git_failure("git rev-parse --git-common-dir", common_proc)
    repo_common_dir = Path(common_proc.stdout.strip())
    if not repo_common_dir.is_absolute():
        repo_common_dir = (repo_root_resolved / repo_common_dir).resolve()
    else:
        repo_common_dir = repo_common_dir.resolve()

    if _run_git(repo_root_resolved, ["show-ref", "--verify", f"refs/heads/{branch_name}"], env=env).returncode != 0:
        has_origin = _run_git(repo_root_resolved, ["remote", "get-url", "origin"], env=env).returncode == 0
        if not has_origin:
            raise RuntimeError(f"Branch '{branch_name}' does not exist locally or on origin; cannot finalize.")
        fetch_proc = _run_git(repo_root_resolved, ["fetch", "--prune", "origin"], env=env)
        if fetch_proc.returncode != 0:
            raise _git_failure("git fetch --prune origin", fetch_proc)
        if _run_git(repo_root_resolved, ["show-ref", "--verify", f"refs/remotes/origin/{branch_name}"], env=env).returncode != 0:
            raise RuntimeError(f"Branch '{branch_name}' does not exist locally or on origin; cannot finalize.")
        track_proc = _run_git(repo_root_resolved, ["branch", "--track", branch_name, f"origin/{branch_name}"], env=env)
        if track_proc.returncode != 0:
            raise _git_failure(f"git branch --track {branch_name} origin/{branch_name}", track_proc)

    worktree_path = (
        Path(root["worktree_path"]).resolve()
        if root.get("worktree_path")
        else (settings.worktrees_dir / f"project-{root['project_id']}" / f"card-{root['id']}").resolve()
    )
    if worktree_path == repo_root_resolved or worktree_path == repo_toplevel:
        raise RuntimeError(
            f"Card worktree path '{worktree_path}' points to the main repository checkout; refusing to finalize there."
        )

    if _is_valid_worktree(worktree_path, env=env):
        wt_common_proc = _run_git(worktree_path, ["rev-parse", "--git-common-dir"], env=env)
        if wt_common_proc.returncode != 0 or not wt_common_proc.stdout.strip():
            raise _git_failure("git rev-parse --git-common-dir in worktree", wt_common_proc)
        wt_common_dir = Path(wt_common_proc.stdout.strip())
        if not wt_common_dir.is_absolute():
            wt_common_dir = (worktree_path / wt_common_dir).resolve()
        else:
            wt_common_dir = wt_common_dir.resolve()
        if wt_common_dir != repo_common_dir:
            raise RuntimeError(
                f"Card worktree '{worktree_path}' does not belong to repository '{repo_toplevel}'."
            )

        wt_branch_proc = _run_git(worktree_path, ["rev-parse", "--abbrev-ref", "HEAD"], env=env)
        wt_branch = wt_branch_proc.stdout.strip() if wt_branch_proc.returncode == 0 else ""
        if wt_branch != branch_name:
            dirty_proc = _run_git(worktree_path, ["status", "--porcelain"], env=env)
            if dirty_proc.returncode != 0:
                raise _git_failure("git status --porcelain", dirty_proc)
            if dirty_proc.stdout.strip():
                raise DirtyWorktreeError(
                    f"Worktree for branch '{branch_name}' has uncommitted changes on '{wt_branch or 'unknown'}'. "
                    "Commit or discard them before finalizing."
                )
            co = _run_git(worktree_path, ["checkout", branch_name], env=env)
            if co.returncode != 0:
                raise _git_failure(f"git checkout {branch_name} in worktree", co)
    else:
        worktrees_root = settings.worktrees_dir.resolve()
        if worktree_path.exists():
            if not worktree_path.is_relative_to(worktrees_root):
                raise RuntimeError(
                    f"Refusing to remove invalid worktree path '{worktree_path}' outside '{worktrees_root}'."
                )
            shutil.rmtree(worktree_path)
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        _run_git(repo_root_resolved, ["worktree", "prune"], env=env)

        cur_proc = _run_git(repo_root_resolved, ["rev-parse", "--abbrev-ref", "HEAD"], env=env)
        current_branch = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ""
        if current_branch == branch_name:
            dirty_proc = _run_git(repo_root_resolved, ["status", "--porcelain"], env=env)
            if dirty_proc.returncode != 0:
                raise _git_failure("git status --porcelain", dirty_proc)
            if dirty_proc.stdout.strip():
                raise DirtyWorktreeError(
                    f"Repository has uncommitted changes on '{current_branch}'. "
                    f"Commit or discard them before finalizing task #{root['id']}."
                )
            base_branch = root.get("base_branch")
            if base_branch and (
                base_branch == branch_name
                or _run_git(repo_root_resolved, ["rev-parse", "--verify", f"{base_branch}^{{commit}}"], env=env).returncode != 0
            ):
                base_branch = None
            if not base_branch:
                detected = detect_default_branch(repo_root_resolved, env=env)
                if detected and detected != "HEAD" and detected != branch_name:
                    base_branch = detected
            if not base_branch:
                raise RuntimeError(
                    f"Cannot finalize branch '{branch_name}' because no separate base branch is available to switch the main checkout to."
                )
            co_base = _run_git(repo_root_resolved, ["checkout", base_branch], env=env)
            if co_base.returncode != 0:
                raise _git_failure(f"git checkout {base_branch}", co_base)

        _remove_branch_worktree(repo_root_resolved, branch_name, env=env, require_clean=True)
        wt_add = _run_git(repo_root_resolved, ["worktree", "add", str(worktree_path), branch_name], env=env)
        if wt_add.returncode != 0:
            raise _git_failure(f"git worktree add {worktree_path}", wt_add)

    status_proc = _run_git(worktree_path, ["status", "--porcelain"], env=env)
    if status_proc.returncode != 0:
        raise _git_failure("git status --porcelain", status_proc)
    if status_proc.stdout.strip():
        raise DirtyWorktreeError(
            f"Worktree for branch '{branch_name}' has uncommitted changes. "
            "Commit or discard them before finalizing."
        )
    for op_ref, op_name in (
        ("MERGE_HEAD", "merge"),
        ("REBASE_HEAD", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
    ):
        if _run_git(worktree_path, ["rev-parse", "-q", "--verify", op_ref], env=env).returncode == 0:
            raise DirtyWorktreeError(
                f"Worktree for branch '{branch_name}' has an in-progress {op_name}. "
                "Complete or abort it before finalizing."
            )

    resolved_wt_str = str(worktree_path)
    if root.get("worktree_path") != resolved_wt_str:
        with get_conn() as conn:
            conn.execute(
                "UPDATE cards SET worktree_path = ?, updated_at = ? WHERE id = ?",
                (resolved_wt_str, utc_now(), root["id"]),
            )

    return worktree_path


def ensure_existing_branch_worktree(card_id: int) -> Path:
    """Resolve and validate a clean worktree on an existing task branch for finalization."""
    root = get_root_card(card_id)
    if not root:
        raise ValueError(f"Card {card_id} not found")
    if not root.get("branch_name"):
        raise RuntimeError("Card has no associated git branch to finalize.")

    with get_conn() as conn:
        proj = conn.execute("SELECT path, workspace_type FROM projects WHERE id = ?", (root["project_id"],)).fetchone()
    if not proj:
        raise RuntimeError(f"Project {root['project_id']} not found for card #{card_id}.")
    workspace_type = proj["workspace_type"] if "workspace_type" in proj.keys() else "git"
    if workspace_type == "general":
        raise RuntimeError("General workspaces do not use Git merge preparation.")

    repo_root = Path(proj["path"]).resolve()
    with _repo_lock(repo_root):
        return _ensure_existing_branch_worktree_locked(root, repo_root)


def snapshot_branch_merge_state(
    repo_root: Path | str, upstream_ref: str, base_branch: str | None = None
) -> dict[str, Any]:
    """Capture pre-merge HEAD and diff/ancestry metadata to classify empty post-merge diffs."""
    cwd = Path(repo_root)
    with _repo_lock(cwd):
        head_proc = _run_git(cwd, ["rev-parse", "HEAD"])
        if head_proc.returncode != 0:
            raise _git_failure("git rev-parse HEAD", head_proc)
        pre_merge_head = head_proc.stdout.strip()
        pre_merge_diff = get_git_diff(cwd, f"{upstream_ref}...HEAD")
        was_ancestor_of_upstream = (
            _run_git(cwd, ["merge-base", "--is-ancestor", pre_merge_head, upstream_ref]).returncode == 0
        )
        was_merged_as_branch_parent = False
        if was_ancestor_of_upstream and pre_merge_head:
            merges_proc = _run_git(
                cwd,
                ["rev-list", "--parents", "--merges", "--ancestry-path", f"{pre_merge_head}..{upstream_ref}"],
            )
            if merges_proc.returncode == 0:
                for line in merges_proc.stdout.splitlines():
                    parents = line.split()[1:]
                    if len(parents) >= 2 and pre_merge_head in parents[1:]:
                        was_merged_as_branch_parent = True
                        break
        had_commits_ahead_of_base = False
        if (
            base_branch
            and _run_git(cwd, ["rev-parse", "--verify", f"{base_branch}^{{commit}}"]).returncode == 0
        ):
            cnt_proc = _run_git(cwd, ["rev-list", "--count", f"{base_branch}..{pre_merge_head}"])
            if cnt_proc.returncode == 0:
                try:
                    had_commits_ahead_of_base = int(cnt_proc.stdout.strip()) > 0
                except ValueError:
                    had_commits_ahead_of_base = False
    return {
        "head": pre_merge_head,
        "had_diff_before_merge": bool(pre_merge_diff),
        "was_ancestor_of_upstream": was_ancestor_of_upstream,
        "was_merged_as_branch_parent": was_merged_as_branch_parent,
        "had_commits_ahead_of_base": had_commits_ahead_of_base,
    }


def classify_empty_branch_diff(
    pre_merge: dict[str, Any], *, has_recorded_commits: bool = False
) -> str:
    """Classify an empty post-merge branch diff as 'already_merged' or 'no_changes'."""
    if pre_merge.get("had_diff_before_merge"):
        return "already_merged"
    if pre_merge.get("was_ancestor_of_upstream") and (
        has_recorded_commits
        or pre_merge.get("was_merged_as_branch_parent")
        or pre_merge.get("had_commits_ahead_of_base")
    ):
        return "already_merged"
    return "no_changes"


