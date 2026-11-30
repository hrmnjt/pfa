"""Amount parsing and formatting. All arithmetic is exact ``Decimal``."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

ZERO = Decimal(0)
CENT = Decimal("0.01")

_NUMERIC = re.compile(r"^[+\-(]?\s*[\d,]*\.?\d+\s*\)?\s*(CR|DR|Cr|Dr|cr|dr)?$")
_CURRENCY_NOISE = re.compile(r"(AED|INR|USD|Rs\.?|₹|د\.إ)", re.IGNORECASE)


class AmountError(ValueError):
    pass


def looks_numeric(text: str) -> bool:
    """True for tokens such as ``1,234.50``, ``-12.00``, ``(45.10)`` or ``300.00CR``."""
    t = text.strip()
    return bool(t) and any(c.isdigit() for c in t) and bool(_NUMERIC.match(t))


def parse_amount(text: str, credit_marker: str = "CR", debit_marker: str = "DR") -> Decimal:
    """Parse a bank-printed amount.

    Handles thousands separators (Western and Indian grouping), parentheses
    for negatives, and trailing CR/DR markers. A CR marker is returned as a
    positive number and DR as negative; the caller decides what that means.
    """
    t = _CURRENCY_NOISE.sub("", text or "").strip()
    if not t:
        raise AmountError("empty amount")
    sign = 1
    upper = t.upper()
    if credit_marker and upper.endswith(credit_marker.upper()):
        t = t[: -len(credit_marker)].strip()
    elif debit_marker and upper.endswith(debit_marker.upper()):
        t = t[: -len(debit_marker)].strip()
        sign = -1
    if t.startswith("(") and t.endswith(")"):
        t = t[1:-1].strip()
        sign = -sign
    if t.endswith("-"):  # trailing minus, as some statements print
        t = "-" + t[:-1]
    t = t.replace(",", "").replace(" ", "")
    try:
        return sign * Decimal(t)
    except InvalidOperation:
        raise AmountError(f"not an amount: {text!r}") from None


def has_marker(text: str, marker: str) -> bool:
    return bool(marker) and (text or "").strip().upper().endswith(marker.upper())


def fmt_qty(qty: Decimal, places: int = 2) -> str:
    """``1234.5`` -> ``1,234.50``. Keeps extra precision if the value has it."""
    exponent = qty.as_tuple().exponent
    actual = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    places = max(places, min(actual, 8))
    return f"{qty:,.{places}f}"


def quote_commodity(symbol: str) -> str:
    return symbol if re.fullmatch(r"[A-Za-z]+", symbol) else f'"{symbol}"'


def fmt_amount(qty: Decimal, commodity: str, places: int = 2) -> str:
    """Journal form, commodity on the right: ``1,234.50 AED``."""
    return f"{fmt_qty(qty, places)} {quote_commodity(commodity)}"


def to_decimal(value: str | int | float | Decimal) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value).replace(",", "").strip())
    except InvalidOperation:
        raise AmountError(f"not a number: {value!r}") from None
