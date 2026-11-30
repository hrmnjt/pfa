from datetime import date
from decimal import Decimal as D

import pytest

from pfa import analytics, prices
from pfa.hledger import Journal
from pfa.investments import holdings, record_units

TODAY = date(2026, 12, 15)


@pytest.fixture
def built(imported):
    analytics.rebuild(imported, Journal(imported), TODAY)
    return imported


def test_rebuild_loads_the_journal_prices_and_budget(built):
    con = analytics.connect(built)
    try:
        tables = {r["table_name"] for r in analytics.rows(con, "SELECT table_name FROM information_schema.tables")}
        assert {"postings", "txns", "prices", "budget", "remittances", "networth", "spend", "monthly_spend"} <= tables
        n = analytics.rows(con, "SELECT count(*) AS n, count(DISTINCT txnidx) AS t FROM postings")[0]
        assert n["t"] == len(Journal(built).txns()) and n["n"] >= 2 * n["t"] - 30
        # every transaction balances per commodity, except the ones that convert
        off = analytics.rows(con, "SELECT txnidx FROM postings GROUP BY txnidx, commodity HAVING sum(amount) <> 0")
        assert len(off) == 3 * 2  # three remittances, two commodities each
    finally:
        con.close()


def test_database_is_disposable(built):
    built.duckdb_path.unlink()
    assert analytics.stale(built)
    with pytest.raises(analytics.AnalyticsError):
        analytics.connect(built)
    analytics.rebuild(built, Journal(built), TODAY)
    assert not analytics.stale(built)


def test_category_averages_and_ranges(built):
    con = analytics.connect(built)
    try:
        stats = {(r["category"], r["currency"]): r for r in analytics.category_stats(con, "2026-12")}
        rent = stats[("expenses:housing:rent", "AED")]
        assert (rent["months"], rent["average"], rent["low"], rent["high"]) == (3, 7500, 7500, 7500)
        assert ("expenses:groceries", "INR") in stats and ("expenses:groceries", "AED") in stats
        # the unfinished current month is left out
        assert {r["months"] for r in analytics.category_stats(con, "2026-11") if r["category"] == "expenses:housing:rent"} == {2}
    finally:
        con.close()


def test_subscriptions_are_found(built):
    con = analytics.connect(built)
    try:
        subs = {s["payee_key"]: s for s in analytics.subscriptions(con)}
    finally:
        con.close()
    netflix = next(s for k, s in subs.items() if "NETFLIX" in k)
    assert netflix["cadence"] == "monthly" and netflix["typical"] == D("39.00") and netflix["per_year"] == D("468.00")
    assert any("SPOTIFY" in k for k in subs)
    assert not any("CARREFOUR" in k for k in subs)  # frequent, but never the same amount


def test_remittance_cost_against_a_market_rate(built):
    journal = Journal(built)
    rows = analytics.remittances(built, journal.txns())
    assert len(rows) == 3
    first = rows[0]
    assert first["sent"] == D(5000) and first["sent_currency"] == "AED" and first["received_currency"] == "INR"
    assert first["rate"] == first["received"] / 5000 and first["market_rate"] is None and first["cost"] is None
    prices.add_price(built, first["sent_date"], "AED", D("23.50"), "INR")
    rows = analytics.remittances(built, journal.txns())
    assert rows[0]["market_rate"] == D("23.50")
    assert rows[0]["cost"] == D(5000) * D("23.50") - first["received"] and rows[0]["cost"] > 0


def test_net_worth_converts_only_for_reporting(built):
    journal = Journal(built)
    series = analytics.networth(built, journal.txns(), TODAY)
    last = max(r["month_end"] for r in series)
    latest = [r for r in series if r["month_end"] == last]
    hdfc = next(r for r in latest if r["account"] == "assets:ind:nro:hdfc")
    assert hdfc["commodity"] == "INR" and hdfc["currency"] == "AED"
    assert 0 < hdfc["value"] < hdfc["quantity"]  # rupees valued in dirhams at the remittance rate
    enbd = next(r for r in latest if r["account"] == "assets:uae:current:enbd")
    assert enbd["value"] == enbd["quantity"]
    con = analytics.connect(built)
    try:
        net = analytics.networth_series(con)
    finally:
        con.close()
    assert len(net) == 4 and net[-1]["unpriced"] == 0 and net[-1]["liabilities"] < 0 < net[-1]["net"]


def test_investment_units_and_fund_price(built):
    journal = Journal(built)
    pending = [h for h in holdings(built, journal) if h["units"] is None]
    assert len(pending) == 3 and all(h["paid"] == D(20000) for h in pending)
    record_units(built, journal, pending[0]["txn"].id, D("250"), "PPFAS")
    journal = Journal(built)
    journal.check()
    assert journal.balance("assets:ind:invest:ppfas", "PPFAS") == D(250)
    assert len([h for h in holdings(built, journal) if h["units"] is None]) == 2
    book = prices.load_book(built, journal.txns())
    assert book.rate("PPFAS", "INR", TODAY) == D(80)  # implied by the purchase: 20,000 / 250
    prices.add_price(built, date(2026, 12, 1), "PPFAS", D("90"), "INR")
    book = prices.load_book(built, journal.txns())
    assert book.rate("PPFAS", "INR", TODAY) == D(90)
    assert book.rate("PPFAS", "AED", TODAY) is not None  # through INR


def test_price_book_takes_the_latest_rate_on_or_before_a_date():
    P = prices.Price
    book = prices.PriceBook([P(date(2026, 1, 1), "AED", D(22), "INR"), P(date(2026, 3, 1), "AED", D(23), "INR")])
    assert book.rate("AED", "INR", date(2026, 2, 1)) == D(22)
    assert book.rate("AED", "INR", date(2026, 3, 1)) == D(23)
    assert book.rate("INR", "AED", date(2026, 3, 5)) == 1 / D(23)
    assert book.rate("AED", "INR", date(2025, 12, 31)) is None
    assert book.rate("AED", "AED", date(2020, 1, 1)) == 1


def test_queries_are_read_only_and_sandboxed(built):
    cols, data = analytics.run_query(built, "SELECT currency, count(*) AS n FROM spend GROUP BY currency ORDER BY currency;")
    assert cols == ["currency", "n"] and [r[0] for r in data] == ["AED", "INR"]
    for bad, why in [
        ("DELETE FROM postings", "only SELECT"),
        ("SELECT 1; DROP TABLE postings", "single statement"),
        ("", "no query"),
        ("ATTACH 'x.db'", "only SELECT"),
    ]:
        with pytest.raises(analytics.AnalyticsError, match=why):
            analytics.run_query(built, bad)
    for sneaky in (
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_text('/etc/hostname')",
        "SELECT * FROM 'https://example.com/x.parquet'",
        "WITH x AS (SELECT 1) SELECT * FROM glob('/etc/*')",
    ):
        with pytest.raises(analytics.AnalyticsError):
            analytics.run_query(built, sneaky)
    con = analytics.connect(built)
    try:
        with pytest.raises(Exception, match="(?i)read-only|locked|permission"):
            con.execute("CREATE TABLE t AS SELECT 1")
        with pytest.raises(Exception, match="(?i)locked"):
            con.execute("SET enable_external_access = true")
    finally:
        con.close()
    assert len(analytics.run_query(built, "SELECT * FROM postings", limit=7)[1]) == 7
