"""Write side: render entries, append them, and edit imported entries in place.

Only this module writes journal text. Entries it writes follow one fixed
layout, which is what lets the review screen change a category or a tag later
without disturbing anything else in the file::

    2025-01-28 * CARREFOUR MARKET
        ; id: 3f9a2c1b7d4e, src: enbd-card/2025-01.pdf#3
        expenses:unknown                                245.50 AED
        liabilities:cc:enbd:share2610                  -245.50 AED  ; date: 2025-02-02
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .config import Config

INDENT = "    "
_HEADER = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")
_SPLIT = re.compile(r"\s{2,}|\t")


class JournalEditError(Exception):
    pass


def clean_description(text: str) -> str:
    """Make bank text safe as an hledger description without losing meaning."""
    t = re.sub(r"\s+", " ", text or "").strip()
    t = "".join(c for c in t if c.isprintable())
    t = t.replace(";", ",").replace("|", "/")
    if t and t[0] in "(*!=~":  # would be read as a code, status or directive
        t = "[" + t[1:].replace(")", "]", 1) if t[0] == "(" else t.lstrip("*!=~ ")
    return t or "UNKNOWN"


def clean_tag_value(text: str) -> str:
    return re.sub(r"[,\n\r;]", " ", str(text)).strip()


@dataclass
class PostingLine:
    account: str
    amount: str = ""  # already formatted, e.g. "245.50 AED" or "0 AED = 1,000.00 AED"
    comment: str = ""

    def render(self) -> str:
        line = f"{INDENT}{self.account:<44}"
        if self.amount:
            line += f"  {self.amount:>18}"
        if self.comment:
            line = f"{line}  ; {self.comment}"
        return line.rstrip()


@dataclass
class Entry:
    date: date
    description: str
    postings: list[PostingLine]
    tags: dict[str, str] = field(default_factory=dict)
    status: str = "*"

    def render(self) -> str:
        head = f"{self.date.isoformat()} {self.status} {clean_description(self.description)}"
        lines = [head.rstrip()]
        tags = render_tags(list(self.tags.items()))
        if tags:
            lines.append(f"{INDENT}; {tags}")
        lines += [p.render() for p in self.postings]
        return "\n".join(lines) + "\n"


def render_tags(items: list[tuple[str | None, str]]) -> str:
    parts = []
    for key, value in items:
        if key is None:
            parts.append(value)
        elif value != "" and value is not None:
            parts.append(f"{key}: {clean_tag_value(value)}")
    return ", ".join(parts)


def parse_tags(text: str) -> list[tuple[str | None, str]]:
    """Inverse of :func:`render_tags`. Free text is kept under a ``None`` key."""
    out: list[tuple[str | None, str]] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"([A-Za-z0-9_\-]+):\s*(.*)", part)
        out.append((m.group(1), m.group(2).strip()) if m else (None, part))
    return out


# ---- files -------------------------------------------------------------------


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class Snapshot:
    """Remember files as they are, so a failed write can be undone exactly."""

    def __init__(self, paths: list[Path]):
        self._saved = {p: (p.read_bytes() if p.exists() else None) for p in paths}

    def add(self, path: Path) -> None:
        if path not in self._saved:
            self._saved[path] = path.read_bytes() if path.exists() else None

    def restore(self) -> None:
        for path, data in self._saved.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)


def ensure_year_file(cfg: Config, year: int, snapshot: Snapshot | None = None) -> Path:
    """Create ``<year>.journal`` if needed and include it from main.journal."""
    path = cfg.year_journal(year)
    if snapshot:
        snapshot.add(path)
        snapshot.add(cfg.main_journal)
    if not path.exists():
        atomic_write(path, f"; {year}.journal: transactions dated in {year}.\n")
    include = f"include {path.name}"
    main = cfg.main_journal.read_text(encoding="utf-8") if cfg.main_journal.exists() else ""
    lines = main.splitlines()
    if not any(line.strip() == include for line in lines):
        # Keep year files in ascending order: hledger evaluates same-day
        # balance assertions in parse order.
        years = [(i, line) for i, line in enumerate(lines) if re.fullmatch(r"include \d{4}\.journal", line.strip())]
        at = len(lines)
        for i, line in years:
            if line.strip() > include:
                at = i
                break
        else:
            if years:
                at = years[-1][0] + 1
        lines.insert(at, include)
        atomic_write(cfg.main_journal, "\n".join(lines) + "\n")
    return path


def append_entries(cfg: Config, entries: list[Entry], snapshot: Snapshot | None = None) -> list[Path]:
    """Append entries to their year files. Returns the files touched."""
    by_year: dict[int, list[Entry]] = {}
    for e in entries:
        by_year.setdefault(e.date.year, []).append(e)
    touched = []
    for year in sorted(by_year):
        path = ensure_year_file(cfg, year, snapshot)
        existing = path.read_text(encoding="utf-8")
        body = "\n".join(e.render() for e in by_year[year])
        sep = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
        atomic_write(path, existing + sep + body)
        touched.append(path)
    return touched


# ---- in-place edits ----------------------------------------------------------


@dataclass
class _Block:
    path: Path
    lines: list[str]  # the whole file
    start: int  # header line index
    end: int  # one past the block's last line

    @property
    def body(self) -> list[str]:
        return self.lines[self.start : self.end]


def _find_block(cfg: Config, txn_id: str) -> _Block:
    if not re.fullmatch(r"[0-9a-f]{6,64}", txn_id):
        raise JournalEditError(f"not a transaction id: {txn_id!r}")
    needle = re.compile(rf";.*\bid:\s*{txn_id}\b")
    for path in sorted(cfg.home.glob("*.journal")):
        lines = path.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            if not needle.search(line):
                continue
            start = i
            while start >= 0 and not _HEADER.match(lines[start]):
                if not lines[start].strip():
                    raise JournalEditError(f"id {txn_id}: tag is not inside a transaction")
                start -= 1
            if start < 0:
                raise JournalEditError(f"id {txn_id}: no transaction header found")
            end = start + 1
            while end < len(lines) and lines[end].strip() and not _HEADER.match(lines[end]):
                end += 1
            return _Block(path, lines, start, end)
    raise JournalEditError(f"no transaction with id {txn_id} in the journal")


def _split_posting(line: str) -> tuple[str, str, str]:
    """A posting line -> (account, amount text, comment)."""
    body, _, comment = line.partition(";")
    parts = _SPLIT.split(body.strip(), maxsplit=1)
    account = parts[0].strip()
    amount = parts[1].strip() if len(parts) > 1 else ""
    return account, amount, comment.strip()


def edit_txn(
    cfg: Config,
    txn_id: str,
    *,
    set_tags: dict[str, str | None] | None = None,
    replace_account: tuple[str, str] | None = None,
    set_amount: tuple[str, str] | None = None,
) -> Path:
    """Change one imported transaction in place and return the file edited.

    ``set_tags`` sets tags on the transaction (``None`` removes one).
    ``replace_account`` is ``(old, new)`` for the first posting to ``old``.
    ``set_amount`` is ``(account, amount_text)`` for the first posting to it.
    Dates, descriptions and all other postings are never touched.
    """
    block = _find_block(cfg, txn_id)
    body = list(block.body)

    if set_tags:
        tag_at = next(
            (i for i in range(1, len(body)) if body[i].strip().startswith(";") and re.search(r"\bid:", body[i])),
            None,
        )
        if tag_at is None:
            raise JournalEditError(f"id {txn_id}: tag line not found")
        items = parse_tags(body[tag_at].strip().lstrip(";"))
        for key, value in set_tags.items():
            present = [i for i, (k, _) in enumerate(items) if k == key]
            if value is None or value == "":
                items = [it for it in items if it[0] != key]
            elif present:
                items[present[0]] = (key, value)
            else:
                items.append((key, value))
        body[tag_at] = f"{INDENT}; {render_tags(items)}"

    for change, what in ((replace_account, "account"), (set_amount, "amount")):
        if not change:
            continue
        target = change[0]
        for i in range(1, len(body)):
            if body[i].strip().startswith(";") or not body[i].strip():
                continue
            account, amount, comment = _split_posting(body[i])
            if account != target:
                continue
            if what == "account":
                account = change[1]
            else:
                amount = change[1]
            body[i] = PostingLine(account, amount, comment).render()
            break
        else:
            raise JournalEditError(f"id {txn_id}: no posting to {target}")

    lines = block.lines[: block.start] + body + block.lines[block.end :]
    atomic_write(block.path, "\n".join(lines))
    return block.path


def declare_account(cfg: Config, account: str) -> bool:
    """Add an ``account`` declaration if the account is new. True when added."""
    text = cfg.accounts_journal.read_text(encoding="utf-8") if cfg.accounts_journal.exists() else ""
    if re.search(rf"^account\s+{re.escape(account)}\s*(;.*)?$", text, flags=re.MULTILINE):
        return False
    if not text.endswith("\n"):
        text += "\n"
    atomic_write(cfg.accounts_journal, text + f"account {account}\n")
    return True


_ACCOUNT_NAME = re.compile(r"^[a-z][a-z0-9_\-]*(:[a-z0-9][a-z0-9_\-]*)+$")


def valid_account(name: str) -> bool:
    """Lower-case, colon-separated, no spaces: the style the journal uses."""
    return bool(_ACCOUNT_NAME.match(name))
