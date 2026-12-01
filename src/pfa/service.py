"""Run the web app as a macOS login service.

The service is a launchd user agent: one property list in
``~/Library/LaunchAgents``. launchd starts the app when you log in, starts it
again if it crashes, and collects what it prints in one log file. Nothing is
installed system-wide and nothing runs as root.

The app still listens on 127.0.0.1 only. A service changes when it runs, not
who can reach it.
"""

from __future__ import annotations

import http.client
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .journal import atomic_write

LABEL = "dev.hrmnjt.pfa"
DEFAULT_PORT = 8765
# launchd gives a service almost no PATH, so the one it gets is written down
# at install time: wherever hledger and git are now, then the usual places.
USUAL_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
# macOS asks before a background program may read these, and may just refuse.
GUARDED = ("Documents", "Desktop", "Downloads", "Library/Mobile Documents")


class ServiceError(Exception):
    pass


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path() -> Path:
    return Path.home() / "Library" / "Logs" / "pfa" / "pfa.log"


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _target() -> str:
    return f"{_domain()}/{LABEL}"


def search_path(cfg: Config) -> str:
    found = [shutil.which(tool) for tool in (cfg.hledger_bin, "git")]
    dirs = [str(Path(p).parent) for p in found if p]
    return ":".join(dict.fromkeys([*dirs, *USUAL_PATH]))


def plist(cfg: Config, port: int = DEFAULT_PORT) -> dict:
    """The launchd job: this Python, this finance directory, this port."""
    log = str(log_path())
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "pfa", "--home", str(cfg.home), "serve", "--port", str(port)],
        "WorkingDirectory": str(cfg.home),
        "EnvironmentVariables": {"PATH": search_path(cfg), "PYTHONUNBUFFERED": "1", "PFA_SERVICE": LABEL},
        "RunAtLoad": True,  # start at login
        "KeepAlive": {"SuccessfulExit": False},  # start again after a crash, not after a clean stop
        "ThrottleInterval": 30,  # and no more often than this, so a broken setup cannot spin
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def render(cfg: Config, port: int = DEFAULT_PORT) -> str:
    return plistlib.dumps(plist(cfg, port), sort_keys=False).decode()


# ---- talking to launchd ----------------------------------------------------------


def _require_mac() -> None:
    if sys.platform != "darwin":
        raise ServiceError("the login service uses launchd, so it is for macOS only. Here, run `pfa serve`.")


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["launchctl", *args], capture_output=True, text=True)
    except OSError as e:
        raise ServiceError(f"could not run launchctl: {e}") from None


def loaded() -> bool:
    return _launchctl("print", _target()).returncode == 0


def _unload() -> None:
    """Stop the job and wait for launchd to let go of it; loading it again too soon fails."""
    if not loaded():
        return
    _launchctl("bootout", _target())
    for _ in range(50):
        if not loaded():
            return
        time.sleep(0.1)
    raise ServiceError("launchd did not stop the service within 5 seconds; try again")


def _load() -> None:
    _launchctl("enable", _target())  # a service stopped with `pfa service stop` is disabled until now
    r = _launchctl("bootstrap", _domain(), str(plist_path()))
    if r.returncode != 0:
        raise ServiceError(f"launchd would not start the service: {(r.stderr or r.stdout).strip()}")


def listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def answering(port: int) -> bool:
    """True when the app itself answers there, not merely something."""
    try:
        con = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            con.request("GET", "/static/app.css")
            return con.getresponse().status == 200
        finally:
            con.close()
    except (OSError, http.client.HTTPException):
        return False


def _wait_until_answering(port: int, seconds: float = 12) -> bool:
    for _ in range(int(seconds / 0.25)):
        if answering(port):
            return True
        time.sleep(0.25)
    return False


@dataclass
class Status:
    installed: bool
    loaded: bool = False
    state: str = ""
    pid: int | None = None
    last_exit: str = ""
    home: str = ""
    port: int = DEFAULT_PORT
    answering: bool = False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def summary(self) -> str:
        if not self.installed:
            return "not installed"
        if not self.loaded:
            return "installed but stopped"
        if self.answering:
            return f"running at {self.url}"
        return f"loaded but not answering at {self.url}"


