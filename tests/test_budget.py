"""The envelope engine, on hand-built transactions so every number is checkable."""

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from pfa import budget
from pfa.config import Config
from pfa.hledger import Amount, Posting, Txn

ENBD, CARD, HDFC, TRANSIT = "assets:uae:current:enbd", "liabilities:cc:enbd:share2610", "assets:ind:nro:hdfc", "assets:transit"


def cfg(**over) -> Config:
    base = dict(
        home=Path("/nonexistent"),
        on_budget=["assets:uae:current", "liabilities:cc", "assets:ind:nro", "assets:transit"],
        goals={"assets:uae:savingspace:car": D(0)},
    )
    return Config(**{**base, **over})


def txn(on: str, *postings, **tags) -> Txn:
    out = []
    for account, qty, cur, *cost in postings:
        amount = Amount(cur, D(str(qty)), *(cost or [None, None]))
        out.append(Posting(account, [amount]))
    txn.n = getattr(txn, "n", 0) + 1
    return Txn(txn.n, date.fromisoformat(on), "t", dict(tags), "", out)


def base_history():
    return [
        txn("2026-01-01", (ENBD, 10000, "AED"), ("equity:opening", -10000, "AED")),
        txn("2026-01-25", (ENBD, 5000, "AED"), ("income:salary", -5000, "AED")),
        txn("2026-01-10", ("expenses:groceries", 400, "AED"), (ENBD, -400, "AED")),
        txn("2026-01-12", ("expenses:dining", 150, "AED"), (CARD, -150, "AED")),
    ]


def view(txns, assignments, month, currency="AED", **over):
    return budget.compute(cfg(**over), txns, assignments, currency, month)


def test_to_assign_is_money_on_hand_minus_envelopes():
    a = {("2026-01", "AED", "expenses:groceries"): D(600), ("2026-01", "AED", "expenses:dining"): D(200)}
    v = view(base_history(), a, "2026-01")
    assert v.on_hand == D(14450)  # 15,000 in, 550 out; the card balance counts against cash
    assert v.to_assign == D(14200)
    assert v.to_assign == v.on_hand - v.available
    assert v.envelope("expenses:groceries").available == D(200)
    assert v.envelope("expenses:dining").available == D(50)
    assert v.income == D(15000) and v.spent == D(550)


def test_rollover_is_computed_from_assignments_and_transactions():
    a = {("2026-01", "AED", "expenses:groceries"): D(600), ("2026-02", "AED", "expenses:groceries"): D(500)}
    txns = base_history() + [txn("2026-02-03", ("expenses:groceries", 300, "AED"), (ENBD, -300, "AED"))]
    feb = view(txns, a, "2026-02").envelope("expenses:groceries")
    assert (feb.carry, feb.assigned, feb.spent, feb.available) == (D(200), D(500), D(300), D(400))
    mar = view(txns, a, "2026-03").envelope("expenses:groceries")
    assert (mar.carry, mar.assigned, mar.spent, mar.available) == (D(400), D(0), D(0), D(400))


def test_overspending_resets_next_month_and_comes_off_to_assign():
    a = {("2026-01", "AED", "expenses:groceries"): D(300)}  # 400 spent: 100 over; dining 150 uncovered
    jan = view(base_history(), a, "2026-01")
    assert jan.envelope("expenses:groceries").available == D(-100)
    assert jan.envelope("expenses:dining").available == D(-150)
    assert jan.to_assign == D(14700)
    feb = view(base_history(), a, "2026-02")
    assert feb.envelope("expenses:groceries") is not None and feb.envelope("expenses:groceries").available == D(0)
    assert feb.to_assign == D(14700) - D(250)  # the uncovered 250 is paid for out of to-assign
    assert feb.to_assign == feb.on_hand - feb.available


def test_overspending_can_instead_stay_negative():
    a = {("2026-01", "AED", "expenses:groceries"): D(300)}
    feb = view(base_history(), a, "2026-02", overspending="carry")
    assert feb.envelope("expenses:groceries").available == D(-100)
    assert feb.to_assign == D(14700)
    assert feb.to_assign == feb.on_hand - feb.available


