# pfa

A local, plain-text envelope budget on top of an [hledger](https://hledger.org) journal.
Transactions come from bank statements, never from manual entry. The weekly job is
approving categories and moving money between envelopes.

Built from *Personal finance app: spec v0.1*, phases 1 to 5.

## Status

Everything below runs and is tested against **synthetic** statements: two simulated
years across all five sources, where the true balances are known and the import has to
reproduce them to the cent.

It has not seen a real statement. The parsers read layouts described in `pfa.toml`, and
the layouts that ship are best guesses. **Before the first real import, calibrate each
source against one real statement** (see [Calibrating a parser](#calibrating-a-parser)).
The arithmetic check is what makes this safe: a statement that is read wrongly does not
add up, and nothing is written.

Tested with hledger 1.30.1. Newer versions rename one JSON field, which the code allows
for, but it has not been run against them.

## Try it

```sh
brew install hledger uv
uv sync --extra demo

uv run pfa demo ~/pfa-demo --import     # two years of made-up statements, imported
uv run pfa --home ~/pfa-demo serve      # http://127.0.0.1:8765
```

## Use it for real

```sh
uv sync
uv run pfa init --home ~/finance        # or: export PFA_HOME=~/finance
uv run pfa doctor                       # hledger, git, the model, FileVault
```

`init` never overwrites a file, so it is safe to point at a directory that already holds
a journal: it adds whatever is missing. It creates:

```
finance/
  main.journal        includes the files below
  accounts.journal    account and commodity declarations
  2024.journal …      one transaction file per year
  prices.journal      AED/INR rates and fund prices
  checkpoints.journal balances you recorded yourself (created on first use)
  budget.csv          month, budget, envelope, amount assigned
  pfa.toml            sources, budget rules, model address
  rules/              payee-to-category rules, one CSV per source
  statements/         original PDFs and CSVs, kept as evidence
  inbox/              drop new statements here
  analytics.duckdb    rebuilt on demand, never edited, not in git
```

The finance directory is its own local git repository. This code repository holds no
financial data and its `.gitignore` refuses journals, statements and databases.

### The weekly flow

1. Drop new statements into `inbox/`.
2. Open **Review**, press *Import*, and clear the queue: `c` to type a category, `Enter`
   to approve, `t` to confirm a transfer, `x` to wave a flag through.
3. Open **Budget**, assign any new money and cover overspent envelopes.

After a gap, drop every missing statement in at once. They import oldest first, and the
budget months catch up from the computed rollover.

### Help, inside the app

Press `?` on any screen to open that screen's help beside it, or open **Guide** for the
whole manual. The guide is served by the app, so it describes the setup you are running:
your sources, your `pfa.toml` values, and every command in the version you have.

### Feedback on the app

When a screen is broken, confusing or missing something, press **Feedback** on that screen
and write it down. You can click the part of the page you mean. A note records the screen
and the element, never the figures on it, and stays in `.pfa/` on your machine. *Copy all
notes* (or `pfa feedback`) gives the lot as Markdown to paste into a Claude Code session
or an issue.

### Running it all the time (macOS)

Rather than starting the app in a terminal each time, let macOS run it: it starts at
login, starts again if it crashes, and is always at `http://127.0.0.1:8765`.

```sh
brew install just
just install        # uv sync, then write and start a launchd user agent
just status         # running? which finance directory? where is the log?
just logs           # what it last printed; `just logs -f` follows
just restart        # after editing pfa.toml
just update         # git pull, uv sync, restart
just stop           # stays stopped across logins until `just start`
just uninstall      # remove it; the finance directory is untouched
```

`just` on its own lists every recipe. Each is a thin wrapper, so `uv run pfa service
install` does the same without it. The service serves `~/finance` unless you say
otherwise (`just home=~/elsewhere install`, or `PFA_HOME`).

It is one file, `~/Library/LaunchAgents/dev.hrmnjt.pfa.plist`: a user agent that runs as
you, only while you are logged in, from the code where it sits. It still listens on
`127.0.0.1` only. Its log is `~/Library/Logs/pfa/pfa.log`. launchd gives a service
almost no `PATH`, so where `hledger` and `git` live is recorded at install time: run
`just install` again after installing or moving either, or moving this directory.
`pfa service install --dry-run` prints the job without changing anything.

### Calibrating a parser

```sh
uv run pfa parse ~/Downloads/statement.pdf --source enbd-current --debug
```

This prints every line of the PDF with the column each word was put in, the rows it
parsed, and whether opening + rows = closing. It writes nothing. Adjust the source's
`[source.layout]` in `pfa.toml` (column header names, date formats, the labels beside the
opening and closing balance) until the check passes, then `pfa import`.

PDFs are read by position: words are grouped into lines, and amounts are assigned to
columns by their right edge, which right-aligned numbers share however the bank aligns
its headers. No model is involved in parsing.

### Bringing in what you already have

- **Checkpoint balances** (the 27 February 2026 balances):
  `pfa assert 2026-02-27 assets:uae:current:enbd 12345.67 AED`. `pfa check` and the
  Accounts screen report each one as hit, missed (with the difference) or pending.
- **Accounts kept by hand** (cash, Central Bank, the closed DBS account):
  `pfa adjust assets:uae:cash:self 350 AED` records a counted balance. The first one for
  an account is its opening balance.
- **Investments**: the bank statement shows the rupees that left. Enter the units from
  the fund statement on the Accounts screen, or `pfa units <id> 265.957 PPFAS`.

## How it works

**The journal is the only durable state.** Imports are written straight to the journal.
A row no rule matches goes to `expenses:unknown`, and the review queue is simply
whatever the journal says still needs a look. There is no staging database to lose or
to disagree with the journal. Delete `analytics.duckdb` and `.pfa/` whenever you like.

**The import pipeline** does what the spec lists, in order:

| Step | What happens |
|---|---|
| Parse | One deterministic reader per source, driven by `pfa.toml`. |
| Check | Opening balance + every row must equal the closing balance, and every printed running balance must follow from the row before. A failure names the row. |
| Deduplicate | Each row gets a stable hash, stored as an `id:` tag. Re-importing is a no-op. |
| Categorise | Rules first (longest pattern wins). The local model then suggests for what is left. |
| Review | Code flags dates out of order, garbled payees and amounts far beyond a payee's history. The model can add flags. |
| Pair transfers | Both legs go through `assets:transit`. Rule-identified transfers pair on their own; an exact-amount match with no rule is offered for one-key confirmation. |
| Write | Entries are appended with a balance assertion at the statement end, `hledger check` runs, and one git commit records it. If the check fails, every file is restored exactly. |

Every imported entry carries `src: <source>/<file>#<row>`, so any number traces back to
a line on a statement.

**The local model never writes to the journal.** Its suggestions and flag reasons live
in `.pfa/suggestions.json`. A suggestion reaches the journal only when you approve it.
The model address must be a loopback address or the app refuses to use it.

**The remittance** is two entries, one per statement. The second leg takes the first
leg's dirhams out of the clearing account priced in rupees, so the pair records the rate
actually received, fees included:

```
2026-09-05 * REMITTANCE TO HDFC BANK INDIA REF 1973060
    ; id: c85d7d0e500a, src: enbd-current/2026-09.pdf#5, xfer: assets:ind:nro:hdfc, pair: be938c83c955
    assets:transit                     5,000.00 AED
    assets:uae:current:enbd           -5,000.00 AED

2026-09-06 * NEFT CR-EBIL0000001-EMIRATES NBD-REMITTANCE-SELF
    ; id: be938c83c955, src: hdfc-nro/2026-q3.csv#2, xfer: assets:uae:current:enbd, pair: c85d7d0e500a
    assets:transit                    -5,000.00 AED @@ 112,577.80 INR
    assets:ind:nro:hdfc              112,577.80 INR
```

**The budget** is computed on every read from `budget.csv` plus the journal:

- One budget per currency. Nothing is ever converted. The remittance leaves the AED
  budget as spending from an envelope and arrives in the INR budget as rupees to assign.
- To-assign = money on hand − everything in envelopes.
- Available = last month's available + assigned − spent.
- Credit cards are on budget, so a purchase counts on its purchase date and paying the
  bill is a transfer. (The card posting carries the bank's posting date, which is what
  the statement balance is checked against.)
- Cash and saving spaces are off budget. An ATM withdrawal or a move into a saving space
  is spending from the envelope named for it. Each saving space shows as a goal backed
  by its account balance.

## Decisions on the spec's open questions

Each is a setting, not a rewrite.

| Question | What the build does | Where to change it |
|---|---|---|
| Overspending | The YNAB rule: an uncovered negative resets to zero next month and comes off to-assign. | `budget.overspending = "carry"` |
| Credit cards | A purchase counts against its envelope on the purchase date. | `budget.on_budget` |
| Statement formats | Unknown. Layouts are configuration; see calibrating above. | `[[source]]` in `pfa.toml` |
| Where the remittance lands | Assumed HDFC NRO. Pairing follows your rules, so another account needs no code change. | rules files |
| Where the investment is held | `assets:ind:invest:<fund>`, in units with a purchase cost. | `accounts.journal` |
| Reporting currency | AED. | `general.reporting_currency` |
| Budget month | Calendar month. | `budget.month_start_day = 25` for salary-to-salary |
| Punchi cash balances | By hand, whenever counted. | `pfa adjust` |
| App stack | Python, FastAPI, server-rendered pages with htmx. | |

One choice the spec did not ask about: Emirates Islamic ships as `allow_unverified = true`,
because a CSV with no balance column has nothing to check against. Such imports are
deduplicated and shown as *unverified* on the Accounts screen. Set it to `false` to be
asked for the closing balance at import instead.

## Privacy

- The app listens on `127.0.0.1` only. That is fixed in code, not a setting. It refuses
  requests addressed to any other host name and refuses writes from other sites.
- No page loads anything from the network. htmx is vendored; charts are drawn on the
  server as SVG.
- The model must be on a loopback address. No cloud model sees statements or the journal.
- The plain-language query box shows the SQL before it runs, and runs it on a read-only
  DuckDB connection with file and network access switched off.
- PDF passwords come from the macOS Keychain (`keychain = "pfa-enbd"` on a source):
  `security add-generic-password -s pfa-enbd -a "$USER" -w`
- The only outbound request the spec allows, fetching rates and fund prices, is **not
  built**. Prices are entered by hand; the AED/INR rate needs no entry because every
  remittance supplies one.

Not handled by the app, so worth doing yourself:

```sh
fdesetup status                                   # FileVault should be On
restic -r /Volumes/Backup/finance init            # encrypted backup to an external disk
restic -r /Volumes/Backup/finance backup ~/finance
restic -r /Volumes/Backup/finance restore latest --target /tmp/restore-test   # test it
```

`pfa doctor` warns if the finance repository has a git remote: any remote copy must be
encrypted first.

## Commands

```
pfa init                        create the finance directory layout
pfa import [FILES]              import statements (default: everything in inbox/)
pfa parse FILE [--debug]        show what a statement parses to; writes nothing
pfa review                      list the review queue
pfa approve ID ACCOUNT          categorise a row and remember the payee
pfa suggest                     ask the local model for categories
pfa budget [--currency --month] show the budget
pfa assign MONTH CUR ENV AMOUNT set an envelope's assignment
pfa move MONTH CUR SRC DST AMT  move money between envelopes
pfa seed                        fill empty envelopes from average spending
pfa accounts                    balances, statement coverage, reconciliation
pfa adjust ACCOUNT BAL CUR      record a counted balance
pfa assert DATE ACCOUNT BAL CUR record a checkpoint
pfa check                       check the journal and every checkpoint
pfa price DATE COMM PRICE QUOTE add a rate or fund price
pfa units ID UNITS COMMODITY    record the units an investment purchase bought
pfa rebuild                     rebuild analytics.duckdb
pfa report NAME                 averages | subscriptions | irregular | remittance | networth
pfa sql QUERY                   read-only SQL against the analytics database
pfa serve [--port]              start the web app on 127.0.0.1
pfa service ACTION              install | uninstall | start | stop | restart | status | logs
pfa feedback [--clear]          print the notes taken with the Feedback button
pfa doctor                      check the setup
pfa demo DIR [--import]         synthetic statements to try the app with
```

## Development

```sh
uv sync
uv run pytest        # needs hledger on PATH
uv run ruff check src tests
```

Or `just check`, which runs both.

The tests generate their own statements (`src/pfa/demo.py`), import them, and compare
the journal with the simulation that produced them.

## Not built

- Fetching exchange rates and fund prices.
- Extending an account's history backwards past its first imported statement
  (the spec's phase 6: history older than two years).
- Phone access over Tailscale (phase 6).
- Split transactions. One statement row becomes one two-posting entry; split by hand in
  the journal if needed.
