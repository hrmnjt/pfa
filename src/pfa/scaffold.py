"""Phase 1: lay out the finance directory. Never overwrites an existing file."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from . import gitops
from .journal import atomic_write

PFA_TOML = """\
# pfa.toml: how the app reads this directory. Plain text, committed with the journal.

[general]
reporting_currency = "AED"      # net worth is shown in this currency
hledger = "hledger"             # path to the hledger binary

[budget]
currencies = ["AED", "INR"]     # one envelope budget per currency
month_start_day = 1             # 1 = calendar months; 25 = salary-to-salary from the 25th
overspending = "reset"          # "reset": an uncovered negative returns to zero next month
                                #          and comes off to-assign (the YNAB rule)
                                # "carry": the envelope stays negative until fixed
# Money in these accounts is "on hand" and gets assigned to envelopes.
# Credit cards are on budget, so a purchase counts on its purchase date and
# paying the bill is a transfer. Cash and saving spaces are off budget: a
# withdrawal or a move into a space is spending from that envelope.
on_budget = [
    "assets:uae:current",
    "liabilities:cc",
    "assets:ind:nro",
    "assets:transit",
]
# AED envelope charged when money is converted and sent to India, unless the
# transaction carries its own `envelope:` tag.
remittance_envelope = "india:remittance"

# Saving spaces shown on the budget as goals, backed by the account balance.
[goals]
"assets:uae:savingspace:car" = { target = 0 }
"assets:uae:savingspace:emergency" = { target = 0 }
"assets:uae:savingspace:sufi" = { target = 0 }

[model]
enabled = true
url = "http://127.0.0.1:8080"   # local llama server; only loopback addresses are accepted
model = ""                      # optional model name to send
timeout = 60

[transfers]
window_days = 4                 # two legs of a same-currency transfer may be this far apart
fx_window_days = 7              # same, for the AED -> INR remittance
fx_tolerance = 0.12             # implied rate may differ from the reference rate by 12%

# ---------------------------------------------------------------------------
# Statement sources. Each one maps a bank export to journal accounts.
#
# A file in inbox/ is matched to a source by, in order: the sub-folder it is
# in (inbox/<name>/), the `match` file-name patterns, then the `detect`
# phrases, all of which must appear in the file.
#
# The layouts below are best guesses. Calibrate each one against a real
# statement with `pfa parse <file> --debug`, which shows what was extracted
# and writes nothing.
# ---------------------------------------------------------------------------

[[source]]
name = "enbd-current"
kind = "pdf"
currency = "AED"
account = "assets:uae:current:enbd"
match = ["*enbd*current*", "*enbd*account*"]
detect = ["Emirates NBD", "Account Statement"]
keychain = ""                   # macOS Keychain service holding the PDF password, if any
[source.layout]
date_formats = ["%d %b %Y", "%d/%m/%Y", "%d-%b-%Y", "%d%b%y", "%d-%m-%Y"]
opening = ["Opening Balance", "Balance Brought Forward", "Brought Forward"]
closing = ["Closing Balance", "Balance Carried Forward", "Carried Forward"]
period = '(?i)(?:statement period|period)\\s*:?\\s*(\\S+(?: \\w{3} \\d{4})?)\\s*(?:to|-)\\s*(\\S+(?: \\w{3} \\d{4})?)'
[source.layout.columns]
date = ["Date", "Transaction Date"]
description = ["Description", "Details", "Narration", "Particulars"]
debit = ["Debit", "Debits", "Withdrawal", "Withdrawals"]
credit = ["Credit", "Credits", "Deposit", "Deposits"]
balance = ["Balance", "Running Balance"]

[[source]]
name = "enbd-card"
kind = "pdf"
currency = "AED"
invert = true                   # the statement prints what is owed as a positive number
match = ["*enbd*card*", "*enbd*credit*"]
detect = ["Emirates NBD", "Credit Card"]
keychain = ""
[source.accounts]               # the card's last four digits, as found in the file
"2610" = "liabilities:cc:enbd:share2610"
"4581" = "liabilities:cc:enbd:platinum4581"
[source.layout]
date_formats = ["%d %b %Y", "%d/%m/%Y", "%d-%b-%Y", "%d%b%y", "%d-%m-%Y"]
opening = ["Previous Statement Balance", "Previous Balance", "Opening Balance"]
closing = ["New Balance", "Closing Balance", "Statement Balance", "Total Amount Due"]
period = '(?i)(?:statement period|period)\\s*:?\\s*(\\S+(?: \\w{3} \\d{4})?)\\s*(?:to|-)\\s*(\\S+(?: \\w{3} \\d{4})?)'
[source.layout.columns]
date = ["Transaction Date", "Trans Date", "Date"]
post_date = ["Posting Date", "Post Date"]
description = ["Description", "Transaction Details", "Details"]
amount = ["Amount", "Amount (AED)"]

[[source]]
name = "ei-card"
kind = "csv"
currency = "AED"
invert = true
account = "liabilities:cc:ei:amazon3257"
match = ["*emirates*islamic*", "*ei*card*", "*amazon*3257*"]
# A CSV with no balance column cannot be checked by arithmetic. Such imports are
# accepted and shown as unverified until you assert the statement balance.
# Set this to false to require a closing balance at import instead.
allow_unverified = true
[source.layout]
date = "Transaction Date"
post_date = "Posting Date"
date_formats = ["%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%Y-%m-%d"]
description = ["Description"]
amount = "Amount"

