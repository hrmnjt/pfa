"""The local web app: Review, Budget, Accounts and Reports.

Server-rendered pages with htmx for the in-place updates. It listens on
127.0.0.1 only, refuses requests addressed to any other host name, refuses
writes that come from another site, and loads nothing from the network.
"""

from __future__ import annotations

import json
import os
import threading
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import accounts, analytics, budget, feedback, gitops, investments, llm, review, service
from ..cli import command_reference
from ..config import TRANSIT, UNKNOWN_EXPENSE, Config, ConfigError, account_type
from ..hledger import HledgerError, Journal
from ..importer import Importer, split_postings
from ..journal import JournalEditError, atomic_write
from ..money import AmountError, to_decimal
from ..parsers import ParseError
from ..prices import add_price
from . import charts, guide

HERE = Path(__file__).parent
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "testserver"}
QUEUE_PAGE = 150
ERRORS = (
    review.ReviewError, budget.BudgetError, HledgerError, AmountError, ConfigError, ParseError,
    analytics.AnalyticsError, llm.ModelError, JournalEditError, ValueError,
)  # fmt: skip


def money(value, places: int = 2) -> str:
    if value is None:
        return ""
    text = f"{abs(value):,.{places}f}"
    return f"−{text}" if value < 0 else text


def series_slots(cfg: Config, names: list[str], slots: int) -> dict[str, int]:
    """A colour slot per category that stays put from one visit to the next.

    A reader who has learned that groceries is orange should not find it blue
    because another category overtook it. The mapping is remembered in the
    cache directory; a category keeps its slot unless one already on screen
    holds it.
    """
    path = cfg.cache_dir / "chart-colours.json"
    try:
        saved = {k: int(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError):
        saved = {}
    out: dict[str, int] = {}
    for name in names:
        if name in saved and saved[name] < slots and saved[name] not in out.values():
            out[name] = saved[name]
    free = [i for i in range(slots) if i not in out.values()]
    for name in names:
        if name not in out and free:
            out[name] = free.pop(0)
    if any(saved.get(k) != v for k, v in out.items()):
        atomic_write(path, json.dumps({**saved, **out}, indent=1, sort_keys=True))
    return out


class Ctx:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.journal = Journal(cfg)
        self.lock = threading.Lock()
        self._check: tuple[tuple, str] | None = None

    def journal_error(self) -> str:
        """Empty when ``hledger check`` passes; cached until a journal file changes."""
        sig = self.journal._signature()
        if not self._check or self._check[0] != sig:
            try:
                self.journal.check()
                self._check = (sig, "")
            except HledgerError as e:
                self._check = (sig, str(e))
        return self._check[1]

    def today(self) -> date:
        return date.today()

    def this_month(self) -> str:
        return budget.month_label(self.today(), self.cfg.month_start_day)


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="pfa", docs_url=None, redoc_url=None, openapi_url=None)
    ctx = Ctx(cfg)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    env = templates.env
    env.filters["money"] = money
    env.filters["short"] = budget.display_name
    env.globals.update(
        account_type=account_type, TRANSIT=TRANSIT, HELP_SCREENS=guide.SCREENS,
        SERVICE_LABEL=service.LABEL, UNDER_SERVICE=bool(os.environ.get("PFA_SERVICE")),
    )  # fmt: skip
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
        if host not in ALLOWED_HOSTS:
            # A page on another site pointing a DNS name at 127.0.0.1 ends up here.
            return PlainTextResponse("This app only answers on 127.0.0.1.", status_code=400)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            site = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            cross = site not in (None, "same-origin", "none")
            if origin and (urlparse(origin).netloc or "").lower() != (request.headers.get("host") or "").lower():
                cross = True
            if cross:
                return PlainTextResponse("Cross-site requests are refused.", status_code=403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def page(request: Request, name: str, **data) -> HTMLResponse:
        base = {
            "cfg": cfg,
            "journal_error": ctx.journal_error(),
            "queue_count": data.pop("queue_count", None),
            "today": ctx.today(),
            "feedback_count": len(feedback.read(cfg)),
        }
        if base["queue_count"] is None:
            base["queue_count"] = len(review.queue(cfg, ctx.journal))
        return templates.TemplateResponse(request, name, {**base, **data})

    def run(action) -> dict:
        """Run a write under the lock and turn its outcome into a flash message."""
        with ctx.lock:
            try:
                text = action()
                return {"kind": "ok", "text": text or "Done."}
            except ERRORS as e:
                ctx.journal.invalidate()
                return {"kind": "error", "text": str(e)}

    # ---- review --------------------------------------------------------------
    def review_data(sort: str, flash=None, results=None) -> dict:
        items = review.queue(cfg, ctx.journal)
        sizes = Counter(i.pattern for i in items if i.uncategorised)
        if sort == "date":
            items.sort(key=lambda i: (i.txn.date, i.txn.index))
        else:
            # Biggest payee first: one approval then clears the most rows.
            items.sort(key=lambda i: (-sizes.get(i.pattern, 0) if i.uncategorised else 1, i.pattern, i.txn.date))
        seen: set[str] = set()
        rows = []
        for i in items:
            lead = i.uncategorised and i.pattern not in seen
            if sort != "date" and i.uncategorised and not lead and not i.flags:
                continue  # folded into its payee's first row: one approval covers them all
            if i.uncategorised:
                seen.add(i.pattern)
            rows.append({"item": i, "group": sizes.get(i.pattern, 0) if lead else 0})
        hidden = len(rows) > QUEUE_PAGE
        rows = rows[:QUEUE_PAGE]
        return {
            "rows": rows,
            "hidden": hidden,
            "total": len(items),
            "queue_count": len(items),
            "sort": sort,
            "choices": review.category_choices(ctx.journal, cfg),
            "inbox": Importer(cfg, ctx.journal).inbox_files(),
            "flash": flash,
            "results": results,
            "unpaired": review.unpaired_transfers(cfg, ctx.journal, today=ctx.today()),
            "model_enabled": cfg.model_enabled,
        }

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/review", status_code=303)

    @app.get("/review", response_class=HTMLResponse)
    def review_page(request: Request, sort: str = "payee"):
        return page(request, "review.html", **review_data(sort))

    def review_partial(request: Request, sort: str, flash=None, results=None):
        return page(request, "_review_body.html", **review_data(sort, flash, results))

    @app.post("/import", response_class=HTMLResponse)
    def do_import(request: Request, sort: str = Form("payee")):
        results: list = []

        def action():
            model = llm.connect(cfg)
            results.extend(Importer(cfg, ctx.journal, model).import_inbox())
            ok = [r for r in results if r.ok]
            failed = len(results) - len(ok)
            return f"{sum(r.new for r in ok)} new rows from {len(ok)} statement(s)" + (f"; {failed} failed" if failed else "")

        flash = run(action)
        if any(not r.ok for r in results):
            flash["kind"] = "error"
        return review_partial(request, sort, flash, results)

    @app.post("/review/approve", response_class=HTMLResponse)
    def approve(request: Request, id: str = Form(...), account: str = Form(""), pattern: str = Form(""),
                rule: str = Form(""), sort: str = Form("payee")):  # fmt: skip
        def action():
            if not account.strip():
                raise review.ReviewError("choose a category first")
            out = review.Reviewer(cfg, ctx.journal).approve(id, account, pattern, make_rule=bool(rule))
            text = f"{out['rows']} row(s) set to {account.strip()}"
            if out["rule"]:
                text += f"; future rows matching “{pattern.strip()}” will follow"
            if out["paired"]:
                text += f"; {out['paired']} transfer(s) paired"
            return text

        return review_partial(request, sort, run(action))

    @app.post("/review/dismiss", response_class=HTMLResponse)
    def dismiss(request: Request, id: str = Form(...), sort: str = Form("payee")):
        return review_partial(request, sort, run(lambda: review.Reviewer(cfg, ctx.journal).dismiss(id) or "Flags cleared."))

    @app.post("/review/pair", response_class=HTMLResponse)
    def pair(request: Request, id: str = Form(...), sort: str = Form("payee")):
        def action():
            out = review.Reviewer(cfg, ctx.journal).pair(id)
            n = out["paired"]
            return (f"Paired {n} transfer{'' if n == 1 else 's'}. Both descriptions are now rules, "
                    "so future ones pair on import.")  # fmt: skip

        return review_partial(request, sort, run(action))

    @app.post("/review/suggest", response_class=HTMLResponse)
    def suggest(request: Request, sort: str = Form("payee")):
        def action():
            model = llm.connect(cfg)
            if model is None:
                raise llm.ModelError(f"the local model at {cfg.model_url} is not answering")
            return f"{review.suggest(cfg, ctx.journal, model)} suggestion(s) from the local model"

        return review_partial(request, sort, run(action))

    # ---- budget --------------------------------------------------------------
    def budget_data(c: str, m: str, flash=None) -> dict:
        c = c if c in cfg.budget_currencies else cfg.budget_currencies[0]
        m = m if budget.valid_month(m) else ctx.this_month()
        txns = ctx.journal.txns()
        data = budget.read_assignments(cfg)
        view = budget.compute(cfg, txns, data, c, m)
        avg = budget.averages(cfg, txns, data, c, m)
        names = {e.name for e in view.envelopes}
        known = {a for a in ctx.journal.accounts() if account_type(a) == "expense" and a != UNKNOWN_EXPENSE}
        extra = sorted((known | set(cfg.goals) | {cfg.remittance_envelope}) - names)
        return {
            "view": view,
            "c": c,
            "m": m,
            "prev": budget.shift_month(m, -1),
            "next": budget.shift_month(m, 1),
            "this_month": ctx.this_month(),
            "spending": [e for e in view.envelopes if e.name.startswith("expenses:")],
            "leaving": [e for e in view.envelopes if not e.name.startswith("expenses:")],
            "avg": avg,
            "can_seed": bool(avg) and not any(e.assigned for e in view.envelopes),
            "extra": extra,
            "flash": flash,
            "month_name": date(int(m[:4]), int(m[5:]), 1).strftime("%B %Y"),
        }

    @app.get("/budget", response_class=HTMLResponse)
    def budget_page(request: Request, c: str = "", m: str = ""):
        return page(request, "budget.html", **budget_data(c, m))

    def budget_partial(request: Request, c: str, m: str, flash=None):
        return page(request, "_budget_body.html", **budget_data(c, m, flash))

    @app.post("/budget/assign", response_class=HTMLResponse)
    def assign(request: Request, c: str = Form(...), m: str = Form(...), envelope: str = Form(...), amount: str = Form("0")):
        def action():
            name = envelope.strip()
            budget.assign(cfg, m, c, name, to_decimal(amount or "0"))
            return f"{budget.display_name(name)}: {money(to_decimal(amount or '0'))} {c} assigned"

        return budget_partial(request, c, m, run(action))

    @app.post("/budget/move", response_class=HTMLResponse)
    def move(request: Request, c: str = Form(...), m: str = Form(...), src: str = Form(...), dst: str = Form(...), amount: str = Form(...)):
        def action():
            budget.move(cfg, m, c, src, dst, to_decimal(amount))
            return f"Moved {money(to_decimal(amount))} {c} from {budget.display_name(src)} to {budget.display_name(dst)}"

        return budget_partial(request, c, m, run(action))

    @app.post("/budget/seed", response_class=HTMLResponse)
    def seed(request: Request, c: str = Form(...), m: str = Form(...)):
        def action():
            n = budget.seed(cfg, ctx.journal.txns(), c, m)
            return f"{n} envelope(s) filled from your average monthly spending. Adjust any of them."

        return budget_partial(request, c, m, run(action))

    @app.get("/budget/envelope", response_class=HTMLResponse)
    def envelope_page(request: Request, c: str, m: str, e: str, msg: str = "", err: str = ""):
        txns = ctx.journal.txns()
        flows = budget.envelope_flows(cfg, txns, budget.read_assignments(cfg), c, m, e)
        rows = []
        for f in sorted(flows, key=lambda f: (f.txn.date, f.txn.index)):
            parts = split_postings(cfg, f.txn)
            editable = bool(f.txn.id and parts and account_type(parts[1].account) in ("expense", "income"))
            rows.append({"flow": f, "account": parts[0].account if parts else "", "editable": editable})
        flash = {"kind": "error", "text": err} if err else ({"kind": "ok", "text": msg} if msg else None)
        return page(
            request, "envelope.html", rows=rows, c=c, m=m, e=e, flash=flash,
            total=sum((f.amount for f in flows), Decimal(0)),
            choices=review.category_choices(ctx.journal, cfg),
        )  # fmt: skip

    @app.post("/txn/category")
    def recategorise(id: str = Form(...), account: str = Form(...), c: str = Form(...), m: str = Form(...), e: str = Form(...)):
        flash = run(lambda: review.Reviewer(cfg, ctx.journal).approve(id, account, "", make_rule=False) and f"Moved to {account}")
        key = "err" if flash["kind"] == "error" else "msg"
        return RedirectResponse("/budget/envelope?" + urlencode({"c": c, "m": m, "e": e, key: flash["text"]}), status_code=303)

    # ---- accounts ------------------------------------------------------------
    def accounts_data(flash=None) -> dict:
        today = ctx.today()
        statuses = accounts.statuses(cfg, ctx.journal)
        rows = []
        for s in statuses:
            last = s.last_statement
            due = bool(s.source and last and (today - last.end).days > 40)
            rows.append({"s": s, "last": last, "due": (today - last.end).days if due else 0})
        return {
            "rows": rows,
            "checkpoints": accounts.evaluate_checkpoints(cfg, ctx.journal),
            "transit": accounts.transit_balance(ctx.journal),
            "unpaired": review.unpaired_transfers(cfg, ctx.journal, today=today),
            "holdings": [h for h in investments.holdings(cfg, ctx.journal) if h["units"] is None][-12:],
            "commits": gitops.last_commits(cfg.home, 12),
            "is_repo": gitops.is_repo(cfg.home),
            "remotes": gitops.remotes(cfg.home),
            "flash": flash,
            "by_hand": [s.account for s in statuses if not s.source],
            "currencies": sorted({cfg.reporting_currency, *cfg.budget_currencies}),
        }

    @app.get("/accounts", response_class=HTMLResponse)
    def accounts_page(request: Request):
        return page(request, "accounts.html", **accounts_data())

    @app.post("/accounts/adjust", response_class=HTMLResponse)
    def adjust(request: Request, account: str = Form(...), balance: str = Form(...), currency: str = Form(...), on: str = Form("")):
        def action():
            when = date.fromisoformat(on) if on else ctx.today()
            diff = accounts.set_balance(cfg, ctx.journal, account, currency, to_decimal(balance), when)
            return f"{account} set to {money(to_decimal(balance))} {currency} on {when} (a change of {money(diff)})"

        return page(request, "_accounts_body.html", **accounts_data(run(action)))

    @app.post("/accounts/checkpoint", response_class=HTMLResponse)
    def checkpoint(request: Request, account: str = Form(...), balance: str = Form(...), currency: str = Form(...), on: str = Form(...)):
        def action():
            accounts.add_checkpoint(cfg, date.fromisoformat(on), account, to_decimal(balance), currency)
            return f"Checkpoint recorded for {account} on {on}"

        return page(request, "_accounts_body.html", **accounts_data(run(action)))

    @app.post("/accounts/units", response_class=HTMLResponse)
    def units(request: Request, id: str = Form(...), units: str = Form(...), commodity: str = Form(...)):
        def action():
            investments.record_units(cfg, ctx.journal, id, to_decimal(units), commodity.strip())
            return f"Recorded {units} {commodity.strip()}"

        return page(request, "_accounts_body.html", **accounts_data(run(action)))

    # ---- reports -------------------------------------------------------------
    def fresh_analytics() -> None:
        """Rebuild the database if the journal, prices or budget changed since."""
        with ctx.lock:
            if analytics.stale(cfg):
                analytics.rebuild(cfg, ctx.journal, ctx.today())

    def reports_data(c: str, flash=None, ask=None) -> dict:
        c = c if c in cfg.budget_currencies else cfg.budget_currencies[0]
        fresh_analytics()
        con = analytics.connect(cfg)
        try:
            before = budget.month_label(ctx.today())
            labels, series = analytics.monthly_by_category(con, c)
            names = sorted(n for n in series if n != "other")
            slot = series_slots(cfg, names, len(charts.SERIES_VARS))
            names.sort(key=lambda n: slot[n])
            colored = [(budget.display_name(n), series[n], charts.SERIES_VARS[slot[n]]) for n in names]
            if "other" in series:
                colored.append(("other", series["other"], charts.OTHER_VAR))
            stats = [r for r in analytics.category_stats(con, before) if r["currency"] == c]
            monthly = analytics.rows(con, "SELECT month, category, total FROM monthly_spend WHERE currency = ? ORDER BY month", [c])
            months = sorted({r["month"] for r in monthly})[-12:]
            for r in stats:
                by_month = {x["month"]: float(x["total"]) for x in monthly if x["category"] == r["category"]}
                r["spark"] = charts.sparkline([by_month.get(mm, 0.0) for mm in months])
            net = analytics.networth_series(con)
            remit = analytics.remittance_rows(con)
            rate_series = [("Rate received", [r["rate"] for r in remit], "var(--s1)")]
            if any(r["market_rate"] for r in remit):
                rate_series.append(("Market rate", [r["market_rate"] for r in remit], "var(--s2)"))
            subs = analytics.subscriptions(con)
            return {
                "c": c,
                "labels": labels,
                "series": colored,
                "trend_chart": charts.stacked_columns(labels, colored, c, f"Monthly spending by category, {c}"),
                "stats": stats,
                "subs": [s for s in subs if s["currency"] == c],
                "subs_total": sum((s["per_year"] for s in subs if s["currency"] == c), Decimal(0)),
                "irregular": [r for r in analytics.irregular(con, before) if r["currency"] == c],
                "remit": remit,
                "remit_series": rate_series,
                "remit_chart": charts.line_chart(
                    [str(r["sent_date"]) for r in remit], rate_series,
                    f"{remit[0]['received_currency']} per {remit[0]['sent_currency']}" if remit else "",
                    "Exchange rate received on each remittance",
                    [r["sent_date"].strftime("%b ’%y") for r in remit], decimals=3,
                ) if len(remit) > 1 else "",
                "net": net,
                "net_chart": charts.line_chart(
                    [str(r["month_end"]) for r in net],
                    [("Net worth", [r["net"] for r in net], "var(--s1)")],
                    cfg.reporting_currency, f"Net worth in {cfg.reporting_currency}",
                    [r["month_end"].strftime("%b ’%y") for r in net], decimals=0,
                ) if len(net) > 1 else "",
                "net_latest": analytics.networth_latest(con),
                "built": date.fromtimestamp(cfg.duckdb_path.stat().st_mtime),
                "flash": flash,
                "ask": ask,
                "model_enabled": cfg.model_enabled,
            }  # fmt: skip
        finally:
            con.close()

    @app.get("/reports", response_class=HTMLResponse)
    def reports_page(request: Request, c: str = ""):
        return page(request, "reports.html", **reports_data(c))

    @app.post("/reports/rebuild")
    def rebuild(c: str = Form("")):
        with ctx.lock:
            analytics.rebuild(cfg, ctx.journal, ctx.today())
        return RedirectResponse("/reports?" + urlencode({"c": c}), status_code=303)

    @app.post("/reports/price")
    def price(on: str = Form(...), commodity: str = Form(...), price: str = Form(...), quote: str = Form(...), c: str = Form("")):
        def action():
            add_price(cfg, date.fromisoformat(on), commodity.strip(), to_decimal(price), quote.strip())
            gitops.commit(cfg, f"price: {commodity.strip()} = {price} {quote.strip()} on {on}")

        run(action)
        return RedirectResponse("/reports?" + urlencode({"c": c}) + "#networth", status_code=303)

    @app.post("/reports/ask", response_class=HTMLResponse)
    def ask(request: Request, question: str = Form(...)):
        """Turn a question into SQL with the local model. The query is shown, not run."""
        result = {"question": question, "sql": "", "error": "", "columns": None, "rows": None}
        try:
            model = llm.connect(cfg)
            if model is None:
                raise llm.ModelError(f"the local model at {cfg.model_url} is not answering. You can still write SQL below.")
            fresh_analytics()
            con = analytics.connect(cfg)
            try:
                schema = analytics.schema_text(con)
            finally:
                con.close()
            result["sql"] = model.sql(question, schema)
        except ERRORS as e:
            result["error"] = str(e)
        return templates.TemplateResponse(request, "_ask.html", {"ask": result})

    @app.post("/reports/run", response_class=HTMLResponse)
    def run_sql(request: Request, sql: str = Form(...), question: str = Form("")):
        result = {"question": question, "sql": sql, "error": "", "columns": None, "rows": None}
        try:
            fresh_analytics()
            result["columns"], result["rows"] = analytics.run_query(cfg, sql)
        except ERRORS as e:
            result["error"] = str(e)
        return templates.TemplateResponse(request, "_ask.html", {"ask": result})

    # ---- feedback on the app itself ------------------------------------------
    def feedback_data(flash=None) -> dict:
        notes = feedback.read(cfg)
        return {"notes": notes, "kinds": feedback.KINDS, "markdown": feedback.markdown(notes), "flash": flash}

    def feedback_partial(request: Request, flash=None, saved: bool = False):
        data = {"cfg": cfg, "oob": True, "saved": saved, **feedback_data(flash)}
        return templates.TemplateResponse(request, "_feedback_panel.html", data)

    @app.get("/feedback", response_class=HTMLResponse)
    def feedback_page(request: Request):
        return page(request, "feedback.html", **feedback_data())

    @app.get("/feedback/panel", response_class=HTMLResponse)
    def feedback_panel(request: Request):
        return feedback_partial(request)

    @app.get("/feedback.md", response_class=PlainTextResponse)
    def feedback_markdown():
        return feedback.markdown(feedback.read(cfg))

    @app.post("/feedback", response_class=HTMLResponse)
    def feedback_add(request: Request, text: str = Form(""), kind: str = Form("confusing"), where: str = Form("", alias="page"),
                     screen: str = Form(""), section: str = Form(""), target: str = Form(""), label: str = Form(""),
                     viewport: str = Form(""), theme: str = Form("")):  # fmt: skip
        def action():
            note = feedback.add(cfg, text, kind, page=where, screen=screen, section=section, target=target,
                                label=label, viewport=viewport, theme=theme)  # fmt: skip
            return f"Noted: {note.kind_label.lower()}, {note.where}."

        flash = run(action)
        return feedback_partial(request, flash, saved=flash["kind"] == "ok")

    @app.post("/feedback/delete", response_class=HTMLResponse)
    def feedback_delete(request: Request, id: str = Form(...)):
        return feedback_partial(request, run(lambda: feedback.remove(cfg, id) or "Note deleted."))

    @app.post("/feedback/clear", response_class=HTMLResponse)
    def feedback_clear(request: Request):
        def action():
            n = feedback.clear(cfg)
            return f"{n} note{'' if n == 1 else 's'} cleared."

        return feedback_partial(request, run(action))

    # ---- guide ---------------------------------------------------------------
    @app.get("/help", response_class=HTMLResponse)
    def help_page(request: Request):
        return page(request, "help.html", topics=guide.TOPICS, commands=command_reference())

    @app.get("/help/panel/{slug}", response_class=HTMLResponse)
    def help_panel(request: Request, slug: str):
        """One topic on its own, for the panel a screen opens beside itself."""
        topic = guide.BY_SLUG.get(slug)
        if topic is None:
            return PlainTextResponse("There is no help topic by that name.", status_code=404)
        return templates.TemplateResponse(
            request, "_help_panel.html", {"cfg": cfg, "topic": topic, "commands": command_reference()}
        )

    return app


def serve(cfg: Config, port: int = 8765) -> None:
    import uvicorn

    print(f"pfa is running at http://127.0.0.1:{port}  (finance directory: {cfg.home})")
    print("Press Ctrl+C to stop.")
    # The host is fixed on purpose: this app must never listen on a network interface.
    uvicorn.run(create_app(cfg), host="127.0.0.1", port=port, log_level="warning")
