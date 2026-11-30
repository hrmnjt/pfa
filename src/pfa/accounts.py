"""Account status: balances, statement coverage, reconciliation and checkpoints."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from . import gitops
from .config import ADJUSTMENTS, OPENING, TRANSIT, Config, account_type
from .hledger import HledgerError, Journal, _txn, _utf8_env
from .journal import Entry, PostingLine, Snapshot, append_entries, atomic_write
from .money import ZERO, fmt_amount

CHECKPOINT_HEADER = """\
; checkpoints.journal: balances you recorded yourself, on a date you trust.
;
; The imported history must hit these. They are kept out of main.journal so a
; checkpoint in the future of the backfill does not block the imports leading
; up to it. `pfa check` and the Accounts screen report each one.
"""


@dataclass
class Statement:
    account: str
    file: str
    start: date
    end: date
    opening: Decimal | None
    closing: Decimal | None
    verified: bool
    rows: int


@dataclass
class Checkpoint:
    on: date
    account: str
    commodity: str
    expected: Decimal
    actual: Decimal | None = None
    status: str = "pending"  # "hit", "miss" or "pending"

    @property
    def difference(self) -> Decimal:
        return (self.actual or ZERO) - self.expected


@dataclass
class AccountStatus:
    account: str
    kind: str
    balances: dict[str, Decimal]
    source: str = ""
    statements: list[Statement] = field(default_factory=list)
    gaps: list[tuple[date, date]] = field(default_factory=list)
    last_reconciled: date | None = None
    checkpoints: list[Checkpoint] = field(default_factory=list)

    @property
    def last_statement(self) -> Statement | None:
        return self.statements[-1] if self.statements else None

    @property
    def unverified(self) -> bool:
        last = self.last_statement
        return bool(last and not last.verified)

    def stale_days(self, today: date) -> int | None:
        last = self.last_statement
        return (today - last.end).days if last else None


def statements(journal: Journal) -> dict[str, list[Statement]]:
    out: dict[str, list[Statement]] = {}
    for t in journal.txns():
        period = t.tags.get("period", "")
        if not t.tags.get("statement") or ".." not in period or not t.postings:
            continue
        p = t.postings[0]
        try:
            start, end = (date.fromisoformat(x) for x in period.split("..", 1))
        except ValueError:
            continue
        opening = t.tags.get("start-balance")
        out.setdefault(p.account, []).append(
            Statement(
                account=p.account,
                file=t.tags["statement"],
                start=start,
                end=end,
                opening=Decimal(opening) if opening else None,
                closing=p.assertion.qty if p.assertion else None,
                verified=t.tags.get("verified") == "yes",
                rows=int(t.tags.get("rows", "0") or 0),
            )
        )
    for items in out.values():
        items.sort(key=lambda s: (s.start, s.end))
    return out


def coverage_gaps(items: list[Statement]) -> list[tuple[date, date]]:
    """Stretches of time no statement covers.

    Two statements join up if their dates touch or if the first one's closing
    balance is the next one's opening balance; an export that starts at its
    first transaction is not a gap.
    """
    gaps = []
    for a, b in zip(items, items[1:], strict=False):
        if b.start <= a.end + timedelta(days=1):
            continue
        if a.closing is not None and b.opening is not None:
            if a.closing == b.opening:
                continue
        elif (b.start - a.end).days <= 45:
            # No balances to compare, and an export's period is just its first
            # and last transaction. Only a whole missing month is a clear gap.
            continue
        gaps.append((a.end + timedelta(days=1), b.start - timedelta(days=1)))
    return gaps


def read_checkpoints(cfg: Config) -> list[Checkpoint]:
    path = cfg.home / "checkpoints.journal"
    if not path.exists():
        return []
    proc = subprocess.run(
        [cfg.hledger_bin, "-f", str(path), "print", "-I", "-O", "json"],
        capture_output=True, text=True, env=_utf8_env(),
    )  # fmt: skip
    if proc.returncode != 0:
        raise HledgerError(f"checkpoints.journal: {proc.stderr.strip()}")
    out = []
    for raw in json.loads(proc.stdout):
        t = _txn(raw)
        for p in t.postings:
            if p.assertion:
                out.append(Checkpoint(p.date or t.date, p.account, p.assertion.commodity, p.assertion.qty))
    return sorted(out, key=lambda c: (c.on, c.account))


def evaluate_checkpoints(cfg: Config, journal: Journal) -> list[Checkpoint]:
    stmts = statements(journal)
    tracked = cfg.tracked_accounts()
    out = read_checkpoints(cfg)
    for c in out:
        if c.account in tracked:
            covered = max((s.end for s in stmts.get(c.account, [])), default=None)
            if covered is None or covered < c.on:
                continue  # the backfill has not reached this date yet
        c.actual = journal.balance(c.account, c.commodity, as_of=c.on)
        c.status = "hit" if c.actual == c.expected else "miss"
    return out


def add_checkpoint(cfg: Config, on: date, account: str, amount: Decimal, commodity: str) -> None:
    path = cfg.home / "checkpoints.journal"
    text = path.read_text(encoding="utf-8") if path.exists() else CHECKPOINT_HEADER
    entry = Entry(
        on, "checkpoint",
        [PostingLine(account, f"{fmt_amount(ZERO, commodity)} = {fmt_amount(amount, commodity)}")],
        status="",
    )  # fmt: skip
    atomic_write(path, text.rstrip("\n") + "\n\n" + entry.render().replace(f"{on.isoformat()}  ", f"{on.isoformat()} "))
    gitops.commit(cfg, f"checkpoint: {account} = {amount} {commodity} on {on}")


def statuses(cfg: Config, journal: Journal) -> list[AccountStatus]:
    balances: dict[str, dict[str, Decimal]] = {}
    reconciled: dict[str, date] = {}
    for t in journal.txns():
        for p in t.postings:
            if account_type(p.account) not in ("asset", "liability"):
                continue
            slot = balances.setdefault(p.account, {})
            for a in p.amounts:
                slot[a.commodity] = slot.get(a.commodity, ZERO) + a.qty
            if p.assertion:
                d = p.date or t.date
                reconciled[p.account] = max(reconciled.get(p.account, d), d)
    stmts = statements(journal)
    checkpoints = evaluate_checkpoints(cfg, journal)
    declared = [a for a in journal.accounts() if account_type(a) in ("asset", "liability")]
    out = []
    for account in sorted(set(declared) | set(balances)):
        if account == TRANSIT:
            continue
        src = cfg.source_for_account(account)
        items = stmts.get(account, [])
        out.append(
            AccountStatus(
                account=account,
                kind=account_type(account),
                balances={c: q for c, q in balances.get(account, {}).items() if q or len(balances[account]) == 1},
                source=src.name if src else "",
                statements=items,
                gaps=coverage_gaps(items),
                last_reconciled=reconciled.get(account),
                checkpoints=[c for c in checkpoints if c.account == account],
            )
        )
    return out


def set_balance(
    cfg: Config,
    journal: Journal,
    account: str,
    commodity: str,
    target: Decimal,
    on: date,
    counter: str | None = None,
    note: str = "",
) -> Decimal:
    """Record a counted balance for an account kept by hand.

    Writes one entry that moves the account to ``target`` and asserts it. The
    difference goes to ``counter``: opening equity for a first entry, the cash
    envelope for a cash account, an adjustments account otherwise.
    """
    current = journal.balance(account, commodity, as_of=on)
    diff = target - current
    if counter is None:
        if not journal.has_postings(account):
            counter = OPENING
        elif ":cash" in account:
            counter = "expenses:cash"
        else:
            counter = ADJUSTMENTS
    label = "opening balance" if counter == OPENING else "balance counted"
    entry = Entry(
        on,
        f"{label} {note}".strip(),
        [
            PostingLine(account, f"{fmt_amount(diff, commodity)} = {fmt_amount(target, commodity)}"),
            PostingLine(counter),
        ],
        {"adjust": "manual"},
    )
    snapshot = Snapshot(sorted(cfg.home.glob("*.journal")))
    append_entries(cfg, [entry], snapshot)
    journal.invalidate()
    try:
        journal.check()
    except HledgerError:
        snapshot.restore()
        journal.invalidate()
        raise
    gitops.commit(cfg, f"adjust: {account} = {target} {commodity} on {on}")
    return diff


def transit_balance(journal: Journal) -> dict[str, Decimal]:
    return {c: q for (a, c), q in journal.balances().items() if a == TRANSIT and q}
