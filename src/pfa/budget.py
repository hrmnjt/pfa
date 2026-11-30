"""The envelope budget: one per currency, computed from the journal.

Only assignments are stored (budget.csv). Spending, rollover, available
balances and to-assign are worked out on every read from those assignments
plus the journal's transactions, so there is nothing to get out of step.

An envelope stays in the currency it is spent in. Nothing here converts one
currency into another: the remittance leaves the AED budget as spending from
an envelope, and arrives in the INR budget as rupees to assign.
"""

from __future__ import annotations

import calendar
import csv
import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from . import gitops
from .config import UNKNOWN_EXPENSE, Config, account_type, has_prefix
from .hledger import Txn
from .journal import atomic_write
from .money import ZERO

HEADER = ["month", "budget", "envelope", "amount"]
Key = tuple[str, str, str]  # (month, currency, envelope)


class BudgetError(Exception):
    pass


# ---- budget months -------------------------------------------------------------


def month_label(d: date, start_day: int = 1) -> str:
    """The budget month a date falls in.

    With ``start_day`` 1 that is the calendar month. Otherwise a month runs
    from that day to the day before it in the next month, and is named for the
    calendar month most of it falls in (from the 25th: 25 Nov - 24 Dec is
    "December").
    """
    y, m = d.year, d.month
    if start_day > 1:
        if d.day < start_day:
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        if start_day > 15:
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"{y}-{m:02d}"


def month_bounds(label: str, start_day: int = 1) -> tuple[date, date]:
    y, m = (int(x) for x in label.split("-"))
    if start_day == 1:
        return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    if start_day > 15:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    start = date(y, m, start_day)
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return start, date(ny, nm, start_day) - timedelta(days=1)


def shift_month(label: str, by: int) -> str:
    y, m = (int(x) for x in label.split("-"))
    total = y * 12 + (m - 1) + by
    return f"{total // 12}-{total % 12 + 1:02d}"


def valid_month(label: str) -> bool:
    try:
        y, m = (int(x) for x in label.split("-"))
    except ValueError:
        return False
    return len(label) == 7 and 1 <= m <= 12 and 1900 < y < 2200


# ---- assignments (budget.csv) ----------------------------------------------------


def read_assignments(cfg: Config) -> dict[Key, Decimal]:
    out: dict[Key, Decimal] = defaultdict(Decimal)
    if not cfg.budget_csv.exists():
        return out
    reader = csv.DictReader(io.StringIO(cfg.budget_csv.read_text(encoding="utf-8")))
    for n, row in enumerate(reader, start=2):
        month, cur, env = (row.get(k, "") or "" for k in ("month", "budget", "envelope"))
        month, cur, env = month.strip(), cur.strip(), env.strip()
        if not (month and cur and env):
            continue
        if not valid_month(month):
            raise BudgetError(f"budget.csv line {n}: {month!r} is not a month (YYYY-MM)")
        try:
            out[(month, cur, env)] += Decimal((row.get("amount") or "0").replace(",", "").strip())
        except ArithmeticError:
            raise BudgetError(f"budget.csv line {n}: {row.get('amount')!r} is not an amount") from None
    return out


def write_assignments(cfg: Config, data: dict[Key, Decimal]) -> None:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(HEADER)
    for (month, cur, env), amount in sorted(data.items()):
        if amount:
            writer.writerow([month, cur, env, f"{amount:.2f}"])
    atomic_write(cfg.budget_csv, buf.getvalue())


def assign(cfg: Config, month: str, currency: str, envelope: str, amount: Decimal) -> None:
    """Set what is assigned to an envelope for a month."""
    _validate(cfg, month, currency, envelope)
    data = read_assignments(cfg)
    data[(month, currency, envelope)] = amount
    write_assignments(cfg, data)
    gitops.commit(cfg, f"budget: {month} {currency} {display_name(envelope)} = {amount:.2f}")


def move(cfg: Config, month: str, currency: str, src: str, dst: str, amount: Decimal) -> None:
    """Move money between two envelopes: one assignment down, the other up."""
    _validate(cfg, month, currency, src)
    _validate(cfg, month, currency, dst)
    if src == dst:
        raise BudgetError("choose two different envelopes")
    if amount <= 0:
        raise BudgetError("the amount to move must be positive")
    data = read_assignments(cfg)
    data[(month, currency, src)] -= amount
    data[(month, currency, dst)] += amount
    write_assignments(cfg, data)
    gitops.commit(cfg, f"budget: {month} {currency} move {amount:.2f} {display_name(src)} -> {display_name(dst)}")


