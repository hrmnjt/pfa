"""Investments are held in units with a purchase cost.

A bank statement only knows the money that left: "20,000 INR to the fund". The
units come from the fund's own statement, so they are recorded afterwards.
``record_units`` rewrites the purchase from::

    assets:ind:invest:ppfas      20,000.00 INR

to::

    assets:ind:invest:ppfas      265.957 PPFAS @@ 20,000.00 INR

after which net worth values the holding at the fund's price.
"""

from __future__ import annotations

from decimal import Decimal

from . import gitops
from .config import Config, account_type
from .hledger import HledgerError, Journal
from .importer import split_postings
from .journal import JournalEditError, Snapshot, edit_txn
from .money import fmt_amount, fmt_qty, quote_commodity
from .review import ReviewError


def record_units(cfg: Config, journal: Journal, txn_id: str, units: Decimal, commodity: str) -> None:
    txn = journal.by_id(txn_id)
    if txn is None:
        raise ReviewError(f"no transaction {txn_id}")
    parts = split_postings(cfg, txn)
    if not parts:
        raise ReviewError(f"{txn_id}: not a simple imported transaction; edit it by hand")
    own, counter = parts
    if account_type(counter.account) != "asset" or cfg.is_on_budget(counter.account):
        raise ReviewError(f"{txn_id}: {counter.account} is not an investment account")
    if units <= 0:
        raise ReviewError("units must be positive")
    paid = own.amounts[0]
    signed_units = units if paid.qty < 0 else -units  # money out buys units; money in sells them
    amount = f"{fmt_qty(signed_units, 3)} {quote_commodity(commodity)} @@ {fmt_amount(abs(paid.qty), paid.commodity)}"
    snapshot = Snapshot(sorted(cfg.home.glob("*.journal")))
    try:
        edit_txn(cfg, txn_id, set_amount=(counter.account, amount))
        journal.invalidate()
        journal.check()
    except (JournalEditError, HledgerError) as e:
        snapshot.restore()
        journal.invalidate()
        raise ReviewError(f"could not record units, nothing changed: {e}") from None
    gitops.commit(cfg, f"invest: {txn.date} {counter.account} {units} {commodity}")


def holdings(cfg: Config, journal: Journal) -> list[dict]:
    """Purchases into investment accounts, and whether their units are recorded."""
    out = []
    for t in journal.txns():
        if not t.id:
            continue
        parts = split_postings(cfg, t)
        if not parts:
            continue
        own, counter = parts
        if account_type(counter.account) != "asset" or cfg.is_on_budget(counter.account):
            continue
        if ":invest" not in counter.account:
            continue
        a = counter.amounts[0]
        out.append(
            {"txn": t, "account": counter.account, "paid": abs(own.amounts[0].qty),
             "currency": own.amounts[0].commodity, "units": a.qty if a.cost_total else None,
             "commodity": a.commodity if a.cost_total else ""}
        )  # fmt: skip
    return out