def test_card_purchase_counts_on_purchase_date_and_paying_the_bill_is_not_spending():
    txns = base_history() + [
        txn("2026-02-15", (TRANSIT, 150, "AED"), (ENBD, -150, "AED")),  # bill paid from current...
        txn("2026-02-16", (CARD, 150, "AED"), (TRANSIT, -150, "AED")),  # ...arriving on the card
    ]
    jan = view(txns, {}, "2026-01")
    assert jan.envelope("expenses:dining").spent == D(150)
    feb = view(txns, {}, "2026-02")
    assert feb.spent == 0 and feb.income == 0
    assert feb.on_hand == jan.on_hand


def test_unpaired_transfer_is_neither_spending_nor_income():
    txns = base_history() + [txn("2026-02-15", (TRANSIT, 800, "AED"), (ENBD, -800, "AED"))]
    feb = view(txns, {}, "2026-02")
    assert feb.spent == 0 and feb.income == 0 and feb.on_hand == D(14450)


def test_remittance_leaves_one_budget_and_arrives_in_the_other_unconverted():
    txns = base_history() + [
        txn("2026-02-05", (TRANSIT, 5000, "AED"), (ENBD, -5000, "AED")),
        txn("2026-02-06", (TRANSIT, -5000, "AED", "INR", D("113500")), (HDFC, 113500, "INR")),
    ]
    aed = view(txns, {("2026-02", "AED", "india:remittance"): D(5000)}, "2026-02")
    env = aed.envelope("india:remittance")
    assert (env.assigned, env.spent, env.available) == (D(5000), D(5000), D(0))
    inr = view(txns, {}, "2026-02", currency="INR")
    assert inr.income == D(113500) and inr.to_assign == D(113500) and inr.on_hand == D(113500)
    # the same pair written in the other order gives the same budgets
    reverse = base_history() + [
        txn("2026-02-04", (TRANSIT, -113500, "INR"), (HDFC, 113500, "INR")),
        txn("2026-02-05", (TRANSIT, 113500, "INR", "AED", D("5000")), (ENBD, -5000, "AED")),
    ]
    assert view(reverse, {}, "2026-02").envelope("india:remittance").spent == D(5000)
    assert view(reverse, {}, "2026-02", currency="INR").income == D(113500)


def test_envelope_tag_chooses_the_remittance_envelope():
    txns = base_history() + [
        txn("2026-02-06", (TRANSIT, -5000, "AED", "INR", D("113500")), (HDFC, 113500, "INR"), envelope="india:investing"),
        txn("2026-02-05", (TRANSIT, 5000, "AED"), (ENBD, -5000, "AED")),
    ]
    v = view(txns, {}, "2026-02")
    assert v.envelope("india:investing").spent == D(5000) and v.envelope("india:remittance") is None


def test_saving_space_and_cash_are_spending_from_their_envelope_and_goals_show_balances():
    txns = base_history() + [
        txn("2026-02-02", ("assets:uae:savingspace:car", 1000, "AED"), (ENBD, -1000, "AED")),
        txn("2026-02-03", ("assets:uae:cash:self", 500, "AED"), (ENBD, -500, "AED")),
    ]
    v = view(txns, {}, "2026-02")
    assert v.envelope("assets:uae:savingspace:car").spent == D(1000)
    assert v.envelope("assets:uae:cash:self").spent == D(500)
    assert [(g.account, g.balance) for g in v.goals] == [("assets:uae:savingspace:car", D(1000))]
    assert v.envelope("assets:uae:cash:self").label == "uae:cash:self"


def test_investment_bought_in_units_is_spending_at_cost():
    txns = [
        txn("2026-02-01", (HDFC, 50000, "INR"), ("equity:opening", -50000, "INR")),
        txn("2026-02-10", ("assets:ind:invest:ppfas", D("265.957"), "PPFAS", "INR", D("20000")), (HDFC, -20000, "INR")),
    ]
    v = view(txns, {("2026-02", "INR", "assets:ind:invest"): D(20000)}, "2026-02", currency="INR")
    env = v.envelope("assets:ind:invest")  # the parent envelope gathers each fund
    assert (env.spent, env.available) == (D(20000), D(0))
    assert v.to_assign == D(30000)