def _validate(cfg: Config, month: str, currency: str, envelope: str) -> None:
    if not valid_month(month):
        raise BudgetError(f"{month!r} is not a month (YYYY-MM)")
    if currency not in cfg.budget_currencies:
        raise BudgetError(f"there is no {currency} budget")
    if not envelope or any(c in envelope for c in ",\n\r\"") or len(envelope) > 120:
        raise BudgetError(f"{envelope!r} is not an envelope name")


def display_name(envelope: str) -> str:
    for prefix in ("expenses:", "assets:", "liabilities:"):
        if envelope.startswith(prefix):
            return envelope[len(prefix) :]
    return envelope


# ---- flows: what the journal says happened to on-budget money ----------------------


@dataclass
class Flow:
    txn: Txn
    month: str
    envelope: str | None  # None: income, money that arrives to be assigned
    amount: Decimal  # spending is positive for an envelope; income is positive


def _resolve(account: str, declared: set[str]) -> str:
    """The envelope an account's spending counts against.

    The deepest envelope that has ever been assigned to and covers the account
    wins, so assigning to ``expenses:transport`` gathers ``expenses:transport:fuel``
    until fuel gets an assignment of its own.
    """
    best = ""
    for env in declared:
        if has_prefix(account, env) and len(env) > len(best):
            best = env
    return best or account


def flows(cfg: Config, txns: list[Txn], currency: str, declared: set[str]) -> list[Flow]:
    out: list[Flow] = []
    for t in txns:
        on = ZERO
        for p in t.postings:
            if cfg.is_on_budget(p.account):
                on += sum((a.qty for a in p.amounts if a.commodity == currency), ZERO)
        if not on:
            continue
        month = month_label(t.date, cfg.month_start_day)
        tagged = t.tags.get("envelope", "")
        explained = ZERO
        for p in t.postings:
            if cfg.is_on_budget(p.account):
                continue
            for a in p.amounts:
                if a.commodity == currency:
                    value = a.qty
                elif a.cost_commodity == currency and a.cost_total:
                    value = a.cost_total if a.qty > 0 else -a.cost_total  # units bought at a cost
                else:
                    continue
                kind = account_type(p.account)
                if kind == "expense":
                    out.append(Flow(t, month, _resolve(p.account, declared), value))
                elif kind in ("income", "equity"):
                    out.append(Flow(t, month, None, -value))
                else:
                    # Money leaving the budget for cash, a saving space or an
                    # investment is spending from the envelope named for it.
                    out.append(Flow(t, month, tagged or _resolve(p.account, declared), value))
                explained -= value
        residual = on - explained
        if residual > 0:
            out.append(Flow(t, month, None, residual))  # arrived from another currency
        elif residual < 0:
            out.append(Flow(t, month, tagged or cfg.remittance_envelope, -residual))  # converted and sent
    return out


# ---- the computed budget -------------------------------------------------------


@dataclass
class EnvelopeMonth:
    name: str
    carry: Decimal = ZERO
    assigned: Decimal = ZERO
    spent: Decimal = ZERO

    @property
    def available(self) -> Decimal:
        return self.carry + self.assigned - self.spent

    @property
    def label(self) -> str:
        return display_name(self.name)


@dataclass
class Goal:
    account: str
    balance: Decimal
    target: Decimal

    @property
    def label(self) -> str:
        return display_name(self.account)

    @property
    def progress(self) -> float:
        return min(1.0, float(self.balance / self.target)) if self.target > 0 else 0.0


@dataclass
class MonthView:
    currency: str
    month: str
    start: date
    end: date
    income: Decimal = ZERO
    on_hand: Decimal = ZERO
    to_assign: Decimal = ZERO
    assigned_future: Decimal = ZERO
    envelopes: list[EnvelopeMonth] = field(default_factory=list)
    goals: list[Goal] = field(default_factory=list)

    @property
    def assigned(self) -> Decimal:
        return sum((e.assigned for e in self.envelopes), ZERO)

    @property
    def spent(self) -> Decimal:
        return sum((e.spent for e in self.envelopes), ZERO)

    @property
    def available(self) -> Decimal:
        return sum((e.available for e in self.envelopes), ZERO)

    @property
    def overspent(self) -> list[EnvelopeMonth]:
        return [e for e in self.envelopes if e.available < 0]

    def envelope(self, name: str) -> EnvelopeMonth | None:
        return next((e for e in self.envelopes if e.name == name), None)


