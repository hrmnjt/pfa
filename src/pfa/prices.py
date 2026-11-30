"""Exchange rates and fund prices.

Two sources, both in the journal: ``P`` lines in prices.journal, and the rate
implied by any transaction that converts one commodity into another (the
remittance, a fund purchase). The second kind needs no data entry.
"""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from .config import Config
from .hledger import Txn
from .journal import atomic_write
from .money import fmt_qty, quote_commodity

_P_LINE = re.compile(r'^P\s+(\d{4}-\d{2}-\d{2})\s+("[^"]+"|\S+)\s+([\d,.\-]+)\s*("[^"]+"|\S+)')


@dataclass(frozen=True)
class Price:
    date: date
    commodity: str
    price: Decimal
    quote: str
    implied: bool = False


def read_price_file(cfg: Config) -> list[Price]:
    out: list[Price] = []
    if not cfg.prices_journal.exists():
        return out
    for line in cfg.prices_journal.read_text(encoding="utf-8").splitlines():
        m = _P_LINE.match(line.strip())
        if not m:
            continue
        try:
            price = Decimal(m.group(3).replace(",", ""))
        except InvalidOperation:
            continue
        out.append(Price(date.fromisoformat(m.group(1)), m.group(2).strip('"'), price, m.group(4).strip('"')))
    return out


def implied_prices(txns: list[Txn]) -> list[Price]:
    out = []
    for t in txns:
        for p in t.postings:
            for a in p.amounts:
                if a.cost_commodity and a.cost_total and a.qty:
                    out.append(Price(t.date, a.commodity, a.cost_total / abs(a.qty), a.cost_commodity, True))
    return out


class PriceBook:
    """Latest known rate on or before a date. Entered prices beat implied ones."""

    def __init__(self, prices: list[Price]):
        self._series: dict[tuple[str, str], list[tuple[date, Decimal]]] = defaultdict(list)
        entered = {(p.date, p.commodity, p.quote) for p in prices if not p.implied}
        for p in prices:
            if p.implied and (p.date, p.commodity, p.quote) in entered:
                continue
            if p.price > 0:
                self._series[(p.commodity, p.quote)].append((p.date, p.price))
        for series in self._series.values():
            series.sort()

    def _direct(self, frm: str, to: str, on: date) -> tuple[date, Decimal] | None:
        best: tuple[date, Decimal] | None = None
        for key, invert in (((frm, to), False), ((to, frm), True)):
            series = self._series.get(key)
            if not series:
                continue
            i = bisect.bisect_right(series, (on, Decimal("Infinity")))
            if i:
                d, price = series[i - 1]
                if best is None or d > best[0]:
                    best = (d, 1 / price if invert else price)
        return best

    def rate(self, frm: str, to: str, on: date) -> Decimal | None:
        """How many ``to`` one ``frm`` is worth on ``on``; None if unknown."""
        if frm == to:
            return Decimal(1)
        direct = self._direct(frm, to, on)
        if direct:
            return direct[1]
        middles = {k[1] for k in self._series if k[0] == frm} | {k[0] for k in self._series if k[1] == frm}
        for mid in middles:
            a, b = self._direct(frm, mid, on), self._direct(mid, to, on)
            if a and b:
                return a[1] * b[1]
        return None

    def commodities(self) -> set[str]:
        return {c for pair in self._series for c in pair}


def load_book(cfg: Config, txns: list[Txn]) -> PriceBook:
    return PriceBook(read_price_file(cfg) + implied_prices(txns))


def add_price(cfg: Config, on: date, commodity: str, price: Decimal, quote: str) -> None:
    text = cfg.prices_journal.read_text(encoding="utf-8") if cfg.prices_journal.exists() else ""
    if text and not text.endswith("\n"):
        text += "\n"
    line = f"P {on.isoformat()} {quote_commodity(commodity)} {fmt_qty(price, 2)} {quote_commodity(quote)}\n"
    atomic_write(cfg.prices_journal, text + line)