def test_parent_envelope_gathers_children_until_they_get_their_own():
    txns = base_history() + [txn("2026-01-20", ("expenses:transport:fuel", 90, "AED"), (ENBD, -90, "AED"))]
    v = view(txns, {("2026-01", "AED", "expenses:transport"): D(200)}, "2026-01")
    assert v.envelope("expenses:transport").spent == D(90) and v.envelope("expenses:transport:fuel") is None
    both = {("2026-01", "AED", "expenses:transport"): D(200), ("2026-01", "AED", "expenses:transport:fuel"): D(100)}
    v = view(txns, both, "2026-01")
    assert v.envelope("expenses:transport").spent == 0 and v.envelope("expenses:transport:fuel").spent == D(90)


def test_refund_puts_money_back_in_the_envelope():
    txns = base_history() + [txn("2026-01-28", ("expenses:groceries", -40, "AED"), (ENBD, 40, "AED"))]
    assert view(txns, {}, "2026-01").envelope("expenses:groceries").spent == D(360)


def test_budget_month_can_follow_salary_day():
    assert budget.month_label(date(2026, 11, 24), 25) == "2026-11"
    assert budget.month_label(date(2026, 11, 25), 25) == "2026-12"
    assert budget.month_label(date(2026, 12, 31), 25) == "2027-01"
    assert budget.month_bounds("2026-12", 25) == (date(2026, 11, 25), date(2026, 12, 24))
    assert budget.month_label(date(2026, 3, 4), 5) == "2026-02"
    assert budget.month_bounds("2026-02", 5) == (date(2026, 2, 5), date(2026, 3, 4))
    assert budget.month_bounds("2028-02", 1) == (date(2028, 2, 1), date(2028, 2, 29))
    for d in (date(2026, 1, 1), date(2026, 6, 24), date(2026, 6, 25), date(2026, 12, 31)):
        for start in (1, 5, 25):
            lo, hi = budget.month_bounds(budget.month_label(d, start), start)
            assert lo <= d <= hi
    v = view(base_history(), {}, "2026-02", month_start_day=25)
    assert v.income == D(5000)  # salary on 25 Jan opens the February budget


def test_shift_and_validate_month():
    assert budget.shift_month("2026-12", 1) == "2027-01" and budget.shift_month("2026-01", -1) == "2025-12"
    assert budget.valid_month("2026-11") and not budget.valid_month("2026-13") and not budget.valid_month("nov")


def test_assignments_are_the_only_thing_stored(imported, journal):
    budget.assign(imported, "2026-11", "AED", "expenses:groceries", D("2500"))
    budget.assign(imported, "2026-11", "AED", "expenses:dining", D("300"))
    budget.move(imported, "2026-11", "AED", "expenses:groceries", "expenses:dining", D("100"))
    text = imported.budget_csv.read_text().splitlines()
    assert text == ["month,budget,envelope,amount", "2026-11,AED,expenses:dining,400.00", "2026-11,AED,expenses:groceries,2400.00"]
    v = budget.compute(imported, journal.txns(), budget.read_assignments(imported), "AED", "2026-11")
    assert v.envelope("expenses:groceries").assigned == D(2400)
    assert v.to_assign == v.on_hand - v.available
    with pytest.raises(budget.BudgetError):
        budget.move(imported, "2026-11", "AED", "expenses:dining", "expenses:dining", D("1"))
    with pytest.raises(budget.BudgetError):
        budget.assign(imported, "2026-11", "USD", "expenses:dining", D("1"))
    with pytest.raises(budget.BudgetError):
        budget.assign(imported, "November", "AED", "expenses:dining", D("1"))


def test_real_data_identity_and_on_hand_match_the_journal(imported, journal):
    for cur in ("AED", "INR"):
        for month in ("2026-09", "2026-10", "2026-11", "2026-12"):
            v = budget.compute(imported, journal.txns(), {}, cur, month)
            assert v.to_assign == v.on_hand - v.available
        on_budget = sum(q for (a, c), q in journal.balances(posting_dates=False).items() if imported.is_on_budget(a) and c == cur)
        assert v.on_hand == on_budget


def test_first_budget_is_seeded_from_real_averages(imported, journal):
    n = budget.seed(imported, journal.txns(), "AED", "2026-12")
    assert n > 5
    data = budget.read_assignments(imported)
    rent = data[("2026-12", "AED", "expenses:housing:rent")]
    assert rent == D(7500)
    assert ("2026-12", "AED", "expenses:unknown") not in data
    assert budget.seed(imported, journal.txns(), "AED", "2026-12") == 0  # never overwrites
