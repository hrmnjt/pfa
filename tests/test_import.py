"""The pipeline end to end, against a simulation whose true balances are known."""

from datetime import date
from decimal import Decimal as D

from pfa import accounts, gitops
from pfa.config import TRANSIT
from pfa.demo import simulate, write_statements
from pfa.hledger import Journal
from pfa.importer import Importer, row_ids
from pfa.parsers import parse_file

END = date(2026, 11, 30)


def test_import_reproduces_the_simulated_balances(imported, journal):
    acc, _ = simulate(3, END)
    balances = journal.balances()
    for a in acc.values():
        assert balances[(a.name, a.currency)] == a.balance(END), a.name
    journal.check()  # every statement's balance assertion holds


def test_transfers_net_to_zero_in_every_currency(journal):
    assert accounts.transit_balance(journal) == {}
    assert any(p.account == TRANSIT for t in journal.txns() for p in t.postings)


def test_every_imported_row_traces_to_its_statement(imported, journal):
    rows = [t for t in journal.txns() if t.id]
    assert len(rows) > 150
    for t in rows:
        source, rest = t.src.split("/", 1)
        name, row = rest.rsplit("#", 1)
        assert (imported.statements_dir / source / name).exists() and int(row) >= 1
    assert len({t.id for t in rows}) == len(rows)


def test_card_purchase_keeps_its_purchase_date(journal):
    dated = [(t, p) for t in journal.txns() for p in t.postings if p.account.startswith("liabilities:cc:enbd") and p.date]
    assert dated  # the statement balance is checked on posting dates, the budget uses the purchase date
    assert all(p.date >= t.date for t, p in dated)


def test_remittance_records_the_real_rate(journal):
    legs = [t for t in journal.txns() if t.tags.get("pair") and any(a.cost_total for p in t.postings for a in p.amounts)]
    assert len(legs) == 3
    for t in legs:
        amount = next(a for p in t.postings for a in p.amounts if a.cost_total)
        rate = amount.cost_total / abs(amount.qty) if amount.commodity == "AED" else abs(amount.qty) / amount.cost_total
        assert 20 < rate < 25  # rupees per dirham, fees included


def test_importing_twice_changes_nothing(imported):
    acc, span = simulate(3, END)
    before = {p.name: p.read_text() for p in imported.home.glob("*.journal")}
    commits = len(gitops.last_commits(imported.home, 500))
    write_statements(imported.home, acc, span)
    results = Importer(imported).import_inbox()
    assert all(r.ok for r in results)
    assert sum(r.new for r in results) == 0 and sum(r.duplicates for r in results) > 150
    assert before == {p.name: p.read_text() for p in imported.home.glob("*.journal")}
    assert len(gitops.last_commits(imported.home, 500)) == commits
    assert not list(imported.inbox_dir.glob("*"))


def test_row_ids_are_stable_and_tell_identical_rows_apart(fresh):
    [stmt] = parse_file(fresh, fresh.inbox_dir / "enbd-current-2026-09.pdf")
    assert row_ids(stmt) == row_ids(stmt)
    stmt.rows.append(stmt.rows[-1])  # the same coffee twice
    ids = row_ids(stmt)
    assert len(set(ids)) == len(ids)


def test_failed_check_writes_nothing(imported):
    stored = imported.statements_dir / "wio" / "wio-current-2026-q4.csv"
    lines = stored.read_text().splitlines()
    parts = lines[3].split(",")
    parts[3] = "-1.23"  # the running balance no longer adds up
    target = imported.inbox_dir / "wio-current-2026-q4.csv"
    target.write_text("\n".join([lines[0], *lines[1:3], ",".join(parts), *lines[4:]]) + "\n")
    before = {p.name: p.read_text() for p in imported.home.glob("*.journal")}
    [res] = Importer(imported).import_inbox()
    assert not res.ok and "arithmetic check failed" in res.message and "row" in res.message
    assert before == {p.name: p.read_text() for p in imported.home.glob("*.journal")}
    assert target.exists()  # still in the inbox, to be looked at


