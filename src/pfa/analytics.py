"""DuckDB analytics: a disposable copy of the journal, rebuilt on demand.

``rebuild`` loads ``hledger print -O csv``, the price file and the budget file
into tables, plus a few derived ones. Nothing here is ever edited by hand or
read back into the journal: if the database is lost or wrong, delete it and
rebuild.
"""

from __future__ import annotations

import calendar
import csv
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb

from .budget import read_assignments
from .config import Config, account_type
from .hledger import Journal, Txn
from .importer import split_postings
from .prices import PriceBook, implied_prices, load_book, read_price_file
from .rules import payee_key


class AnalyticsError(Exception):
    pass


# ---- derived data, computed from the journal -----------------------------------


def remittances(cfg: Config, txns: list[Txn]) -> list[dict]:
    """Each paired conversion: what was sent, what arrived, and what it cost.

    The rate received is the one the two statements give, fees included. The
    cost is measured against the market rate in prices.journal for that day,
    when there is one.
    """
    by_id = {t.id: t for t in txns if t.id}
    market = PriceBook(read_price_file(cfg))
    out = []
    for t in txns:
        other = by_id.get(t.tags.get("pair", ""))
        if not other:
            continue
        converted = next((a for p in t.postings for a in p.amounts if a.cost_commodity and a.cost_total), None)
        if not converted:
            continue
        mine, theirs = split_postings(cfg, t), split_postings(cfg, other)
        if not mine or not theirs:
            continue
        legs = sorted(((other, theirs[0]), (t, mine[0])), key=lambda leg: leg[1].amounts[0].qty)
        (sent_txn, sent), (recv_txn, recv) = legs
        s, r = sent.amounts[0], recv.amounts[0]
        if s.commodity == r.commodity or not s.qty:
            continue
        rate = r.qty / abs(s.qty)
        reference = market.rate(s.commodity, r.commodity, sent_txn.date)
        out.append(
            {
                "sent_date": sent_txn.date,
                "received_date": recv_txn.date,
                "from_account": sent.account,
                "to_account": recv.account,
                "sent": abs(s.qty),
                "sent_currency": s.commodity,
                "received": r.qty,
                "received_currency": r.commodity,
                "rate": rate,
                "market_rate": reference,
                "cost": (abs(s.qty) * reference - r.qty) if reference else None,
                "cost_pct": float((reference - rate) / reference * 100) if reference else None,
            }
        )
    return sorted(out, key=lambda x: x["sent_date"])


def month_ends(first: date, last: date) -> list[date]:
    out = []
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        out.append(min(date(y, m, calendar.monthrange(y, m)[1]), last))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def networth(cfg: Config, txns: list[Txn], today: date | None = None) -> list[dict]:
    """Month-end value of every asset and liability in the reporting currency.

    Budgets are never converted; only this report is.
    """
    moves = sorted(
        ((p.date or t.date, p.account, a.commodity, a.qty) for t in txns for p in t.postings for a in p.amounts
         if account_type(p.account) in ("asset", "liability")),
        key=lambda m: m[0],
    )  # fmt: skip
    if not moves:
        return []
    book = load_book(cfg, txns)
    last = max(moves[-1][0], today) if today else moves[-1][0]
    balances: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    out, i = [], 0
    for end in month_ends(moves[0][0], last):
        while i < len(moves) and moves[i][0] <= end:
            _, account, commodity, qty = moves[i]
            balances[(account, commodity)] += qty
            i += 1
        for (account, commodity), qty in sorted(balances.items()):
            if not qty:
                continue
            rate = book.rate(commodity, cfg.reporting_currency, end)
            out.append(
                {
                    "month_end": end,
                    "account": account,
                    "commodity": commodity,
                    "quantity": qty,
                    "value": qty * rate if rate is not None else None,
                    "currency": cfg.reporting_currency,
                }
            )
    return out


# ---- rebuild ---------------------------------------------------------------------


