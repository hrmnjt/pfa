"""Read side: run hledger and turn its JSON output into plain Python objects.

The journal is the only source of truth, so every number the app shows is
derived from ``hledger print -O json``. The parsed result is cached and
invalidated whenever a journal file changes on disk.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from .config import Config


class HledgerError(Exception):
    pass


@dataclass(frozen=True)
class Amount:
    commodity: str
    qty: Decimal
    cost_commodity: str | None = None
    cost_total: Decimal | None = None  # magnitude, in cost_commodity


@dataclass
class Posting:
    account: str
    amounts: list[Amount]
    date: date | None = None  # posting date, when it differs from the transaction's
    comment: str = ""
    tags: dict[str, str] = field(default_factory=dict)
    assertion: Amount | None = None


@dataclass
class Txn:
    index: int
    date: date
    description: str
    tags: dict[str, str]
    comment: str
    postings: list[Posting]
    file: str = ""
    line: int = 0

    @property
    def id(self) -> str:
        return self.tags.get("id", "")

    @property
    def src(self) -> str:
        return self.tags.get("src", "")

    @property
    def review(self) -> list[str]:
        return self.tags.get("review", "").split()

    def posting_to(self, account: str) -> Posting | None:
        for p in self.postings:
            if p.account == account:
                return p
        return None


def _decimal(q: dict) -> Decimal:
    return Decimal(q["decimalMantissa"]).scaleb(-q["decimalPlaces"])


def _amount(raw: dict) -> Amount:
    qty = _decimal(raw["aquantity"])
    # hledger renamed "aprice" to "acost" in 1.32; accept either.
    cost = raw.get("acost") or raw.get("aprice")
    cost_commodity = cost_total = None
    if cost:
        inner = cost["contents"]
        cost_commodity = inner["acommodity"]
        cost_qty = abs(_decimal(inner["aquantity"]))
        cost_total = cost_qty if cost["tag"].startswith("Total") else abs(qty) * cost_qty
    return Amount(raw["acommodity"], qty, cost_commodity, cost_total)


def _date(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


def _txn(raw: dict) -> Txn:
    postings = []
    for p in raw["tpostings"]:
        ba = p.get("pbalanceassertion")
        postings.append(
            Posting(
                account=p["paccount"],
                amounts=[_amount(a) for a in p["pamount"]],
                date=_date(p.get("pdate")),
                comment=(p.get("pcomment") or "").strip(),
                tags={k: v for k, v in p.get("ptags", [])},
                assertion=_amount(ba["baamount"]) if ba else None,
            )
        )
    pos = (raw.get("tsourcepos") or [{}])[0]
    return Txn(
        index=raw["tindex"],
        date=date.fromisoformat(raw["tdate"]),
        description=raw["tdescription"],
        tags={k: v for k, v in raw.get("ttags", [])},
        comment=(raw.get("tcomment") or "").strip(),
        postings=postings,
        file=pos.get("sourceName", ""),
        line=pos.get("sourceLine", 0),
    )


def _utf8_env() -> dict[str, str]:
    """hledger needs a UTF-8 locale to read non-ASCII payees."""
    env = dict(os.environ)
    env.pop("LEDGER_FILE", None)
    current = env.get("LC_ALL") or env.get("LANG") or ""
    if "utf" not in current.lower():
        env["LC_ALL"] = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
    return env


class Journal:
    """A read-only view of the journal, plus the ``hledger check`` gate."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._sig: tuple | None = None
        self._txns: list[Txn] = []
        self._version: tuple[int, ...] | None = None

    # ---- running hledger -------------------------------------------------
    def version(self) -> tuple[int, ...]:
        if self._version is None:
            try:
                out = subprocess.run(
                    [self.cfg.hledger_bin, "--version"],
                    capture_output=True,
                    text=True,
                    env=_utf8_env(),
                    check=True,
                ).stdout
            except (OSError, subprocess.CalledProcessError) as e:
                raise HledgerError(
                    f"cannot run {self.cfg.hledger_bin!r}: {e}. Install hledger "
                    "(`brew install hledger`) or set general.hledger in pfa.toml."
                ) from None
            m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", out)
            self._version = tuple(int(x) for x in m.groups(default="0")) if m else (0,)
        return self._version

    def run(self, *args: str) -> str:
        cmd = [self.cfg.hledger_bin]
        if self.version() >= (1, 40):
            cmd.append("--no-conf")  # ignore any hledger.conf; output must be predictable
        cmd += ["-f", str(self.cfg.main_journal), *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=_utf8_env())
        if proc.returncode != 0:
            raise HledgerError(proc.stderr.strip() or f"hledger {' '.join(args)} failed")
        return proc.stdout

    def check(self) -> None:
        """Raise unless the journal parses, balances and meets every assertion."""
        self.run("check")

    # ---- transactions ----------------------------------------------------
    def _signature(self) -> tuple:
        return tuple(
            (p.name, s.st_mtime_ns, s.st_size)
            for p in sorted(self.cfg.home.glob("*.journal"))
            for s in [p.stat()]
        )

    def invalidate(self) -> None:
        self._sig = None

    def txns(self) -> list[Txn]:
        sig = self._signature()
        if sig != self._sig:
            # -I: keep reading even if an assertion fails, so the app can show
            # what is wrong. check() is the gate for writes.
            raw = json.loads(self.run("print", "-I", "-O", "json"))
            self._txns = [_txn(t) for t in raw]
            self._sig = sig
        return self._txns

    def by_id(self, txn_id: str) -> Txn | None:
        for t in self.txns():
            if t.id == txn_id:
                return t
        return None

    def ids(self) -> set[str]:
        return {t.id for t in self.txns() if t.id}

    def accounts(self) -> list[str]:
        """Declared and used account names, sorted."""
        return [a for a in self.run("accounts").splitlines() if a.strip()]

    # ---- balances --------------------------------------------------------
    def balances(
        self, as_of: date | None = None, posting_dates: bool = True
    ) -> dict[tuple[str, str], Decimal]:
        """Balance per (account, commodity), optionally as of a date (inclusive).

        With ``posting_dates`` the per-posting date is used when present. That
        is what the bank sees, and what balance assertions are checked against.
        """
        out: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        for t in self.txns():
            for p in t.postings:
                d = (p.date if posting_dates else None) or t.date
                if as_of is not None and d > as_of:
                    continue
                for a in p.amounts:
                    out[(p.account, a.commodity)] += a.qty
        return out

    def balance(self, account: str, commodity: str, as_of: date | None = None) -> Decimal:
        return self.balances(as_of).get((account, commodity), Decimal(0))

    def has_postings(self, account: str) -> bool:
        return any(p.account == account for t in self.txns() for p in t.postings)


def journal_files(cfg: Config) -> list[Path]:
    return sorted(cfg.home.glob("*.journal"))