def test_missing_statement_is_refused_with_the_gap_named(fresh):
    imp = Importer(fresh)
    first = imp.import_paths([fresh.inbox_dir / "enbd-current-2026-09.pdf"])
    assert first[0].ok
    [res] = imp.import_paths([fresh.inbox_dir / "enbd-current-2026-11.pdf"])  # October skipped
    assert not res.ok and "balances do not join up" in res.message and "2026-09-30" in res.message
    assert len(accounts.statements(Journal(fresh))["assets:uae:current:enbd"]) == 1
    [res] = imp.import_paths([fresh.inbox_dir / "enbd-current-2026-10.pdf"])
    assert res.ok
    [res] = imp.import_paths([fresh.inbox_dir / "enbd-current-2026-11.pdf"])
    assert res.ok


def test_backlog_imports_in_one_pass_whatever_the_order(fresh):
    files = sorted(fresh.inbox_dir.glob("enbd-current-*.pdf"), reverse=True)  # newest first on purpose
    results = Importer(fresh).import_paths(files)
    assert [r.ok for r in results] == [True, True, True]
    assert [r.file for r in results] == sorted(f.name for f in files)


def test_first_statement_supplies_the_opening_balance(fresh):
    [res] = Importer(fresh).import_paths([fresh.inbox_dir / "enbd-current-2026-09.pdf"])
    assert res.ok and res.verified
    j = Journal(fresh)
    opening = [t for t in j.txns() if t.tags.get("opening")]
    assert len(opening) == 1 and opening[0].date == date(2026, 9, 1)
    assert opening[0].postings[0].amounts[0].qty == simulate(3, END)[0]["enbd"].balance(date(2026, 8, 31))


def test_statement_without_a_balance_needs_permission(fresh):
    toml = fresh.home / "pfa.toml"
    toml.write_text(toml.read_text().replace("allow_unverified = true", "allow_unverified = false"))
    from pfa import config

    cfg = config.load(fresh.home)
    path = cfg.inbox_dir / "ei-card-3257-2026-09.csv"
    [res] = Importer(cfg).import_paths([path])
    assert not res.ok and "no balance to check against" in res.message
    [res] = Importer(cfg).import_paths([path], unverified=True)
    assert res.ok and not res.verified
    assert [s.verified for s in accounts.statements(Journal(cfg))["liabilities:cc:ei:amazon3257"]] == [False]


def test_closing_balance_given_by_hand_becomes_an_assertion(fresh):
    acc, _ = simulate(3, END)
    path = fresh.inbox_dir / "ei-card-3257-2026-09.csv"
    closing = acc["ei"].balance(date(2026, 9, 30))
    [res] = Importer(fresh).import_paths([path], closing=closing + D("1"))
    assert res.ok  # a first statement has no history to contradict; the opening absorbs it
    [stmt] = accounts.statements(Journal(fresh))["liabilities:cc:ei:amazon3257"]
    assert stmt.verified and stmt.closing == closing + D("1")


def test_dry_run_writes_nothing(fresh):
    before = (fresh.home / "2026.journal").read_text()
    [res] = Importer(fresh).import_paths([fresh.inbox_dir / "enbd-current-2026-09.pdf"], dry_run=True)
    assert res.ok and res.new > 0
    assert (fresh.home / "2026.journal").read_text() == before
    assert (fresh.inbox_dir / "enbd-current-2026-09.pdf").exists()


def test_each_import_is_one_commit(imported):
    subjects = [s for _, _, s in gitops.last_commits(imported.home, 100)]
    assert sum(1 for s in subjects if s.startswith("import: ")) == 22


def test_coverage_and_reconciliation(imported, journal):
    by_account = {s.account: s for s in accounts.statuses(imported, journal)}
    enbd = by_account["assets:uae:current:enbd"]
    assert enbd.source == "enbd-current" and not enbd.gaps and not enbd.unverified
    assert enbd.last_statement.end == END and enbd.last_reconciled == END
    assert by_account["liabilities:cc:ei:amazon3257"].unverified
    assert by_account["assets:uae:cash:self"].source == ""


def test_coverage_gap_is_reported(fresh):
    files = [fresh.inbox_dir / f"enbd-card-4581-2026-{m}.pdf" for m in ("09", "10", "11")]
    assert all(r.ok for r in Importer(fresh).import_paths(files))
    stmts = accounts.statements(Journal(fresh))["liabilities:cc:enbd:platinum4581"]
    assert accounts.coverage_gaps(stmts) == []
    assert accounts.coverage_gaps([stmts[0], stmts[2]]) == [(date(2026, 10, 1), date(2026, 10, 31))]