def _load(con: duckdb.DuckDBPyConnection, tmp: Path, name: str, columns: dict[str, str], rows: list[dict]) -> int:
    """Create a typed table from Python rows by way of a temporary CSV."""
    path = tmp / f"{name}.csv"
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        for row in rows:
            writer.writerow(["" if row.get(c) is None else row[c] for c in columns])
    spec = ", ".join(f"'{c}': '{t}'" for c, t in columns.items())
    con.execute(
        f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM read_csv(?, header=true, nullstr='', columns={{{spec}}})",
        [str(path)],
    )
    path.unlink()
    return len(rows)


VIEWS = """
CREATE OR REPLACE VIEW spend AS
SELECT p.date, strftime(p.date, '%Y-%m') AS month, p.account AS category, p.commodity AS currency,
       p.amount, p.description, t.payee_key, t.source, p.txnidx
FROM postings p LEFT JOIN txns t USING (txnidx)
WHERE p.account LIKE 'expenses:%';

CREATE OR REPLACE VIEW income AS
SELECT p.date, strftime(p.date, '%Y-%m') AS month, p.account AS category, p.commodity AS currency,
       -p.amount AS amount, p.description, t.payee_key, t.source, p.txnidx
FROM postings p LEFT JOIN txns t USING (txnidx)
WHERE p.account LIKE 'income:%';

CREATE OR REPLACE VIEW monthly_spend AS
SELECT month, category, currency, sum(amount) AS total FROM spend GROUP BY ALL;
"""


def rebuild(cfg: Config, journal: Journal, today: date | None = None) -> dict[str, int]:
    """Delete the database and build it again from the journal."""
    txns = journal.txns()
    tmp = cfg.cache_dir
    tmp.mkdir(parents=True, exist_ok=True)
    for stale in (cfg.duckdb_path, cfg.duckdb_path.with_suffix(".duckdb.wal")):
        stale.unlink(missing_ok=True)
    con = duckdb.connect(str(cfg.duckdb_path))
    counts: dict[str, int] = {}
    try:
        raw = tmp / "print.csv"
        raw.write_text(journal.run("print", "-I", "-O", "csv"), encoding="utf-8")
        con.execute(
            """CREATE TABLE postings AS
               SELECT txnidx::INTEGER AS txnidx, date::DATE AS date, status, description, comment, account,
                      replace(amount, ',', '')::DECIMAL(24,6) AS amount, commodity,
                      "posting-comment" AS posting_comment
               FROM read_csv(?, header=true, all_varchar=true)""",
            [str(raw)],
        )
        raw.unlink()
        counts["postings"] = con.execute("SELECT count(*) FROM postings").fetchone()[0]

        counts["txns"] = _load(
            con, tmp, "txns",
            {"txnidx": "INTEGER", "date": "DATE", "description": "VARCHAR", "payee_key": "VARCHAR",
             "id": "VARCHAR", "src": "VARCHAR", "source": "VARCHAR", "pair": "VARCHAR", "xfer": "VARCHAR",
             "review": "VARCHAR", "statement": "VARCHAR"},
            [
                {"txnidx": t.index, "date": t.date, "description": t.description,
                 "payee_key": payee_key(t.description), "id": t.id, "src": t.src,
                 "source": t.src.split("/", 1)[0] if "/" in t.src else None, "pair": t.tags.get("pair"),
                 "xfer": t.tags.get("xfer"), "review": t.tags.get("review"), "statement": t.tags.get("statement")}
                for t in txns
            ],
        )  # fmt: skip
        counts["prices"] = _load(
            con, tmp, "prices",
            {"date": "DATE", "commodity": "VARCHAR", "price": "DECIMAL(24,8)", "quote": "VARCHAR", "implied": "BOOLEAN"},
            [{"date": p.date, "commodity": p.commodity, "price": f"{p.price:.8f}", "quote": p.quote, "implied": p.implied}
             for p in read_price_file(cfg) + implied_prices(txns)],
        )  # fmt: skip
        counts["budget"] = _load(
            con, tmp, "budget",
            {"month": "VARCHAR", "budget": "VARCHAR", "envelope": "VARCHAR", "amount": "DECIMAL(18,2)"},
            [{"month": m, "budget": c, "envelope": e, "amount": a} for (m, c, e), a in sorted(read_assignments(cfg).items())],
        )  # fmt: skip
        counts["remittances"] = _load(
            con, tmp, "remittances",
            {"sent_date": "DATE", "received_date": "DATE", "from_account": "VARCHAR", "to_account": "VARCHAR",
             "sent": "DECIMAL(18,2)", "sent_currency": "VARCHAR", "received": "DECIMAL(18,2)",
             "received_currency": "VARCHAR", "rate": "DOUBLE", "market_rate": "DOUBLE", "cost": "DOUBLE",
             "cost_pct": "DOUBLE"},
            remittances(cfg, txns),
        )  # fmt: skip
        counts["networth"] = _load(
            con, tmp, "networth",
            {"month_end": "DATE", "account": "VARCHAR", "commodity": "VARCHAR", "quantity": "DECIMAL(24,6)",
             "value": "DOUBLE", "currency": "VARCHAR"},
            networth(cfg, txns, today),
        )  # fmt: skip
        con.execute(VIEWS)
    finally:
        con.close()
    return counts


