"""One commit per import or budget change: the audit trail and the undo."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .config import Config


def _git(home: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(home), *args], capture_output=True, text=True, check=check)


def available() -> bool:
    try:
        return subprocess.run(["git", "--version"], capture_output=True).returncode == 0
    except OSError:
        return False


def is_repo(home: Path) -> bool:
    if not available():
        return False
    r = _git(home, "rev-parse", "--show-toplevel")
    return r.returncode == 0 and Path(r.stdout.strip()).resolve() == home.resolve()


def init(home: Path) -> None:
    if available() and not is_repo(home):
        _git(home, "init", "-q", "-b", "main", check=True)


def remotes(home: Path) -> list[str]:
    if not is_repo(home):
        return []
    return [r for r in _git(home, "remote").stdout.split() if r]


def _identity(home: Path) -> list[str]:
    """Fall back to a local identity so a commit never fails for lack of one."""
    name = _git(home, "config", "user.name").stdout.strip()
    email = _git(home, "config", "user.email").stdout.strip()
    extra = []
    if not name:
        extra += ["-c", "user.name=pfa"]
    if not email:
        extra += ["-c", "user.email=pfa@localhost"]
    return extra


def commit(cfg: Config, message: str) -> bool:
    """Stage everything in the finance directory and commit. True if committed.

    Silently does nothing when the directory is not a git repository;
    ``pfa doctor`` reports that separately.
    """
    home = cfg.home
    if not is_repo(home):
        return False
    _git(home, "add", "-A")
    if _git(home, "diff", "--cached", "--quiet").returncode == 0:
        return False
    r = _git(home, *_identity(home), "commit", "-q", "--no-gpg-sign", "-m", message)
    return r.returncode == 0


def last_commits(home: Path, n: int = 10) -> list[tuple[str, str, str]]:
    if not is_repo(home):
        return []
    r = _git(home, "log", f"-{n}", "--date=short", "--pretty=format:%h\t%ad\t%s")
    return [tuple(line.split("\t", 2)) for line in r.stdout.splitlines() if line.count("\t") == 2]