[[source]]
name = "wio"
kind = "csv"
currency = "AED"
match = ["*wio*"]
[source.accounts]               # looked for in the file name, then in account_column
"current" = "assets:uae:current:wio"
"car" = "assets:uae:savingspace:car"
"emergency" = "assets:uae:savingspace:emergency"
"sufi" = "assets:uae:savingspace:sufi"
[source.layout]
date = "Date"
date_formats = ["%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y"]
description = ["Description"]
amount = "Amount"
balance = "Balance"
account_column = ""             # set this if one export covers several accounts

[[source]]
name = "hdfc-nro"
kind = "csv"
currency = "INR"
account = "assets:ind:nro:hdfc"
match = ["*hdfc*"]
[source.layout]
date = "Date"
date_formats = ["%d/%m/%y", "%d/%m/%Y"]
description = ["Narration"]
debit = "Debit Amount"
credit = "Credit Amount"
balance = "Closing Balance"
"""

ACCOUNTS_JOURNAL = """\
; accounts.journal: account and commodity declarations.
;
; The account name says where money is; the commodity says what it is.
; assets:ind:cash:punchi holds AED on purpose: it is dirham cash kept in India.

commodity 1,000.00 AED
commodity 1,000.00 INR

; --- UAE ---------------------------------------------------------------------
account assets:uae:current:enbd
account assets:uae:current:wio
account assets:uae:savingspace:car
account assets:uae:savingspace:emergency
account assets:uae:savingspace:sufi
account assets:uae:cash:self
account assets:uae:cash:punchi
account liabilities:cc:enbd:share2610
account liabilities:cc:enbd:platinum4581
account liabilities:cc:ei:amazon3257

; --- India -------------------------------------------------------------------
account assets:ind:nro:hdfc
account assets:ind:savings:centbank
account assets:ind:savings:dbs
account assets:ind:cash:self
account assets:ind:cash:punchi

; --- Plumbing ----------------------------------------------------------------
account assets:transit            ; money between two tracked accounts
account equity:opening
account equity:adjustments

; --- Income ------------------------------------------------------------------
account income:salary
account income:interest
account income:other
account income:unknown            ; imported, waiting for review

; --- Expenses: a starting set. Rename, add and remove freely. -------------------
account expenses:unknown          ; imported, waiting for review
account expenses:housing:rent
account expenses:housing:utilities
account expenses:housing:telecom
account expenses:groceries
account expenses:dining
account expenses:transport
account expenses:transport:fuel
account expenses:health
account expenses:shopping
account expenses:subscriptions
account expenses:travel
account expenses:family
account expenses:gifts
account expenses:fees
account expenses:cash
account expenses:misc
"""

PRICES_JOURNAL = """\
; prices.journal: AED/INR rates and fund prices, one per line.
;
;   P 2026-01-31 AED 22.85 INR
;   P 2026-01-31 "PPFAS" 81.42 INR
;
; Remittance rates do not need entering: they come from the transfers.
"""

BUDGET_CSV = "month,budget,envelope,amount\n"

GITIGNORE = """\
# Rebuilt from the journal on demand.
analytics.duckdb
analytics.duckdb.wal
.pfa/
# Statements waiting to be imported. They move to statements/ once imported.
inbox/
.DS_Store
"""

RULES_README = """\
Payee-to-category rules, one CSV file per statement source.

    pattern,account,comment
    CARREFOUR,expenses:groceries,
    /NETFLIX|SPOTIFY/,expenses:subscriptions,regular expressions go between slashes
    CREDIT CARD PAYMENT 2610,liabilities:cc:enbd:share2610,a transfer to another account

A pattern matches when it appears anywhere in the description, ignoring case.
When several match, the longest pattern wins. A source's own file is tried
first, then the others. Approving a row on the review screen adds a line here.
"""


def _write_if_missing(path: Path, text: str, created: list[str]) -> None:
    if not path.exists():
        atomic_write(path, text)
        created.append(path.name)


def init_home(home: Path, years: list[int] | None = None) -> list[str]:
    """Create the finance directory layout. Returns the names created."""
    home = home.expanduser().resolve()
    created: list[str] = []
    home.mkdir(parents=True, exist_ok=True)
    for sub in ("rules", "statements", "inbox"):
        d = home / sub
        if not d.exists():
            d.mkdir()
            created.append(sub + "/")
    (home / "statements" / ".gitkeep").touch()

    this_year = date.today().year
    years = years or [this_year - 2, this_year - 1, this_year]

    _write_if_missing(home / "pfa.toml", PFA_TOML, created)
    _write_if_missing(home / "accounts.journal", ACCOUNTS_JOURNAL, created)
    _write_if_missing(home / "prices.journal", PRICES_JOURNAL, created)
    for y in years:
        _write_if_missing(home / f"{y}.journal", f"; {y}.journal: transactions dated in {y}.\n", created)
    includes = ["include accounts.journal", "include prices.journal"]
    includes += [f"include {p.name}" for p in sorted(home.glob("[0-9][0-9][0-9][0-9].journal"))]
    _write_if_missing(
        home / "main.journal",
        "; main.journal: the entry point. Everything else is included from here.\n"
        + "\n".join(includes)
        + "\n",
        created,
    )
    _write_if_missing(home / "budget.csv", BUDGET_CSV, created)
    _write_if_missing(home / "rules" / "README.txt", RULES_README, created)
    _write_if_missing(home / ".gitignore", GITIGNORE, created)

    gitops.init(home)
    return created
