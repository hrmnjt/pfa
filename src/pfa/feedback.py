"""Notes about the app itself, taken on the screen they are about.

A note records where you were and what you pointed at, never what the page
was showing: no amounts, payees or balances are captured, only the words you
type. Notes are not financial records, so they stay out of the journal and
out of git, in the cache directory, until they are handed over and cleared.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from functools import cache
from importlib import metadata
from pathlib import Path

from .config import Config
from .journal import atomic_write

KINDS = {
    "broken": "Broken",
    "confusing": "Confusing",
    "missing": "Missing",
    "idea": "Idea",
}
MAX_TEXT = 4000


class FeedbackError(ValueError):
    pass


@dataclass
class Note:
    id: str
    at: str  # local time, to the minute
    kind: str
    text: str
    page: str = ""  # path and query of the screen the note was taken on
    screen: str = ""
    section: str = ""  # heading of the card that was pointed at
    target: str = ""  # CSS-style path of the element that was pointed at
    label: str = ""  # that element's own caption, for buttons, links and headings only
    viewport: str = ""
    theme: str = ""
    version: str = ""  # the code the note was taken against

    @property
    def kind_label(self) -> str:
        return KINDS.get(self.kind, self.kind.capitalize())

    @property
    def where(self) -> str:
        return self.screen.capitalize() if self.screen else "Somewhere"


def path(cfg: Config) -> Path:
    return cfg.cache_dir / "feedback.jsonl"


def _line(value: str, limit: int) -> str:
    """One trimmed line with nothing that could break out of Markdown code."""
    return re.sub(r"\s+", " ", (value or "").replace("`", "'")).strip()[:limit]


def read(cfg: Config) -> list[Note]:
    try:
        lines = path(cfg).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    known = {f.name for f in fields(Note)}
    out = []
    for raw in lines:
        try:
            data = json.loads(raw)
            out.append(Note(**{k: str(v) for k, v in data.items() if k in known}))
        except (ValueError, TypeError, AttributeError):
            continue  # a damaged line loses one note, not the rest
    return out


def _write(cfg: Config, notes: list[Note]) -> None:
    if not notes:
        path(cfg).unlink(missing_ok=True)
        return
    atomic_write(path(cfg), "".join(json.dumps(asdict(n), ensure_ascii=False) + "\n" for n in notes))


def add(cfg: Config, text: str, kind: str = "confusing", *, page: str = "", screen: str = "", section: str = "",
        target: str = "", label: str = "", viewport: str = "", theme: str = "", now: datetime | None = None) -> Note:  # fmt: skip
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        raise FeedbackError("write a note first")
    if len(text) > MAX_TEXT:
        raise FeedbackError(f"that note is too long (keep it under {MAX_TEXT} characters)")
    page = _line(page, 300)
    note = Note(
        id=secrets.token_hex(4),
        at=(now or datetime.now()).strftime("%Y-%m-%d %H:%M"),
        kind=kind if kind in KINDS else "confusing",
        text=text,
        page=page if page.startswith("/") and not page.startswith("//") else "",
        screen=screen if re.fullmatch(r"[a-z]{1,20}", screen or "") else "",
        section=_line(section, 80),
        target=_line(target, 300),
        label=_line(label, 60),
        viewport=viewport if re.fullmatch(r"\d{2,5}x\d{2,5}", viewport or "") else "",
        theme=theme if theme in ("light", "dark") else "",
        version=code_version(),
    )
    _write(cfg, [*read(cfg), note])
    return note


def remove(cfg: Config, note_id: str) -> None:
    notes = read(cfg)
    kept = [n for n in notes if n.id != note_id]
    if len(kept) == len(notes):
        raise FeedbackError("that note is already gone")
    _write(cfg, kept)


def clear(cfg: Config) -> int:
    count = len(read(cfg))
    _write(cfg, [])
    return count


@cache
def code_version() -> str:
    """The commit of the checkout this code runs from, or the package version."""
    here = Path(__file__).resolve().parent
    try:
        top = subprocess.run(
            ["git", "-C", str(here), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        if top and (Path(top) / "src" / "pfa").resolve() == here:  # this checkout, not one it sits inside
            rev = subprocess.run(
                ["git", "-C", top, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5
            ).stdout.strip()
            if re.fullmatch(r"[0-9a-f]{4,40}", rev):
                return rev
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        return metadata.version("pfa")
    except metadata.PackageNotFoundError:
        return ""


def markdown(notes: list[Note]) -> str:
    """Every note as one Markdown document, written for whoever will fix the app."""
    if not notes:
        return ""
    versions = sorted({n.version for n in notes if n.version})
    out = [
        "# pfa: feedback on the app",
        "",
        f"{len(notes)} note{'' if len(notes) == 1 else 's'} taken inside the app"
        + (f", against {' and '.join(versions)}" if versions else "")
        + ". Each says which screen it was taken on and, where one was pointed at, the element: "
        "its caption, a CSS-style path, and the heading of the card it sits in. "
        "Templates are in `src/pfa/web/templates/`.",
    ]
    for i, n in enumerate(notes, start=1):
        out += ["", f"## {i}. {n.kind_label}: {n.where}", ""]
        if n.page:
            out.append(f"- Page: `{n.page}`")
        if n.target:
            about = f"“{n.label}” " if n.label else ""
            out.append(f"- About: {about}`{n.target}`" + (f", in “{n.section}”" if n.section else ""))
        elif n.section:
            out.append(f"- About: the “{n.section}” card")
        if n.viewport:
            out.append(f"- Window: {n.viewport}" + (f", {n.theme}" if n.theme else ""))
        out += [f"- Noted: {n.at}", "", n.text]
    return "\n".join(out) + "\n"