def compute(cfg: Config, txns: list[Txn], assignments: dict[Key, Decimal], currency: str, upto: str) -> MonthView:
    """The budget for ``currency`` as it stands in month ``upto``."""
    declared = {env for (_, cur, env) in assignments if cur == currency}
    spent: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    income: dict[str, Decimal] = defaultdict(Decimal)
    for f in flows(cfg, txns, currency, declared):
        if f.envelope is None:
            income[f.month] += f.amount
        else:
            spent[f.month][f.envelope] += f.amount
    assigned: dict[str, dict[str, Decimal]] = defaultdict(dict)
    for (month, cur, env), amount in assignments.items():
        if cur == currency:
            assigned[month][env] = amount

    active = [m for m in (*spent, *income, *assigned) if m <= upto]
    start, end = month_bounds(upto, cfg.month_start_day)
    view = MonthView(currency, upto, start, end)
    view.assigned_future = sum((a for m, envs in assigned.items() if m > upto for a in envs.values()), ZERO)

    carry: dict[str, Decimal] = {}
    last_used: dict[str, str] = {}
    cum_income = cum_assigned = cum_spent = resets = ZERO
    month = min(active) if active else upto
    while True:
        for n in (*assigned.get(month, {}), *spent.get(month, {})):
            last_used[n] = month
        names = set(carry) | set(assigned.get(month, {})) | set(spent.get(month, {}))
        if month == upto:
            # A new month lists the envelopes in use, at zero, ready to be assigned
            # to: anything ever assigned to, or spent from in the past year.
            names |= declared | {n for n, m in last_used.items() if m >= shift_month(upto, -12)}
        rows = [
            EnvelopeMonth(n, carry.get(n, ZERO), assigned.get(month, {}).get(n, ZERO), spent.get(month, {}).get(n, ZERO))
            for n in names
        ]
        cum_income += income.get(month, ZERO)
        cum_assigned += sum((r.assigned for r in rows), ZERO)
        cum_spent += sum((r.spent for r in rows), ZERO)
        if month == upto:
            view.income = income.get(month, ZERO)
            view.on_hand = cum_income - cum_spent
            # Money on hand minus everything already sitting in envelopes.
            view.to_assign = cum_income - cum_assigned - resets
            view.envelopes = sorted(rows, key=lambda r: (not r.name.startswith("expenses:"), r.name))
            break
        carry = {}
        for r in rows:
            if r.available < 0 and cfg.overspending == "reset":
                # The YNAB rule: an uncovered negative returns to zero next
                # month and comes off to-assign.
                resets += -r.available
            elif r.available:
                carry[r.name] = r.available
        month = shift_month(month, 1)

    balances: dict[str, Decimal] = defaultdict(Decimal)
    for t in txns:
        for p in t.postings:
            if p.account in cfg.goals:
                balances[p.account] += sum((a.qty for a in p.amounts if a.commodity == currency), ZERO)
    view.goals = [Goal(a, balances[a], target) for a, target in cfg.goals.items() if a in balances]
    return view


def envelope_flows(cfg: Config, txns: list[Txn], assignments: dict[Key, Decimal], currency: str, month: str, envelope: str) -> list[Flow]:
    declared = {env for (_, cur, env) in assignments if cur == currency}
    return [f for f in flows(cfg, txns, currency, declared) if f.month == month and f.envelope == envelope]


def averages(cfg: Config, txns: list[Txn], assignments: dict[Key, Decimal], currency: str, before: str, lookback: int = 12) -> dict[str, Decimal]:
    """Average monthly spend per envelope over the months before ``before``."""
    declared = {env for (_, cur, env) in assignments if cur == currency}
    first = shift_month(before, -lookback)
    totals: dict[str, Decimal] = defaultdict(Decimal)
    months: set[str] = set()
    for f in flows(cfg, txns, currency, declared):
        if first <= f.month < before:
            months.add(f.month)
            if f.envelope is not None:
                totals[f.envelope] += f.amount
    if not months:
        return {}
    span = len({shift_month(min(months), i) for i in range(lookback) if shift_month(min(months), i) < before})
    return {env: total / max(span, 1) for env, total in totals.items()}


def seed(cfg: Config, txns: list[Txn], currency: str, month: str, lookback: int = 12) -> int:
    """Fill empty assignments for ``month`` from real average spending."""
    _validate(cfg, month, currency, "x")
    data = read_assignments(cfg)
    added = 0
    for env, avg in averages(cfg, txns, data, currency, month, lookback).items():
        if env == UNKNOWN_EXPENSE or avg <= 0 or data.get((month, currency, env)):
            continue
        data[(month, currency, env)] = avg.quantize(Decimal(1), rounding=ROUND_HALF_UP)
        added += 1
    if added:
        write_assignments(cfg, data)
        gitops.commit(cfg, f"budget: {month} {currency} seeded {added} envelope(s) from averages")
    return added