def installed_job() -> dict | None:
    try:
        return plistlib.loads(plist_path().read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None


def _argument(job: dict, flag: str) -> str:
    args = [str(a) for a in job.get("ProgramArguments", [])]
    return args[args.index(flag) + 1] if flag in args[:-1] else ""


def parse_print(text: str) -> tuple[str, int | None, str]:
    """State, pid and last exit code from ``launchctl print``."""

    def first(pattern: str) -> str:
        m = re.search(pattern, text, re.MULTILINE)
        return m.group(1).strip() if m else ""

    pid = first(r"^\s*pid = (\d+)")
    return first(r"^\s*state = (.+)$"), int(pid) if pid else None, first(r"^\s*last exit code = (.+)$")


def status() -> Status:
    job = installed_job()
    if job is None:
        return Status(installed=False)
    port = _argument(job, "--port")
    out = Status(installed=True, home=_argument(job, "--home"), port=int(port) if port.isdigit() else DEFAULT_PORT)
    if sys.platform != "darwin":
        return out
    r = _launchctl("print", _target())
    out.loaded = r.returncode == 0
    if out.loaded:
        out.state, out.pid, out.last_exit = parse_print(r.stdout)
        out.answering = answering(out.port)
    return out


# ---- the commands ----------------------------------------------------------------


def guarded(home: Path) -> bool:
    """True when ``home`` is somewhere macOS asks about before a background program may read it."""
    try:
        inside = home.resolve().relative_to(Path.home().resolve()).parts
    except ValueError:
        return False
    return any(inside[: len(Path(g).parts)] == Path(g).parts for g in GUARDED)


def install(cfg: Config, port: int = DEFAULT_PORT) -> list[str]:
    """Write the job and start it. Safe to run again: it replaces what is there."""
    _require_mac()
    notes = []
    if not shutil.which(cfg.hledger_bin):
        notes.append(f"warning: {cfg.hledger_bin} is not on your PATH; install it, then run this again")
    if guarded(cfg.home):
        notes.append(
            f"warning: {cfg.home} is in a folder macOS guards from background programs. "
            "If the app cannot read it, allow it when macOS asks, or move the finance directory."
        )
    _unload()
    for _ in range(12):  # the old process may need a moment to let go of the port
        if not listening(port):
            break
        time.sleep(0.25)
    else:
        raise ServiceError(
            f"something is already listening on port {port}. Stop it first (a `pfa serve` left running "
            "in a terminal?), or choose another with --port."
        )
    log_path().parent.mkdir(parents=True, exist_ok=True)
    atomic_write(plist_path(), render(cfg, port))
    _load()
    url = f"http://127.0.0.1:{port}"
    notes.append(f"installed {plist_path()}")
    if _wait_until_answering(port):
        notes.append(f"pfa is running at {url} and will start at every login")
    else:
        notes.append(f"started, but nothing answers at {url} yet. Look at `pfa service logs`.")
    return notes


def uninstall() -> str:
    _require_mac()
    if not plist_path().exists() and not loaded():
        return "the service is not installed"
    _unload()
    plist_path().unlink(missing_ok=True)
    return f"stopped and removed {plist_path()}. The log stays at {log_path()}."


def start() -> str:
    _require_mac()
    job = installed_job()
    if job is None:
        raise ServiceError("the service is not installed yet: run `pfa service install`")
    if not loaded():
        _load()
    else:
        _launchctl("kickstart", _target())
    port = _argument(job, "--port")
    return f"started: http://127.0.0.1:{port or DEFAULT_PORT}"


def stop() -> str:
    """Stop it and keep it stopped, across logins, until ``start``."""
    _require_mac()
    if installed_job() is None:
        raise ServiceError("the service is not installed")
    _launchctl("disable", _target())
    _unload()
    return "stopped. It stays stopped, even after you log in again, until `pfa service start`."


def restart() -> str:
    _require_mac()
    if not loaded():
        return start()
    r = _launchctl("kickstart", "-k", _target())
    if r.returncode != 0:
        raise ServiceError(f"launchd would not restart the service: {(r.stderr or r.stdout).strip()}")
    port = status().port
    ok = _wait_until_answering(port)
    return f"restarted: http://127.0.0.1:{port}" if ok else "restarted, but nothing answers yet. Look at `pfa service logs`."


def tail(lines: int = 40) -> list[str]:
    try:
        with log_path().open(encoding="utf-8", errors="replace") as f:
            return [line.rstrip("\n") for line in deque(f, maxlen=max(lines, 1))]
    except OSError:
        return []


def describe(s: Status) -> list[str]:
    rows = [("service", LABEL), ("status", s.summary)]
    if s.installed:
        rows += [("finance", s.home), ("job", str(plist_path())), ("log", str(log_path()))]
    if s.loaded:
        rows.append(("process", f"{s.state or 'unknown'}" + (f", pid {s.pid}" if s.pid else "")))
        if s.last_exit and not s.answering:
            rows.append(("last exit", s.last_exit))
    return [f"{k:<10}{v}" for k, v in rows]
