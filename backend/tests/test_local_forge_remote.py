import subprocess
from pathlib import Path

from app.config import settings
from app.git_ops import push_branch_to_origin


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test User")
    _git(repo_dir, "config", "user.email", "test@example.com")
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "initial")


def test_push_falls_back_to_local_forge_when_origin_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "projects_dir", tmp_path)
    repo = tmp_path / "my-app"
    _init_repo(repo)
    _git(repo, "checkout", "-b", "feat/test")
    (repo / "file.txt").write_text("work\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", "work")

    push_branch_to_origin(repo, "feat/test")

    bare_repo = tmp_path / ".local-forge-remotes" / "my-app.git"
    assert (bare_repo / "HEAD").exists()
    assert _git(repo, "remote", "get-url", "local-forge") == "../.local-forge-remotes/my-app.git"
    assert _git(bare_repo, "rev-parse", "--verify", "refs/heads/feat/test")
    assert _git(repo, "rev-parse", "--verify", "refs/remotes/local-forge/feat/test")


def test_push_falls_back_to_local_forge_when_origin_unreachable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "projects_dir", tmp_path)
    repo = tmp_path / "my-app"
    _init_repo(repo)
    _git(repo, "remote", "add", "origin", "/nonexistent/path/repo.git")
    _git(repo, "checkout", "-b", "feat/fallback")

    push_branch_to_origin(repo, "feat/fallback")

    bare_repo = tmp_path / ".local-forge-remotes" / "my-app.git"
    assert _git(repo, "remote", "get-url", "origin") == "/nonexistent/path/repo.git"
    assert _git(repo, "remote", "get-url", "local-forge") == "../.local-forge-remotes/my-app.git"
    assert _git(bare_repo, "rev-parse", "--verify", "refs/heads/feat/fallback")
    assert _git(repo, "rev-parse", "--verify", "refs/remotes/local-forge/feat/fallback")


def test_push_accepts_str_repo_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "projects_dir", tmp_path)
    repo = tmp_path / "my-app"
    _init_repo(repo)
    _git(repo, "checkout", "-b", "feat/str-path")

    push_branch_to_origin(str(repo), "feat/str-path")

    bare_repo = tmp_path / ".local-forge-remotes" / "my-app.git"
    assert (bare_repo / "HEAD").exists()
    assert _git(bare_repo, "rev-parse", "--verify", "refs/heads/feat/str-path")

