"""The macOS login service. launchd itself is not here, so launchctl is played by a stand-in."""

import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from pfa import service
from pfa.cli import main

PRINT_RUNNING = """\
gui/501/dev.hrmnjt.pfa = {
	active count = 1
	path = /Users/me/Library/LaunchAgents/dev.hrmnjt.pfa.plist
	type = LaunchAgent
	state = running

	program = /Users/me/code/pfa/.venv/bin/python
	default environment = {
		PATH => /usr/bin:/bin:/usr/sbin:/sbin
	}
	runs = 3
	pid = 4242
	last exit code = 1
	spawn type = background (5)
}
"""


class Launchd:
    """Just enough of launchctl: it remembers what is loaded and what it was asked."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.loaded = False
        self.refuse_bootstrap = ""

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        self.calls.append(args)
        code, out, err = 0, "", ""
        if args[0] == "print":
            code, out = (0, PRINT_RUNNING) if self.loaded else (113, "")
        elif args[0] == "bootstrap":
            if self.refuse_bootstrap:
                code, err = 5, self.refuse_bootstrap
            else:
                self.loaded = True
        elif args[0] == "bootout":
            self.loaded = False
        return subprocess.CompletedProcess(args, code, out, err)

    @property
    def verbs(self) -> list[str]:
        return [c[0] for c in self.calls if c[0] != "print"]


@pytest.fixture
def mac(monkeypatch, tmp_path):
    """A pretend Mac: its own home directory, a stand-in launchd, an app that comes up at once."""
    launchd = Launchd()
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(service, "_launchctl", launchd)
    monkeypatch.setattr(service, "listening", lambda port: False)
    monkeypatch.setattr(service, "answering", lambda port: launchd.loaded)
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    return launchd


def test_the_job_runs_this_python_on_this_directory(imported, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    job = plistlib.loads(service.render(imported, 9001).encode())
    assert job["Label"] == service.LABEL
    assert job["ProgramArguments"] == [sys.executable, "-m", "pfa", "--home", str(imported.home), "serve", "--port", "9001"]
    assert job["RunAtLoad"] is True and job["KeepAlive"] == {"SuccessfulExit": False} and job["ThrottleInterval"] >= 10
    assert job["StandardOutPath"] == job["StandardErrorPath"] == str(tmp_path / "me/Library/Logs/pfa/pfa.log")
    # launchd hands a service almost no PATH: hledger's own directory has to be written into the job.
    path = job["EnvironmentVariables"]["PATH"].split(":")
    hledger = subprocess.run(["which", imported.hledger_bin], capture_output=True, text=True).stdout.strip()
    assert str(Path(hledger).parent) in path and "/opt/homebrew/bin" in path and len(path) == len(set(path))
    assert "serve" in job["ProgramArguments"] and "0.0.0.0" not in " ".join(job["ProgramArguments"])


def test_the_command_in_the_job_really_starts_pfa(imported):
    args = service.plist(imported)["ProgramArguments"]
    run = subprocess.run([*args[: args.index("serve")], "check"], capture_output=True, text=True)
    assert run.returncode == 0 and "journal: ok" in run.stdout, run.stderr


def test_install_writes_the_job_and_starts_it(imported, mac, tmp_path):
    notes = service.install(imported, 8765)
    path = tmp_path / "me/Library/LaunchAgents/dev.hrmnjt.pfa.plist"
    assert path == service.plist_path() and plistlib.loads(path.read_bytes())["Label"] == service.LABEL
    assert service.log_path().parent.is_dir()
    assert mac.verbs == ["enable", "bootstrap"] and mac.calls[-1][-1] == str(path)
    assert any("running at http://127.0.0.1:8765" in n and "every login" in n for n in notes)

    # Installing again replaces the running one: stop first, then start, on the new port.
    mac.calls.clear()
    service.install(imported, 9001)
    assert mac.verbs == ["bootout", "enable", "bootstrap"]
    s = service.status()
    assert (s.installed, s.loaded, s.answering, s.port, s.home) == (True, True, True, 9001, str(imported.home))
    assert (s.state, s.pid) == ("running", 4242) and s.summary == "running at http://127.0.0.1:9001"


def test_install_refuses_a_port_someone_else_holds(imported, mac, monkeypatch):
    monkeypatch.setattr(service, "listening", lambda port: True)
    with pytest.raises(service.ServiceError, match="already listening on port 8765"):
        service.install(imported, 8765)
    assert not service.plist_path().exists() and "bootstrap" not in mac.verbs


def test_install_reports_what_launchd_says_and_what_macos_guards(imported, mac, tmp_path):
    mac.refuse_bootstrap = "Bootstrap failed: 5: Input/output error"
    with pytest.raises(service.ServiceError, match="Input/output error"):
        service.install(imported, 8765)
    home = tmp_path / "me"
    assert service.guarded(home / "Documents" / "finance") and service.guarded(home / "Library/Mobile Documents/x")
    assert not service.guarded(home / "finance") and not service.guarded(home / "Documents-old" / "finance")
    assert not service.guarded(tmp_path / "elsewhere")


def test_stop_stays_stopped_and_start_undoes_it(imported, mac):
    service.install(imported)
    mac.calls.clear()
    assert "stays stopped" in service.stop()
    assert mac.verbs == ["disable", "bootout"] and service.status().summary == "installed but stopped"
    assert service.plist_path().exists()

    mac.calls.clear()
    assert "started: http://127.0.0.1:8765" in service.start()
    assert mac.verbs == ["enable", "bootstrap"]

    mac.calls.clear()
    assert "restarted: http://127.0.0.1:8765" in service.restart()
    assert ("kickstart", "-k", f"{service._domain()}/{service.LABEL}") in mac.calls

    assert "removed" in service.uninstall()
    assert not service.plist_path().exists() and not mac.loaded
    assert service.uninstall() == "the service is not installed"
    assert service.status().summary == "not installed"
    with pytest.raises(service.ServiceError, match="not installed yet"):
        service.start()


def test_what_launchd_prints_is_read_correctly():
    assert service.parse_print(PRINT_RUNNING) == ("running", 4242, "1")
    assert service.parse_print("gui/501/x = {\n\tstate = not running\n\tlast exit code = (never exited)\n}") == (
        "not running", None, "(never exited)",
    )  # fmt: skip
    assert service.parse_print("") == ("", None, "")


def test_service_from_the_terminal(imported, mac, capsys, monkeypatch):
    home = ["--home", str(imported.home)]
    assert main([*home, "service", "install", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "nothing was changed" in out and "<key>Label</key>" in out and not service.plist_path().exists()

    assert main([*home, "service", "status"]) == 1 and "not installed" in capsys.readouterr().out
    assert main([*home, "service", "install", "--port", "9001"]) == 0
    assert "running at http://127.0.0.1:9001" in capsys.readouterr().out
    assert main(["service", "status"]) == 0  # needs no finance directory: it reads the job
    out = capsys.readouterr().out
    assert "running at http://127.0.0.1:9001" in out and str(imported.home) in out and "pid 4242" in out

    assert main(["service", "logs"]) == 0 and "nothing in" in capsys.readouterr().out
    service.log_path().write_text("".join(f"line {i}\n" for i in range(100)))
    assert main(["service", "logs", "-n", "3"]) == 0 and capsys.readouterr().out == "line 97\nline 98\nline 99\n"

    monkeypatch.setattr(sys, "platform", "linux")
    assert main(["service", "stop"]) == 1 and "macOS only" in capsys.readouterr().err
    assert main([*home, "service", "install", "--dry-run"]) == 0  # looking is allowed anywhere
