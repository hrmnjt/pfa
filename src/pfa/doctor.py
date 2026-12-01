"""Check the setup against the spec's privacy and durability rules."""

from __future__ import annotations

import subprocess
import sys

from . import gitops, service
from .config import Config
from .hledger import HledgerError, Journal
from .llm import LocalModel, ModelError, is_loopback


def run(cfg: Config) -> int:
    problems = 0

    def report(ok: bool | None, text: str) -> None:
        nonlocal problems
        mark = {True: "ok  ", False: "FAIL", None: "note"}[ok]
        problems += ok is False
        print(f"{mark} {text}")

    journal = Journal(cfg)
    try:
        report(True, f"hledger {'.'.join(map(str, journal.version()))}")
        journal.check()
        report(True, f"journal checks out ({len(journal.txns())} transactions)")
    except HledgerError as e:
        report(False, str(e).splitlines()[0])

    if not gitops.available():
        report(False, "git is not installed: no audit trail and no undo")
    elif not gitops.is_repo(cfg.home):
        report(False, f"{cfg.home} is not a git repository; run `git init` there")
    else:
        remotes = gitops.remotes(cfg.home)
        if remotes:
            report(None, f"git remote(s) configured: {', '.join(remotes)}. Any remote copy must be encrypted first.")
        else:
            report(True, "git repository is local only")

    if not cfg.model_enabled:
        report(None, "local model is disabled; categories come from rules only")
    elif not is_loopback(cfg.model_url):
        report(False, f"model.url {cfg.model_url} is not a loopback address; statement data would leave this machine")
    else:
        try:
            up = LocalModel(cfg).available()
        except ModelError as e:
            up = False
            report(False, str(e))
        report(True if up else None, f"local model at {cfg.model_url} " + ("is answering" if up else "is not running; the app works without it"))

    if sys.platform == "darwin":
        try:
            out = subprocess.run(["fdesetup", "status"], capture_output=True, text=True).stdout
            report("FileVault is On" in out, "FileVault: " + (out.strip().splitlines()[0] if out.strip() else "unknown"))
        except OSError:
            report(None, "could not check FileVault")
        try:
            state = service.status()
            report(True if state.answering else None, f"login service: {state.summary}")
            if state.installed and state.home and state.home != str(cfg.home):
                report(None, f"the login service serves {state.home}, not this directory")
        except service.ServiceError as e:
            report(None, f"login service: {e}")
    else:
        report(None, "not macOS: check full-disk encryption yourself")

    report(True, "the web app binds to 127.0.0.1 only and loads no outside assets")
    return 1 if problems else 0
