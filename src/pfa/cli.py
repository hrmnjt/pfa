"""Command line. Everything the web app does is also available here."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from . import accounts, analytics, budget, config, feedback, gitops, llm, review, scaffold, service
from .hledger import HledgerError, Journal
from .importer import Importer, ImportResult
from .money import AmountError, to_decimal
from .parsers import ParseError, check_statement, detect_source, parse_file


def _cfg(args) -> config.Config:
    return config.load(Path(args.home) if args.home else None)


def _money(value: Decimal | float | None, places: int = 2) -> str:
    return "" if value is None else f"{value:,.{places}f}"


def _table(headers: list[str], rows: list[list], right: set[int] | None = None) -> None:
    right = right or set()
    cells = [[str(c) for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)]
    def line(row):  # noqa: E306
        return "  ".join(c.rjust(w) if i in right else c.ljust(w) for i, (c, w) in enumerate(zip(row, widths, strict=True))).rstrip()
    print(line(headers))
    print("  ".join("-" * w for w in widths))
    for row in cells:
        print(line(row))


def _print_results(results: list[ImportResult]) -> int:
    failed = 0
    for r in results:
        mark = "ok  " if r.ok else "FAIL"
        where = f" -> {r.account}" if r.account else ""
        print(f"{mark} {r.file}{where}")
        if r.ok:
            detail = f"     {r.new} new, {r.duplicates} duplicate"
            if r.new:
                detail += f", {r.uncategorised} to categorise, {r.flagged} flagged, {r.paired} transfer(s) paired"
            detail += "" if r.verified else "  [unverified: no statement balance]"
            print(detail)
        else:
            failed += 1
            print(f"     {r.message}")
        for note in r.notes:
            print(f"     note: {note}")
    return failed


# ---- commands --------------------------------------------------------------------


def cmd_init(args) -> int:
    home = Path(args.home).expanduser() if args.home else config.default_home()
    created = scaffold.init_home(home)
    print(f"{home}: " + (f"created {', '.join(created)}" if created else "already set up, nothing changed"))
    cfg = config.load(home)
    if gitops.commit(cfg, "init: finance directory"):
        print("committed to the local git repository")
    print("Next: drop statements into inbox/ and run `pfa import`, or `pfa serve`.")
    return 0


def cmd_demo(args) -> int:
    from .demo import build_demo

    home = Path(args.dir).expanduser()
    if (home / "main.journal").exists() and not args.force:
        print(f"{home} already holds a journal; choose an empty directory (or pass --force)", file=sys.stderr)
        return 1
    try:
        import reportlab  # noqa: F401
    except ImportError:
        print("the demo draws its PDF statements with reportlab: run `uv sync --extra demo` first", file=sys.stderr)
        return 1
    info = build_demo(home, months=args.months)
    cfg = config.load(info["home"])
    gitops.commit(cfg, "demo: synthetic finance directory")
    print(f"{info['home']}: {len(info['files'])} synthetic statements waiting in inbox/")
    if args.do_import:
        results = Importer(cfg).import_inbox()
        failed = sum(1 for r in results if not r.ok)
        print(f"imported {sum(r.new for r in results)} rows from {len(results) - failed} statements; {failed} failed")
        for r in results:
            if not r.ok:
                print(f"  FAIL {r.file}: {r.message}")
    print(f"Try: pfa --home {info['home']} serve")
    return 0


def cmd_import(args) -> int:
    cfg = _cfg(args)
    model = None if args.no_model else llm.connect(cfg)
    imp = Importer(cfg, model=model)
    source = cfg.source(args.source) if args.source else None
    closing = to_decimal(args.closing) if args.closing else None
    paths = [Path(p).expanduser() for p in args.files] or imp.inbox_files()
    if not paths:
        print(f"nothing to import: {cfg.inbox_dir} is empty")
        return 0
    results = imp.import_paths(paths, source, closing=closing, unverified=args.unverified, dry_run=args.dry_run)
    failed = _print_results(results)
    ok = [r for r in results if r.ok]
    print(f"\n{sum(r.new for r in ok)} new rows from {len(ok)} statement(s)" + (f"; {failed} failed" if failed else ""))
    for c in accounts.evaluate_checkpoints(cfg, imp.journal):
        if c.status == "miss":
            print(f"checkpoint MISSED: {c.account} on {c.on} should be {_money(c.expected)} {c.commodity}, journal has {_money(c.actual)}")
    return 1 if failed else 0


def cmd_parse(args) -> int:
    cfg = _cfg(args)
    path = Path(args.file).expanduser()
    source = cfg.source(args.source) if args.source else detect_source(cfg, path)
    print(f"source: {source.name} ({source.kind})")
    if args.debug and source.kind == "pdf":
        from .parsers.pdf_parser import debug_pdf

        print(debug_pdf(path, source))
        print()
    for stmt in parse_file(cfg, path, source):
        chk = check_statement(stmt)
        print(f"account: {stmt.account}   currency: {stmt.currency}   period: {stmt.start}..{stmt.end}")
        print(f"opening: {stmt.opening}   closing: {stmt.closing}   rows: {len(stmt.rows)}")
        _table(
            ["#", "date", "posted", "amount", "balance", "description"],
            [[r.row, r.date, r.post_date or "", _money(r.amount), _money(r.balance), r.description[:70]] for r in stmt.rows],
            right={0, 3, 4},
        )
        for note in stmt.notes:
            print(f"note: {note}")
        if chk.ok:
            print("check: " + ("passes, opening + rows = closing" if chk.verified else "no balance printed, nothing to check against"))
        else:
            print("check: FAILS")
            for p in chk.problems:
                print(f"  {p}")
    return 0


def cmd_review(args) -> int:
    cfg = _cfg(args)
    journal = Journal(cfg)
    items = review.queue(cfg, journal)
    if not items:
        print("review queue is empty")
        return 0
    _table(
        ["id", "date", "account", "amount", "", "description", "why"],
        [
            [i.id, i.txn.date, i.account.split(":")[-1], _money(i.amount), i.commodity, i.txn.description[:42],
             ", ".join((["uncategorised"] if i.uncategorised else []) + i.flag_text)]
            for i in items
        ],
        right={3},
    )  # fmt: skip
    print(f"\n{len(items)} row(s). Approve with: pfa approve <id> <account> [--pattern TEXT]")
    return 0


def cmd_approve(args) -> int:
    cfg = _cfg(args)
    journal = Journal(cfg)
    txn = journal.by_id(args.id)
    pattern = args.pattern if args.pattern is not None else (review.payee_key(txn.description) if txn else "")
    out = review.Reviewer(cfg, journal).approve(args.id, args.account, pattern, make_rule=not args.no_rule)
    print(f"{out['rows']} row(s) set to {args.account}" + (f"; rule added for {pattern!r}" if out["rule"] else "")
          + (f"; {out['paired']} transfer(s) paired" if out["paired"] else ""))  # fmt: skip
    return 0


def cmd_suggest(args) -> int:
    cfg = _cfg(args)
    model = llm.connect(cfg)
    if model is None:
        print(f"the local model at {cfg.model_url} is not answering (or model.enabled is false)", file=sys.stderr)
        return 1
    n = review.suggest(cfg, Journal(cfg), model)
    print(f"{n} suggestion(s) stored")
    return 0


def cmd_budget(args) -> int:
    cfg = _cfg(args)
    journal = Journal(cfg)
    month = args.month or budget.month_label(date.today(), cfg.month_start_day)
    data = budget.read_assignments(cfg)
    for cur in [args.currency] if args.currency else cfg.budget_currencies:
        v = budget.compute(cfg, journal.txns(), data, cur, month)
        print(f"\n{cur} budget, {month} ({v.start} to {v.end})")
        print(f"to assign: {_money(v.to_assign)}   money on hand: {_money(v.on_hand)}   in envelopes: {_money(v.available)}")
        _table(
            ["envelope", "assigned", "spent", "available"],
            [[e.label, _money(e.assigned), _money(e.spent), _money(e.available)] for e in v.envelopes],
            right={1, 2, 3},
        )
        for g in v.goals:
            print(f"goal {g.label}: {_money(g.balance)}" + (f" of {_money(g.target)}" if g.target else ""))
    return 0


def cmd_assign(args) -> int:
    cfg = _cfg(args)
    budget.assign(cfg, args.month, args.currency, args.envelope, to_decimal(args.amount))
    print(f"{args.month} {args.currency} {args.envelope} = {args.amount}")
    return 0


def cmd_move(args) -> int:
    cfg = _cfg(args)
    budget.move(cfg, args.month, args.currency, args.src, args.dst, to_decimal(args.amount))
    print(f"moved {args.amount} {args.currency} from {args.src} to {args.dst} in {args.month}")
    return 0


def cmd_seed(args) -> int:
    cfg = _cfg(args)
    month = args.month or budget.month_label(date.today(), cfg.month_start_day)
    for cur in [args.currency] if args.currency else cfg.budget_currencies:
        n = budget.seed(cfg, Journal(cfg).txns(), cur, month)
        print(f"{cur} {month}: {n} envelope(s) seeded from average spending")
    return 0


def cmd_accounts(args) -> int:
    cfg = _cfg(args)
    journal = Journal(cfg)
    today = date.today()
    rows = []
    for s in accounts.statuses(cfg, journal):
        last = s.last_statement
        notes = [f"gap {a}..{b}" for a, b in s.gaps]
        if s.unverified:
            notes.append("unverified")
        if s.source and last and (today - last.end).days > 40:
            notes.append(f"statement due ({(today - last.end).days} days)")
        rows.append([
            s.account,
            ", ".join(f"{_money(q)} {c}" for c, q in sorted(s.balances.items())) or "0.00",
            last.end if last else ("-" if s.source else "by hand"),
            s.last_reconciled or "-",
            "; ".join(notes),
        ])  # fmt: skip
    _table(["account", "balance", "last statement", "reconciled", "notes"], rows, right={1})
    transit = accounts.transit_balance(journal)
    if transit:
        print("\nin transit (transfers waiting for their other side): " + ", ".join(f"{_money(q)} {c}" for c, q in transit.items()))
    return 0


def cmd_adjust(args) -> int:
    cfg = _cfg(args)
    on = date.fromisoformat(args.date) if args.date else date.today()
    diff = accounts.set_balance(cfg, Journal(cfg), args.account, args.currency, to_decimal(args.balance), on, args.counter)
    print(f"{args.account} set to {args.balance} {args.currency} on {on} (change of {_money(diff)})")
    return 0


def cmd_assert(args) -> int:
    cfg = _cfg(args)
    on = date.fromisoformat(args.date)
    accounts.add_checkpoint(cfg, on, args.account, to_decimal(args.balance), args.currency)
    print(f"checkpoint recorded: {args.account} = {args.balance} {args.currency} on {on}")
    return 0


def cmd_check(args) -> int:
    cfg = _cfg(args)
    journal = Journal(cfg)
    bad = 0
    try:
        journal.check()
        print("journal: ok (parses, balances, every assertion holds)")
    except HledgerError as e:
        bad += 1
        print(f"journal: FAILS\n{e}")
    for c in accounts.evaluate_checkpoints(cfg, journal):
        if c.status == "hit":
            print(f"checkpoint {c.on} {c.account}: hit ({_money(c.expected)} {c.commodity})")
        elif c.status == "miss":
            bad += 1
            print(f"checkpoint {c.on} {c.account}: MISSED, expected {_money(c.expected)} {c.commodity}, "
                  f"journal has {_money(c.actual)} (off by {_money(c.difference)})")  # fmt: skip
        else:
            print(f"checkpoint {c.on} {c.account}: pending, statements do not reach that date yet")
    return 1 if bad else 0


def cmd_price(args) -> int:
    from .prices import add_price

    cfg = _cfg(args)
    add_price(cfg, date.fromisoformat(args.date), args.commodity, to_decimal(args.price), args.quote)
    gitops.commit(cfg, f"price: {args.commodity} = {args.price} {args.quote} on {args.date}")
    print(f"P {args.date} {args.commodity} {args.price} {args.quote}")
    return 0


def cmd_units(args) -> int:
    from .investments import record_units

    cfg = _cfg(args)
    record_units(cfg, Journal(cfg), args.id, to_decimal(args.units), args.commodity)
    print(f"{args.id}: recorded as {args.units} {args.commodity}")
    return 0


def cmd_rebuild(args) -> int:
    cfg = _cfg(args)
    counts = analytics.rebuild(cfg, Journal(cfg), date.today())
    print(f"{cfg.duckdb_path.name} rebuilt: " + ", ".join(f"{n} {t}" for t, n in counts.items()))
    return 0


def cmd_report(args) -> int:
    cfg = _cfg(args)
    if analytics.stale(cfg):
        analytics.rebuild(cfg, Journal(cfg), date.today())
    con = analytics.connect(cfg)
    before = budget.month_label(date.today())
    try:
        if args.name == "averages":
            _table(
                ["category", "", "months", "average", "low", "high"],
                [[r["category"], r["currency"], r["months"], _money(r["average"]), _money(r["low"]), _money(r["high"])]
                 for r in analytics.category_stats(con, before)],
                right={2, 3, 4, 5},
            )  # fmt: skip
        elif args.name == "subscriptions":
            _table(
                ["payee", "", "cadence", "typical", "per year", "charges", "last"],
                [[r["payee_key"], r["currency"], r["cadence"], _money(r["typical"]), _money(r["per_year"]), r["charges"], r["last_charge"]]
                 for r in analytics.subscriptions(con)],
                right={3, 4, 5},
            )  # fmt: skip
        elif args.name == "irregular":
            _table(
                ["category", "", "active months", "average", "high", "variation"],
                [[r["category"], r["currency"], f"{r['active']}/{r['months']}", _money(r["average"]), _money(r["high"]), f"{r['variation']:.2f}"]
                 for r in analytics.irregular(con, before)],
                right={2, 3, 4, 5},
            )  # fmt: skip
        elif args.name == "remittance":
            _table(
                ["sent", "amount", "received", "rate", "market", "cost"],
                [[r["sent_date"], f"{_money(r['sent'])} {r['sent_currency']}", f"{_money(r['received'])} {r['received_currency']}",
                  f"{r['rate']:.4f}", f"{r['market_rate']:.4f}" if r["market_rate"] else "-",
                  f"{_money(r['cost'])} ({r['cost_pct']:.2f}%)" if r["cost"] is not None else "-"]
                 for r in analytics.remittance_rows(con)],
                right={1, 2, 3, 4, 5},
            )  # fmt: skip
        elif args.name == "networth":
            _table(
                ["month end", "assets", "liabilities", f"net ({cfg.reporting_currency})", ""],
                [[r["month_end"], _money(r["assets"]), _money(r["liabilities"]), _money(r["net"]),
                  f"{r['unpriced']} holding(s) without a price" if r["unpriced"] else ""]
                 for r in analytics.networth_series(con)],
                right={1, 2, 3},
            )  # fmt: skip
    finally:
        con.close()
    return 0


def cmd_sql(args) -> int:
    cfg = _cfg(args)
    if analytics.stale(cfg):
        analytics.rebuild(cfg, Journal(cfg), date.today())
    cols, data = analytics.run_query(cfg, args.query)
    _table(cols, [list(r) for r in data])
    return 0


def cmd_serve(args) -> int:
    from .web.app import serve

    serve(_cfg(args), args.port)
    return 0


def cmd_service(args) -> int:
    action = args.action
    if action == "install":
        cfg = _cfg(args)
        port = args.port or service.DEFAULT_PORT
        if args.dry_run:
            print(f"# would be written to {service.plist_path()}; nothing was changed")
            print(service.render(cfg, port), end="")
            return 0
        for line in service.install(cfg, port):
            print(line)
        return 0
    if action == "status":
        s = service.status()
        print("\n".join(service.describe(s)))
        return 0 if s.answering else 1
    if action == "logs":
        if args.follow:
            os.execvp("tail", ["tail", "-n", str(args.lines), "-f", str(service.log_path())])
        lines = service.tail(args.lines)
        print("\n".join(lines) if lines else f"nothing in {service.log_path()} yet")
        return 0
    print({"uninstall": service.uninstall, "start": service.start, "stop": service.stop, "restart": service.restart}[action]())
    return 0


def cmd_feedback(args) -> int:
    cfg = _cfg(args)
    if args.clear:
        n = feedback.clear(cfg)
        print(f"{n} feedback note(s) deleted")
        return 0
    notes = feedback.read(cfg)
    if not notes:
        print("no feedback notes. Take one with the Feedback button on any screen of the app.")
        return 0
    print(feedback.markdown(notes), end="")
    return 0


def cmd_doctor(args) -> int:
    from .doctor import run

    return run(_cfg(args))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pfa", description="Local, plain-text envelope budgeting on an hledger journal.")
    p.add_argument("--home", help="finance directory (default: $PFA_HOME or ~/finance)")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, fn, help):
        sp = sub.add_parser(name, help=help)
        sp.set_defaults(fn=fn)
        return sp

    add("init", cmd_init, "create the finance directory layout")
    sp = add("demo", cmd_demo, "create a directory of synthetic statements to try the app with")
    sp.add_argument("dir")
    sp.add_argument("--months", type=int, default=24)
    sp.add_argument("--import", dest="do_import", action="store_true", help="also import the statements")
    sp.add_argument("--force", action="store_true")

    sp = add("import", cmd_import, "import statements (default: everything in inbox/)")
    sp.add_argument("files", nargs="*")
    sp.add_argument("--source", help="source name, if it cannot be detected")
    sp.add_argument("--closing", help="closing balance, for a statement that prints none")
    sp.add_argument("--unverified", action="store_true", help="accept a statement with no balance to check")
    sp.add_argument("--dry-run", action="store_true", help="parse and check, write nothing")
    sp.add_argument("--no-model", action="store_true", help="skip the local model")

    sp = add("parse", cmd_parse, "show what a statement parses to; writes nothing")
    sp.add_argument("file")
    sp.add_argument("--source")
    sp.add_argument("--debug", action="store_true", help="for PDFs: show every line and its columns")

    add("review", cmd_review, "list the review queue")
    sp = add("approve", cmd_approve, "categorise a row and remember the payee")
    sp.add_argument("id")
    sp.add_argument("account")
    sp.add_argument("--pattern", help="rule pattern (default: the payee)")
    sp.add_argument("--no-rule", action="store_true")
    add("suggest", cmd_suggest, "ask the local model for categories for the queue")

    sp = add("budget", cmd_budget, "show the budget")
    sp.add_argument("--currency")
    sp.add_argument("--month")
    sp = add("assign", cmd_assign, "set an envelope's assignment for a month")
    for a in ("month", "currency", "envelope", "amount"):
        sp.add_argument(a)
    sp = add("move", cmd_move, "move money between envelopes")
    for a in ("month", "currency", "src", "dst", "amount"):
        sp.add_argument(a)
    sp = add("seed", cmd_seed, "fill a month's empty envelopes from average spending")
    sp.add_argument("--currency")
    sp.add_argument("--month")

    add("accounts", cmd_accounts, "balances, statement coverage and reconciliation")
    sp = add("adjust", cmd_adjust, "record a counted balance for an account kept by hand")
    sp.add_argument("account")
    sp.add_argument("balance")
    sp.add_argument("currency")
    sp.add_argument("--date")
    sp.add_argument("--counter", help="account that takes the difference")
    sp = add("assert", cmd_assert, "record a checkpoint balance the history must hit")
    sp.add_argument("date")
    sp.add_argument("account")
    sp.add_argument("balance")
    sp.add_argument("currency")
    add("check", cmd_check, "check the journal and every checkpoint")

    sp = add("price", cmd_price, "add an exchange rate or fund price")
    for a in ("date", "commodity", "price", "quote"):
        sp.add_argument(a)
    sp = add("units", cmd_units, "record the units bought by an investment purchase")
    for a in ("id", "units", "commodity"):
        sp.add_argument(a)

    add("rebuild", cmd_rebuild, "rebuild analytics.duckdb from the journal")
    sp = add("report", cmd_report, "print a report")
    sp.add_argument("name", choices=["averages", "subscriptions", "irregular", "remittance", "networth"])
    sp = add("sql", cmd_sql, "run a read-only SQL query against the analytics database")
    sp.add_argument("query")

    sp = add("serve", cmd_serve, "start the web app on 127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)
    sp = add("service", cmd_service, "run the web app as a macOS login service that starts itself")
    sp.add_argument("action", choices=["install", "uninstall", "start", "stop", "restart", "status", "logs"])
    sp.add_argument("--port", type=int, help=f"install: the port to serve on (default {service.DEFAULT_PORT})")
    sp.add_argument("--dry-run", action="store_true", help="install: print the launchd job and change nothing")
    sp.add_argument("-n", "--lines", type=int, default=40, help="logs: how many lines to show (default 40)")
    sp.add_argument("-f", "--follow", action="store_true", help="logs: keep showing new lines")
    sp = add("feedback", cmd_feedback, "print the notes taken with the Feedback button, as Markdown")
    sp.add_argument("--clear", action="store_true", help="delete every note instead, once they are handed over")
    add("doctor", cmd_doctor, "check the setup: hledger, git, the model, privacy")
    return p


def command_reference() -> list[dict]:
    """Every command with its usage line and options, read from the parser.

    The in-app guide prints this, so the list there cannot fall behind the
    commands that exist.
    """
    parser = build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    helps = {a.dest: a.help or "" for a in sub._choices_actions}
    out = []
    for name, sp in sub.choices.items():
        usage = " ".join(sp.format_usage().split(":", 1)[1].split()).replace(" [-h]", "")
        options = [
            (", ".join(a.option_strings), a.help)
            for a in sp._actions
            if a.option_strings and a.help and a.help != argparse.SUPPRESS and "-h" not in a.option_strings
        ]
        out.append({"name": name, "usage": usage, "help": helps.get(name, ""), "options": options})
    return out


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (
        config.ConfigError, HledgerError, ParseError, AmountError, budget.BudgetError,
        review.ReviewError, analytics.AnalyticsError, llm.ModelError, service.ServiceError,
    ) as e:  # fmt: skip
        print(f"pfa: {e}", file=sys.stderr)
        return 1
    except BrokenPipeError:  # output piped into `head` and the like
        sys.stdout = open(os.devnull, "w")  # noqa: SIM115
        return 0


if __name__ == "__main__":
    sys.exit(main())
