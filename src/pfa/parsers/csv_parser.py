"""CSV statements. The column names come from the source's layout in pfa.toml."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from ..config import Source
from ..money import ZERO, AmountError
from .base import ParsedStatement, ParseError, StatementRow, parse_date, signed

DEFAULT_DATE_FORMATS = ["%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y", "%d/%m/%y"]


def read_text(path: Path, encoding: str | None = None) -> str:
    data = path.read_bytes()
    for enc in [encoding] if encoding else ["utf-8-sig", "utf-16", "cp1252"]:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    raise ParseError(f"{path.name}: cannot decode the file as text")


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _resolve_account(source: Source, path: Path, hint: str = "") -> str:
    if not source.accounts:
        return source.account
    name = path.name.lower()
    for haystack in (hint.lower(), name):
        found = [acct for key, acct in source.accounts.items() if haystack and key.lower() in haystack]
        if len(set(found)) == 1:
            return found[0]
    if source.account:
        return source.account
    keys = ", ".join(source.accounts)
    raise ParseError(
        f"{path.name}: cannot tell which {source.name} account this is. "
        f"Put one of these in the file name: {keys}"
    )


def parse_csv(path: Path, source: Source) -> list[ParsedStatement]:
    lay = source.layout
    text = read_text(path, lay.get("encoding"))
    table = list(csv.reader(io.StringIO(text), delimiter=lay.get("delimiter", ",")))

    date_col = _norm(lay.get("date", "Date"))
    amount_col = _norm(lay.get("amount", ""))
    debit_col, credit_col = _norm(lay.get("debit", "")), _norm(lay.get("credit", ""))
    if not amount_col and not (debit_col and credit_col):
        raise ParseError(f"source {source.name}: layout needs 'amount', or both 'debit' and 'credit'")
    need = {date_col} | ({amount_col} if amount_col else {debit_col, credit_col})

    header_at = next((i for i, row in enumerate(table) if need <= {_norm(c) for c in row}), None)
    if header_at is None:
        seen = next((row for row in table if len(row) > 2), [])
        raise ParseError(
            f"{path.name}: no header row with columns {sorted(need)}. "
            f"First wide row has: {[c.strip() for c in seen]}. Adjust [source.layout] for {source.name}."
        )
    cols = {_norm(c): i for i, c in reversed(list(enumerate(table[header_at])))}

    def cell(row: list[str], name: str) -> str:
        i = cols.get(_norm(name)) if name else None
        return row[i].strip() if i is not None and i < len(row) else ""

    formats = lay.get("date_formats", DEFAULT_DATE_FORMATS)
    desc_cols = lay.get("description", ["Description"])
    if isinstance(desc_cols, str):
        desc_cols = [desc_cols]
    missing = [c for c in desc_cols if _norm(c) not in cols]
    if missing:
        raise ParseError(f"{path.name}: description column(s) {missing} not found in {list(cols)}")
    cr, dr = lay.get("credit_marker", "CR"), lay.get("debit_marker", "DR")
    account_col = lay.get("account_column", "")
    skip = [re.compile(p, re.IGNORECASE) for p in lay.get("skip_description", [])]

    by_account: dict[str, ParsedStatement] = {}
    skipped = 0
    for n, row in enumerate(table[header_at + 1 :], start=1):
        if not any(c.strip() for c in row):
            continue
        d = parse_date(cell(row, date_col), formats)
        if d is None:
            skipped += 1  # footers, totals, notes
            continue
        description = " ".join(filter(None, (cell(row, c) for c in desc_cols)))
        if any(p.search(description) for p in skip):
            continue
        try:
            if amount_col:
                raw = cell(row, amount_col)
                if not raw:
                    continue
                amount = signed(raw, source.invert, cr, dr)
            else:
                d_raw, c_raw = cell(row, debit_col), cell(row, credit_col)
                debit = abs(signed(d_raw, False, cr, dr)) if d_raw else ZERO
                credit = abs(signed(c_raw, False, cr, dr)) if c_raw else ZERO
                if not debit and not credit:
                    continue
                amount = credit - debit
            bal_raw = cell(row, lay.get("balance", ""))
            balance = signed(bal_raw, source.invert, cr, dr) if bal_raw else None
        except AmountError as e:
            raise ParseError(f"{path.name} line {header_at + 1 + n}: {e}") from None

        account = _resolve_account(source, path, cell(row, account_col))
        stmt = by_account.setdefault(
            account, ParsedStatement(source.name, account, source.currency, path)
        )
        stmt.rows.append(
            StatementRow(
                date=d,
                description=description,
                amount=amount,
                row=n,
                balance=balance,
                post_date=parse_date(cell(row, lay.get("post_date", "")), formats),
            )
        )

    if not by_account:
        raise ParseError(f"{path.name}: header found but no transaction rows parsed")
    for stmt in by_account.values():
        _oldest_first(stmt)
        if skipped:
            stmt.notes.append(f"{skipped} non-transaction line(s) ignored")
    return list(by_account.values())


def _continuity(rows: list[StatementRow]) -> int:
    return sum(
        1
        for a, b in zip(rows, rows[1:], strict=False)
        if a.balance is not None and b.balance is not None and a.balance + b.amount == b.balance
    )


def _oldest_first(stmt: ParsedStatement) -> None:
    """Many exports list the newest row first. Put rows in the order they happened."""
    rows = stmt.rows
    if len(rows) < 2:
        return
    forward, backward = _continuity(rows), _continuity(rows[::-1])
    if backward > forward or (backward == forward and rows[0].date > rows[-1].date):
        rows.reverse()