# ---- reading -----------------------------------------------------------------------


def connect(cfg: Config) -> duckdb.DuckDBPyConnection:
    """A locked-down, read-only connection: it cannot write, read files or reach the network."""
    if not cfg.duckdb_path.exists():
        raise AnalyticsError("analytics.duckdb has not been built yet. Run `pfa rebuild`.")
    con = duckdb.connect(str(cfg.duckdb_path), read_only=True)
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def stale(cfg: Config) -> bool:
    """True when the journal, prices or budget changed after the last rebuild."""
    if not cfg.duckdb_path.exists():
        return True
    built = cfg.duckdb_path.stat().st_mtime
    inputs = [*cfg.home.glob("*.journal"), cfg.budget_csv]
    return any(p.exists() and p.stat().st_mtime > built for p in inputs)


def rows(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> list[dict]:
    cur = con.execute(sql, params or [])
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


_FILLED = """
WITH months AS (SELECT DISTINCT currency, month FROM spend WHERE month < ?),
     firsts AS (SELECT category, currency, min(month) AS first FROM spend GROUP BY ALL),
     filled AS (
       SELECT f.category, f.currency, m.month, coalesce(s.total, 0) AS total
       FROM firsts f JOIN months m ON m.currency = f.currency AND m.month >= f.first
       LEFT JOIN monthly_spend s ON s.category = f.category AND s.currency = f.currency AND s.month = m.month)
"""


def category_stats(con, before: str) -> list[dict]:
    """Average and range of monthly spend per category and currency.

    Months are counted from a category's first appearance, with empty months
    as zero, and the unfinished current month is left out.
    """
    return rows(
        con,
        _FILLED
        + """SELECT category, currency, count(*) AS months, count(*) FILTER (total > 0) AS active,
                    avg(total) AS average, min(total) AS low, max(total) AS high, sum(total) AS total,
                    stddev_pop(total) / nullif(avg(total), 0) AS variation
             FROM filled GROUP BY ALL ORDER BY currency, average DESC""",
        [before],
    )


def irregular(con, before: str) -> list[dict]:
    """Categories whose spend comes and goes: candidates for cutting."""
    return [
        r for r in category_stats(con, before)
        if r["months"] >= 3 and r["average"] and (r["variation"] or 0) > 0.6 and r["category"] != "expenses:unknown"
    ]  # fmt: skip


def subscriptions(con) -> list[dict]:
    """Payees that recur at a similar amount each month or each year."""
    return rows(
        con,
        """WITH s AS (
             SELECT payee_key, currency, category, date, amount,
                    date_diff('day', lag(date) OVER (PARTITION BY payee_key, currency ORDER BY date), date) AS gap
             FROM spend WHERE amount > 0 AND payee_key IS NOT NULL AND category <> 'expenses:unknown'),
           g AS (
             SELECT payee_key, currency, mode(category) AS category, count(*) AS charges,
                    median(amount) AS typical, min(amount) AS low, max(amount) AS high,
                    median(gap) AS gap, max(date) AS last_charge
             FROM s GROUP BY payee_key, currency)
           SELECT *, CASE WHEN gap BETWEEN 26 AND 35 THEN 'monthly' ELSE 'yearly' END AS cadence,
                  CASE WHEN gap BETWEEN 26 AND 35 THEN typical * 12 ELSE typical END AS per_year
           FROM g
           WHERE (high - low) <= 0.15 * typical
             AND ((charges >= 3 AND gap BETWEEN 26 AND 35) OR (charges >= 2 AND gap BETWEEN 350 AND 380))
           ORDER BY currency, per_year DESC""",
    )


def monthly_by_category(con, currency: str, months: int = 12, top: int = 6) -> tuple[list[str], dict[str, list[float]]]:
    """Month labels and one series per top category (the rest folded into 'other')."""
    data = rows(con, "SELECT month, category, total FROM monthly_spend WHERE currency = ? ORDER BY month", [currency])
    labels = sorted({r["month"] for r in data})[-months:]
    totals: dict[str, float] = defaultdict(float)
    for r in data:
        if r["month"] in labels:
            totals[r["category"]] += float(r["total"])
    keep = [c for c, _ in sorted(totals.items(), key=lambda kv: -kv[1])[:top]]
    series = {c: [0.0] * len(labels) for c in keep}
    other = [0.0] * len(labels)
    for r in data:
        if r["month"] not in labels:
            continue
        i = labels.index(r["month"])
        (series[r["category"]] if r["category"] in series else other)[i] += float(r["total"])
    if any(other):
        series["other"] = other
    return labels, series


def networth_series(con) -> list[dict]:
    return rows(
        con,
        """SELECT month_end,
                  sum(value) FILTER (account LIKE 'assets:%') AS assets,
                  sum(value) FILTER (account LIKE 'liabilities:%') AS liabilities,
                  sum(value) AS net,
                  count(*) FILTER (value IS NULL) AS unpriced
           FROM networth GROUP BY month_end ORDER BY month_end""",
    )


def networth_latest(con) -> list[dict]:
    return rows(
        con,
        """SELECT account, commodity, quantity, value, currency FROM networth
           WHERE month_end = (SELECT max(month_end) FROM networth) ORDER BY account, commodity""",
    )


def remittance_rows(con) -> list[dict]:
    return rows(con, "SELECT * FROM remittances ORDER BY sent_date")


# ---- plain-language questions ---------------------------------------------------------

_ALLOWED_START = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)


def schema_text(con) -> str:
    out = []
    for (name,) in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' ORDER BY table_name"
    ).fetchall():
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
            [name],
        ).fetchall()
        out.append(f"{name}(" + ", ".join(f"{c} {t}" for c, t in cols) + ")")
    return "\n".join(out)


def run_query(cfg: Config, sql: str, limit: int = 500) -> tuple[list[str], list[tuple]]:
    """Run one SELECT against the read-only database and return up to ``limit`` rows."""
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise AnalyticsError("there is no query to run")
    if ";" in sql:
        raise AnalyticsError("only a single statement can be run")
    if not _ALLOWED_START.match(sql):
        raise AnalyticsError("only SELECT queries can be run here")
    con = connect(cfg)
    try:
        cur = con.execute(f"SELECT * FROM ({sql}) AS q LIMIT {int(limit)}")
        return [d[0] for d in cur.description], cur.fetchall()
    except duckdb.Error as e:
        raise AnalyticsError(str(e).splitlines()[0]) from None
    finally:
        con.close()
