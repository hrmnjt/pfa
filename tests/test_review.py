from decimal import Decimal as D

import pytest

from pfa import accounts, gitops, review
from pfa.config import TRANSIT, UNKNOWN_EXPENSE
from pfa.hledger import Journal
from pfa.journal import JournalEditError, edit_txn
from pfa.rules import Rules


def test_queue_is_derived_from_the_journal(imported, journal):
    items = review.queue(imported, journal)
    assert items and all(i.uncategorised or i.flags for i in items)
    assert all(i.pattern for i in items)
    maybe = [i for i in items if i.maybe]
    assert maybe and all("possible-transfer" in i.flags for i in maybe)


def test_approving_once_covers_the_payee_and_future_rows(imported, journal):
    items = review.queue(imported, journal)
    target = next(i for i in items if "ARABICA" in i.txn.description)
    same = [i for i in items if i.pattern == target.pattern]
    assert len(same) > 1
    out = review.Reviewer(imported, journal).approve(target.id, "expenses:dining:coffee", target.pattern)
    assert out == {"rows": len(same), "paired": 0, "rule": True}
    j = Journal(imported)
    for i in same:
        assert j.by_id(i.id).posting_to("expenses:dining:coffee")
    assert not [i for i in review.queue(imported, j) if "ARABICA" in i.txn.description]
    assert Rules(imported).match("enbd-card", "ARABICA COFFEE AL MARYAH AE").account == "expenses:dining:coffee"
    assert "account expenses:dining:coffee" in imported.accounts_journal.read_text()  # new category declared
    assert gitops.last_commits(imported.home, 1)[0][2].startswith("review: ARABICA")
    j.check()


def test_approve_rejects_bad_account_names(imported, journal):
    item = review.queue(imported, journal)[0]
    with pytest.raises(review.ReviewError, match="not an account name"):
        review.Reviewer(imported, journal).approve(item.id, "Groceries!", "")
    with pytest.raises(review.ReviewError, match="own account"):
        review.Reviewer(imported, journal).approve(item.id, item.account, "")


def test_pairing_a_possible_transfer_settles_the_whole_backlog(imported, journal):
    waiting = [i for i in review.queue(imported, journal) if i.maybe]
    assert len(waiting) == 6  # three monthly transfers, two legs each
    out = review.Reviewer(imported, journal).pair(waiting[0].id)
    assert out["paired"] == 3
    j = Journal(imported)
    assert not [i for i in review.queue(imported, j) if i.maybe]
    for i in waiting:
        t = j.by_id(i.id)
        assert t.posting_to(TRANSIT) and t.tags["pair"] and "review" not in t.tags
    assert accounts.transit_balance(j) == {}
    rules = Rules(imported)
    assert rules.match("enbd-current", "TRANSFER TO WIO BANK PJSC AE07").account == "assets:uae:current:wio"
    assert rules.match("wio", "Transfer from EMIRATES NBD BANK PJSC").account == "assets:uae:current:enbd"
    j.check()


def test_approving_a_row_as_a_transfer_pairs_it(imported, journal):
    item = next(i for i in review.queue(imported, journal) if i.maybe and i.amount < 0)
    out = review.Reviewer(imported, journal).approve(item.id, item.maybe_account, item.pattern)
    assert out["paired"] == 3 and out["rows"] == 3
    j = Journal(imported)
    assert accounts.transit_balance(j) == {}
    j.check()


def test_dismiss_clears_flags_on_both_sides(imported, journal):
    item = next(i for i in review.queue(imported, journal) if i.maybe)
    review.Reviewer(imported, journal).dismiss(item.id)
    j = Journal(imported)
    assert j.by_id(item.id).review == [] and "maybe" not in j.by_id(item.id).tags
    assert "possible-transfer" not in j.by_id(item.maybe.id).review


def test_edit_changes_only_what_was_asked(imported, journal):
    t = next(t for t in journal.txns() if t.id and t.posting_to(UNKNOWN_EXPENSE))
    path = edit_txn(imported, t.id, set_tags={"note": "x"}, replace_account=(UNKNOWN_EXPENSE, "expenses:misc"))
    after = Journal(imported).by_id(t.id)
    assert after.tags["note"] == "x" and after.posting_to("expenses:misc")
    assert (after.date, after.description, after.src) == (t.date, t.description, t.src)
    assert [a.qty for p in after.postings for a in p.amounts] == [a.qty for p in t.postings for a in p.amounts]
    assert path.name == f"{t.date.year}.journal"
    with pytest.raises(JournalEditError):
        edit_txn(imported, "deadbeef0000", set_tags={"x": "y"})
    with pytest.raises(JournalEditError):
        edit_txn(imported, "../../etc", set_tags={"x": "y"})


def test_a_change_that_breaks_the_journal_is_undone(imported, journal, monkeypatch):
    from pfa import hledger

    item = next(i for i in review.queue(imported, journal) if i.uncategorised and not i.maybe)
    before = {p.name: p.read_text() for p in imported.home.glob("*.journal")}
    rules_before = {p.name: p.read_text() for p in imported.rules_dir.glob("*.csv")}

    def broken(self):
        raise hledger.HledgerError("assertion failed")

    monkeypatch.setattr(hledger.Journal, "check", broken)
    with pytest.raises(review.ReviewError, match="undone"):
        review.Reviewer(imported, journal).approve(item.id, "expenses:misc", item.pattern)
    assert before == {p.name: p.read_text() for p in imported.home.glob("*.journal")}
    assert rules_before == {p.name: p.read_text() for p in imported.rules_dir.glob("*.csv")}


def test_counted_balance_and_checkpoints(imported, journal):
    from datetime import date

    diff = accounts.set_balance(imported, journal, "assets:uae:cash:self", "AED", D("250"), date(2026, 11, 30))
    j = Journal(imported)
    assert j.balance("assets:uae:cash:self", "AED") == D("250") and diff < 0
    assert any(t.posting_to("expenses:cash") for t in j.txns())  # uncounted cash spending
    accounts.set_balance(imported, j, "assets:ind:savings:centbank", "INR", D("50000"), date(2026, 9, 1))
    assert any(t.description.startswith("opening balance") and t.posting_to("assets:ind:savings:centbank") for t in Journal(imported).txns())

    true = Journal(imported).balance("assets:uae:current:enbd", "AED", as_of=date(2026, 10, 15))
    accounts.add_checkpoint(imported, date(2026, 10, 15), "assets:uae:current:enbd", true, "AED")
    accounts.add_checkpoint(imported, date(2026, 10, 15), "assets:uae:current:wio", D("1.00"), "AED")
    accounts.add_checkpoint(imported, date(2027, 2, 27), "assets:uae:current:enbd", D("5.00"), "AED")
    got = {(c.account.split(":")[-1], c.on.year): c.status for c in accounts.evaluate_checkpoints(imported, Journal(imported))}
    assert got == {("enbd", 2026): "hit", ("wio", 2026): "miss", ("enbd", 2027): "pending"}
    Journal(imported).check()  # checkpoints live outside main.journal and never block it
