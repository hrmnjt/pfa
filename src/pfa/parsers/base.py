"""What every statement parser produces, and the arithmetic that checks it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ..money import ZERO, has_marker, parse_amount


class ParseError(Exception):
    pass


@dataclass
class StatementRow:
    date: date
    description: str
    amount: Decimal  # signed change to the journal account: money in is positive
    row: int  # 1-based position in the statement, for the src tag
    balance: Decimal | None = None  # running balance after this row, in journal sign
    post_date: date | None = None


@dataclass
class ParsedStatement:
    source: str
    account: str
    currency: str
    file: Path
    rows: list[StatementRow] = field(default_factory=list)
    opening: Decimal | None = None
    closing: Decimal | None = None
    period_start: date | None = None
    period_end: date | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def start(self) -> date | None:
        return self.period_start or (min(r.date for r in self.rows) if self.rows else None)

    @property
    def end(self) -> date | None:
        """Statement end. Posting dates count: that is when the bank moved the money."""
        if self.period_end:
            return self.period_end
        if not self.rows:
            return None
        return max((r.post_date or r.date) for r in self.rows)


@dataclass
class CheckResult:
    ok: bool
    verified: bool  # False when the statement prints no balance to check against
    problems: list[str] = field(default_factory=list)


def parse_date(text: str, formats: list[str]) -> date | None:
    t = re.sub(r"\s+", " ", (text or "").strip())
    if not t:
        return None
    for fmt in formats:
        for candidate in (t, t.title()):  # %b is case-sensitive on some platforms
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def signed(text: str, invert: bool, credit_marker: str = "CR", debit_marker: str = "DR") -> Decimal:
    """A printed number in journal sign.

    CR always means money toward the account holder and DR away. An unmarked
    number is taken as printed, unless ``invert`` says the statement is
    written from the bank's side (a card statement printing what is owed).
    """
    value = parse_amount(text, credit_marker, debit_marker)
    if has_marker(text, credit_marker) or has_marker(text, debit_marker):
        return value
    return -value if invert else value


def fill_balances(stmt: ParsedStatement) -> None:
    """Derive opening and closing from the running balance when not printed."""
    with_balance = [r for r in stmt.rows if r.balance is not None]
    if not with_balance:
        return
    if stmt.opening is None and stmt.rows[0].balance is not None:
        stmt.opening = stmt.rows[0].balance - stmt.rows[0].amount
    if stmt.closing is None and stmt.rows[-1].balance is not None:
        stmt.closing = stmt.rows[-1].balance


def check_statement(stmt: ParsedStatement) -> CheckResult:
    """Opening balance plus every row must equal the closing balance.

    Where the statement prints a running balance, each row is checked too, so
    a failure names the first row that does not add up.
    """
    problems: list[str] = []
    fill_balances(stmt)

    running = stmt.opening
    for r in stmt.rows:
        if running is not None:
            running += r.amount
            if r.balance is not None and r.balance != running:
                problems.append(
                    f"row {r.row} ({r.date} {r.description[:40]!r}): balance should be "
                    f"{running} but the statement prints {r.balance}"
                )
                break
        if r.balance is not None:
            running = r.balance

    total = sum((r.amount for r in stmt.rows), ZERO)
    verified = stmt.opening is not None and stmt.closing is not None
    if verified and not problems and stmt.opening + total != stmt.closing:
        problems.append(
            f"opening {stmt.opening} + rows {total} = {stmt.opening + total}, "
            f"but the statement closes at {stmt.closing} "
            f"(off by {stmt.closing - stmt.opening - total})"
        )
    return CheckResult(ok=not problems, verified=verified and not problems, problems=problems)
