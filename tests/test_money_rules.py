from decimal import Decimal as D

import pytest

from pfa.journal import clean_description, parse_tags, render_tags, valid_account
from pfa.money import AmountError, fmt_amount, looks_numeric, parse_amount
from pfa.parsers.base import signed
from pfa.rules import Rule, Rules, normalise, payee_key


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1,234.50", "1234.50"),
        ("1,13,500.00", "113500.00"),  # Indian digit grouping
        ("(45.10)", "-45.10"),
        ("-12.00", "-12.00"),
        ("300.00CR", "300.00"),
        ("300.00 DR", "-300.00"),
        ("AED 99.00", "99.00"),
        ("12.00-", "-12.00"),
    ],
)
def test_parse_amount(text, expected):
    assert parse_amount(text) == D(expected)


def test_parse_amount_rejects_garbage():
    for bad in ("", "abc", "12.3.4"):
        with pytest.raises(AmountError):
            parse_amount(bad)


def test_looks_numeric():
    assert looks_numeric("1,234.50") and looks_numeric("300.00CR") and looks_numeric("(5.00)")
    assert not looks_numeric("01/02/2025") and not looks_numeric("CARREFOUR") and not looks_numeric("")


def test_signed_reads_card_statements_from_the_holders_side():
    # A card statement prints what is owed: a purchase is a plain number, a payment carries CR.
    assert signed("245.50", invert=True) == D("-245.50")
    assert signed("1,000.00CR", invert=True) == D("1000.00")
    assert signed("245.50", invert=False) == D("245.50")


def test_fmt_amount():
    assert fmt_amount(D("1234.5"), "AED") == "1,234.50 AED"
    assert fmt_amount(D("-5000"), "INR") == "-5,000.00 INR"
    assert fmt_amount(D("265.957"), "PPFAS 2", places=3) == '265.957 "PPFAS 2"'


def test_clean_description_keeps_hledger_syntax_safe():
    assert clean_description("PAY ; drop table") == "PAY , drop table"
    assert clean_description("A | B") == "A / B"
    assert clean_description("(REF) shop") == "[REF] shop"
    assert clean_description("  many   spaces \n here ") == "many spaces here"
    assert clean_description("") == "UNKNOWN"


def test_tags_round_trip():
    items = [("id", "abc123"), ("src", "enbd/file.pdf#3"), (None, "a note"), ("review", "date-order model")]
    assert parse_tags(render_tags(items)) == items


def test_valid_account():
    assert valid_account("expenses:housing:rent") and valid_account("assets:uae:current:enbd")
    assert not valid_account("Expenses:Rent") and not valid_account("expenses") and not valid_account("expenses: rent")


def test_payee_key_is_a_usable_pattern():
    for text in (
        "CARREFOUR HYPERMARKET YAS MALL ABU DHABI AE",
        "POS PURCHASE 1234 SPINNEYS KHALIFA CITY 998877",
        "UPI-SWIGGY-swiggy@icici-ICIC0000001-123456789012-FOOD",
        "NETFLIX.COM AMSTERDAM NL",
    ):
        key = payee_key(text)
        assert key and key in normalise(text)
        assert Rule(key, "expenses:x").matches(normalise(text))
    assert payee_key("POS PURCHASE 1234 SPINNEYS KHALIFA CITY 998877") == "SPINNEYS KHALIFA CITY"


def test_rules_longest_match_and_own_source_first(tmp_path):
    from pfa import config
    from pfa.scaffold import init_home

    init_home(tmp_path)
    cfg = config.load(tmp_path)
    rules = Rules(cfg)
    assert rules.add("enbd-card", "AMAZON", "expenses:shopping")
    assert rules.add("enbd-card", "AMAZON PRIME", "expenses:subscriptions")
    assert rules.add("wio", "/netflix|spotify/", "expenses:subscriptions")
    assert not rules.add("enbd-card", "amazon", "expenses:shopping")  # already there
    assert rules.match("enbd-card", "amazon prime video 123").account == "expenses:subscriptions"
    assert rules.match("enbd-card", "AMAZON.AE 44").account == "expenses:shopping"
    # another source's rules are a fallback
    assert rules.match("ei-card", "Amazon.ae order").account == "expenses:shopping"
    assert rules.match("enbd-card", "SPOTIFY AB").account == "expenses:subscriptions"
    assert rules.match("enbd-card", "nothing known") is None
    # changing a rule replaces it rather than adding a contradiction
    assert rules.add("enbd-card", "AMAZON", "expenses:misc")
    assert rules.match("enbd-card", "AMAZON.AE 44").account == "expenses:misc"
