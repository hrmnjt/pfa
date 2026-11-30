from datetime import date
from decimal import Decimal as D

import pytest

from pfa import config
from pfa.config import Source
from pfa.parsers import ParseError, check_statement, detect_source, parse_file
from pfa.parsers.csv_parser import parse_csv
from pfa.parsers.pdf_parser import debug_pdf


def inbox(cfg, name):
    return cfg.inbox_dir / name


def test_pdf_current_account(fresh):
    [stmt] = parse_file(fresh, inbox(fresh, "enbd-current-2026-09.pdf"))
    assert stmt.account == "assets:uae:current:enbd" and stmt.currency == "AED"
    assert stmt.period_start == date(2026, 9, 1) and stmt.period_end == date(2026, 9, 30)
    assert stmt.opening is not None and stmt.closing is not None
    assert len(stmt.rows) >= 10
    assert all(r.balance is not None for r in stmt.rows)
    chk = check_statement(stmt)
    assert chk.ok and chk.verified
    salary = next(r for r in stmt.rows if "SALARY" in r.description)
    assert salary.amount == D("28500.00")
    # a description that wraps onto a second line is joined back together
    rent = next(r for r in stmt.rows if "RENT PAYMENT" in r.description)
    assert rent.description == "RENT PAYMENT AL REEF PROPERTIES LLC REF 88213" and rent.amount == D("-7500.00")


def test_pdf_card_statement(fresh):
    [stmt] = parse_file(fresh, inbox(fresh, "enbd-card-2610-2026-10.pdf"))
    assert stmt.account == "liabilities:cc:enbd:share2610"  # chosen by the card number in the file
    chk = check_statement(stmt)
    assert chk.ok and chk.verified
    assert stmt.opening < 0 and stmt.closing < 0  # owed, so negative in the journal
    purchases = [r for r in stmt.rows if r.amount < 0]
    payments = [r for r in stmt.rows if r.amount > 0]
    assert purchases and len(payments) == 1 and "PAYMENT RECEIVED" in payments[0].description
    assert all(r.post_date is not None for r in stmt.rows)
    assert any(r.post_date != r.date for r in stmt.rows)


def test_pdf_second_card_goes_to_its_own_account(fresh):
    [stmt] = parse_file(fresh, inbox(fresh, "enbd-card-4581-2026-09.pdf"))
    assert stmt.account == "liabilities:cc:enbd:platinum4581"


def test_pdf_debug_output_shows_columns(fresh):
    text = debug_pdf(inbox(fresh, "enbd-current-2026-09.pdf"), fresh.source("enbd-current"))
    assert "header columns:" in text and "numeric right edges:" in text and "HEADER" in text


def test_csv_newest_first_is_put_in_order(fresh):
    [stmt] = parse_file(fresh, inbox(fresh, "wio-current-2026-q4.csv"))
    assert stmt.account == "assets:uae:current:wio"
    assert [r.date for r in stmt.rows] == sorted(r.date for r in stmt.rows)
    assert check_statement(stmt).verified


def test_csv_account_from_file_name(fresh):
    [stmt] = parse_file(fresh, inbox(fresh, "wio-car-2026-q4.csv"))
    assert stmt.account == "assets:uae:savingspace:car"


def test_csv_debit_credit_columns_with_padded_headers(fresh):
    [stmt] = parse_file(fresh, inbox(fresh, "hdfc-nro-2026-q4.csv"))
    assert stmt.currency == "INR" and stmt.account == "assets:ind:nro:hdfc"
    assert check_statement(stmt).verified
    assert any(r.amount > 100000 for r in stmt.rows)  # the remittance arriving


def test_csv_card_without_balance_is_unverifiable_not_wrong(fresh):
    [stmt] = parse_file(fresh, inbox(fresh, "ei-card-3257-2026-10.csv"))
    chk = check_statement(stmt)
    assert chk.ok and not chk.verified
    assert any(r.amount < 0 for r in stmt.rows)  # purchases, printed positive, are money out


def test_check_names_the_row_that_does_not_add_up(tmp_path):
    src = Source(name="t", kind="csv", currency="AED", account="assets:x:y",
                 layout={"date": "Date", "description": ["Description"], "amount": "Amount", "balance": "Balance"})  # fmt: skip
    path = tmp_path / "t.csv"
    path.write_text("Date,Description,Amount,Balance\n01/01/2026,A,-10.00,90.00\n02/01/2026,B,-5.00,80.00\n")
    [stmt] = parse_csv(path, src)
    chk = check_statement(stmt)
    assert not chk.ok and "row 2" in chk.problems[0]


def test_check_catches_a_wrong_closing_balance(tmp_path):
    src = Source(name="t", kind="csv", currency="AED", account="assets:x:y",
                 layout={"date": "Date", "description": ["Description"], "amount": "Amount"})  # fmt: skip
    path = tmp_path / "t.csv"
    path.write_text("Date,Description,Amount\n01/01/2026,A,-10.00\n02/01/2026,B,-5.00\n")
    [stmt] = parse_csv(path, src)
    stmt.opening, stmt.closing = D("100"), D("86")
    chk = check_statement(stmt)
    assert not chk.ok and "off by 1" in chk.problems[0]


def test_csv_missing_header_explains_itself(tmp_path):
    src = Source(name="t", kind="csv", currency="AED", account="assets:x:y",
                 layout={"date": "Date", "description": ["Description"], "amount": "Amount"})  # fmt: skip
    path = tmp_path / "t.csv"
    path.write_text("When,What,How much\n01/01/2026,A,-10.00\n")
    with pytest.raises(ParseError, match="no header row"):
        parse_csv(path, src)


def test_csv_unparsable_amount_refuses_the_file(tmp_path):
    src = Source(name="t", kind="csv", currency="AED", account="assets:x:y",
                 layout={"date": "Date", "description": ["Description"], "amount": "Amount"})  # fmt: skip
    path = tmp_path / "t.csv"
    path.write_text("Date,Description,Amount\n01/01/2026,A,ten dirhams\n")
    with pytest.raises(ParseError, match="not an amount"):
        parse_csv(path, src)


def test_detect_source_by_name_folder_and_refusal(fresh, tmp_path):
    assert detect_source(fresh, inbox(fresh, "hdfc-nro-2026-q4.csv")).name == "hdfc-nro"
    assert detect_source(fresh, inbox(fresh, "enbd-card-2610-2026-09.pdf")).name == "enbd-card"
    folder = fresh.inbox_dir / "ei-card"
    folder.mkdir()
    odd = folder / "export.csv"
    odd.write_text("x")
    assert detect_source(fresh, odd).name == "ei-card"
    stray = tmp_path / "mystery.csv"
    stray.write_text("a,b\n1,2\n")
    with pytest.raises(ParseError, match="cannot tell which source"):
        detect_source(fresh, stray)


def test_config_rejects_bad_settings(tmp_path):
    from pfa.scaffold import init_home

    init_home(tmp_path)
    toml = tmp_path / "pfa.toml"
    toml.write_text(toml.read_text().replace('overspending = "reset"', 'overspending = "ignore"'))
    with pytest.raises(config.ConfigError, match="overspending"):
        config.load(tmp_path)
