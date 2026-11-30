"""The import pipeline: parse, check, deduplicate, categorise, review, pair, write.

Every step before the last is pure: it reads the statement and the journal and
decides what to write. The write itself is all-or-nothing. Entries are
appended, ``hledger check`` is run over the result, and if any balance
assertion fails every file is put back exactly as it was.
"""

from __future__ import annotations

import hashlib
import shutil
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from . import gitops
from .config import TRANSIT, UNKNOWN_EXPENSE, UNKNOWN_INCOME, Config, Source, account_type
from .hledger import HledgerError, Journal, Posting, Txn
from .journal import (
    Entry,
    JournalEditError,
    PostingLine,
    Snapshot,
    append_entries,
    clean_tag_value,
    edit_txn,
)
from .llm import LocalModel, ModelError, Sidecar, chunks
from .money import ZERO, fmt_amount
from .parsers import (
    ParsedStatement,
    ParseError,
    StatementRow,
    check_statement,
    detect_source,
    parse_file,
)
from .prices import PriceBook, load_book
from .rules import Rules, normalise, payee_key

UNKNOWN = (UNKNOWN_EXPENSE, UNKNOWN_INCOME)


@dataclass
class ImportResult:
    file: str
    source: str = ""
    account: str = ""
    ok: bool = False
    message: str = ""
    rows: int = 0
    new: int = 0
    duplicates: int = 0
    uncategorised: int = 0
    flagged: int = 0
    paired: int = 0
    verified: bool = False
    period: str = ""
    notes: list[str] = field(default_factory=list)


# ---- transfer legs -----------------------------------------------------------


@dataclass
class Leg:
    """One side of a possible transfer, as it sits in the journal."""

    id: str
    account: str
    commodity: str
    qty: Decimal  # change to ``account``
    date: date  # when the bank moved the money
    kind: str  # "transit": waiting for its other side; "unknown": uncategorised
    xfer: str
    counter: str
    review: list[str]


def split_postings(cfg: Config, txn: Txn) -> tuple[Posting, Posting] | None:
    """(statement-account posting, counter posting) of an imported transaction."""
    if len(txn.postings) != 2:
        return None
    tracked = cfg.tracked_accounts()
    own = [p for p in txn.postings if p.account in tracked]
    if len(own) == 2:  # written counter-first; the statement account is second
        own = [txn.postings[1]]
    if len(own) != 1 or len(own[0].amounts) != 1:
        return None
    other = next(p for p in txn.postings if p is not own[0])
    return own[0], other


def journal_legs(cfg: Config, txns: list[Txn]) -> list[Leg]:
    legs = []
    for t in txns:
        if not t.id or t.tags.get("pair"):
            continue
        parts = split_postings(cfg, t)
        if not parts:
            continue
        own, counter = parts
        if counter.account == TRANSIT:
            kind = "transit"
        elif counter.account in UNKNOWN:
            kind = "unknown"
        else:
            continue
        amount = own.amounts[0]
        legs.append(
            Leg(t.id, own.account, amount.commodity, amount.qty, own.date or t.date, kind,
                t.tags.get("xfer", ""), counter.account, t.review)
        )  # fmt: skip
    return legs


def find_match(
    cfg: Config,
    book: PriceBook,
    legs: list[Leg],
    used: set[str],
    *,
    account: str,
    qty: Decimal,
    commodity: str,
    on: date,
    want: str = "",
    kinds: tuple[str, ...] = ("transit", "unknown"),
) -> Leg | None:
    """The journal leg that best mirrors a movement of ``qty`` on ``account``."""
    best: tuple[float, date, Leg] | None = None
    for leg in legs:
        if leg.id in used or leg.account == account or leg.kind not in kinds:
            continue
        if want and leg.account != want:
            continue
        if leg.xfer and leg.xfer != account:
            continue
        if (leg.qty > 0) == (qty > 0) or not leg.qty or not qty:
            continue
        days = abs((leg.date - on).days)
        if leg.commodity == commodity:
            if abs(leg.qty) != abs(qty) or days > cfg.transfer_window_days:
                continue
            score = float(days)
        else:
            # A conversion: amounts differ, so judge by the implied rate.
            if days > cfg.fx_window_days or not (want or leg.xfer):
                continue
            implied = abs(leg.qty) / abs(qty)
            reference = book.rate(commodity, leg.commodity, on)
            if reference:
                drift = abs(float(implied / reference) - 1)
                if drift > cfg.fx_tolerance:
                    continue
                score = days + drift
            else:
                score = float(days)
        if best is None or (score, leg.date) < (best[0], best[1]):
            best = (score, leg.date, leg)
    return best[2] if best else None


def conversion_amount(match: Leg, qty: Decimal, commodity: str) -> str | None:
    """Clearing-account amount for the second leg of a cross-currency transfer.

    The second leg takes the first leg's money back out of the clearing
    account, priced in its own currency. The clearing account nets to zero and
    the pair records the rate actually received, fees included.
    """
    if match.commodity == commodity:
        return None
    return f"{fmt_amount(match.qty, match.commodity)} @@ {fmt_amount(abs(qty), commodity)}"


def pair_existing(match: Leg, other_id: str, other_account: str) -> dict:
    """``edit_txn`` arguments that mark ``match`` as paired with another leg."""
    review = " ".join(f for f in match.review if f != "possible-transfer")
    kwargs: dict = {
        "set_tags": {"xfer": other_account, "pair": other_id, "maybe": None, "review": review or None}
    }
    if match.kind == "unknown":
        kwargs["replace_account"] = (match.counter, TRANSIT)
    return kwargs


# ---- ids and flags -----------------------------------------------------------


def row_ids(stmt: ParsedStatement) -> list[str]:
    """A stable id per row, so importing the same statement twice is harmless.

    Identical rows on one day (two coffees, same price) are told apart by
    their order of appearance, which is the same in any export of that day.
    """
    seen: Counter = Counter()
    out = []
    for r in stmt.rows:
        key = (r.date, r.amount, normalise(r.description))
        n = seen[key]
        seen[key] += 1
        raw = "|".join(
            [stmt.account, r.date.isoformat(), format(r.amount.normalize(), "f"), stmt.currency, key[2], str(n)]
        )
        out.append(hashlib.sha256(raw.encode()).hexdigest()[:12])
    return out


def garbled(description: str) -> bool:
    t = description.strip()
    if len(t) < 3 or "�" in t or "(cid:" in t:
        return True
    letters = sum(c.isalnum() or c.isspace() for c in t)
    return letters / len(t) < 0.6


def payee_history(cfg: Config, txns: list[Txn]) -> dict[tuple[str, str], list[Decimal]]:
    out: dict[tuple[str, str], list[Decimal]] = defaultdict(list)
    for t in txns:
        if not t.src:
            continue
        parts = split_postings(cfg, t)
        if parts:
            a = parts[0].amounts[0]
            out[(payee_key(t.description), a.commodity)].append(abs(a.qty))
    return out


def deterministic_flags(
    stmt: ParsedStatement, ids: list[str], history: dict[tuple[str, str], list[Decimal]]
) -> dict[str, list[str]]:
    flags: dict[str, list[str]] = defaultdict(list)
    latest: date | None = None
    for r, rid in zip(stmt.rows, ids, strict=True):
        if latest and r.date < latest - timedelta(days=5):
            flags[rid].append("date-order")
        elif stmt.period_end and r.date > stmt.period_end:
            flags[rid].append("date-order")
        latest = max(latest, r.date) if latest else r.date
        if garbled(r.description):
            flags[rid].append("garbled-payee")
        past = history.get((payee_key(r.description), stmt.currency), [])
        if len(past) >= 4:
            usual = statistics.median(past)
            size = abs(r.amount)
            # Well beyond both the usual amount and the largest seen so far.
            if size > 3 * usual and size > Decimal("1.5") * max(past) and size - usual > 50:
                flags[rid].append("unusual-amount")
    return flags


# ---- the pipeline ------------------------------------------------------------


class _Abort(Exception):
    pass


@dataclass
class _Planned:
    row: StatementRow
    id: str
    counter: str
    tags: dict[str, str]
    counter_amount: str | None = None
    flags: list[str] = field(default_factory=list)


class Importer:
    def __init__(self, cfg: Config, journal: Journal | None = None, model: LocalModel | None = None):
        self.cfg = cfg
        self.journal = journal or Journal(cfg)
        self.model = model
        self.rules = Rules(cfg)
        self.sidecar = Sidecar(cfg)

    # ---- entry points ------------------------------------------------------
    def inbox_files(self) -> list[Path]:
        if not self.cfg.inbox_dir.exists():
            return []
        return sorted(
            p
            for p in self.cfg.inbox_dir.rglob("*")
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in (".pdf", ".csv", ".txt", ".tsv")
        )

    def import_inbox(self, **kwargs) -> list[ImportResult]:
        return self.import_paths(self.inbox_files(), **kwargs)

    def import_paths(
        self,
        paths: list[Path],
        source: Source | None = None,
        *,
        closing: Decimal | None = None,
        unverified: bool = False,
        dry_run: bool = False,
    ) -> list[ImportResult]:
        """Import files oldest statement first, so a backlog goes in in one pass."""
        parsed: list[tuple[Path, Source, list[ParsedStatement]]] = []
        results: list[ImportResult] = []
        for path in paths:
            try:
                src = source or detect_source(self.cfg, path)
                stmts = parse_file(self.cfg, path, src)
                parsed.append((path, src, stmts))
            except ParseError as e:
                results.append(ImportResult(file=path.name, message=str(e)))
        parsed.sort(key=lambda item: (min((s.start or date.max) for s in item[2]), item[1].name, item[0].name))
        for path, src, stmts in parsed:
            results += self._import_file(path, src, stmts, closing, unverified, dry_run)
        return results

    # ---- one file ------------------------------------------------------------
    def _stored_name(self, src: Source, path: Path) -> str:
        """Where the statement will be kept; chosen first because src tags cite it."""
        safe = clean_tag_value(path.name).replace("#", "-").replace(" ", "_")
        dest_dir = self.cfg.statements_dir / src.name
        stem, suffix = Path(safe).stem, Path(safe).suffix
        candidate, n = safe, 1
        data = path.read_bytes()
        while (dest_dir / candidate).exists() and (dest_dir / candidate).read_bytes() != data:
            n += 1
            candidate = f"{stem}-{n}{suffix}"
        return candidate

    def _import_file(self, path, src, stmts, closing, unverified, dry_run) -> list[ImportResult]:
        stored = self._stored_name(src, path)
        snapshot = Snapshot(sorted(self.cfg.home.glob("*.journal")))
        results: list[ImportResult] = []
        wrote = False
        try:
            for stmt in sorted(stmts, key=lambda s: s.account):
                res = ImportResult(file=path.name, source=src.name, account=stmt.account, rows=len(stmt.rows))
                results.append(res)
                entries, edits = self._plan(stmt, src, stored, res, closing, unverified)
                if dry_run:
                    res.ok, res.message = True, "dry run: nothing written"
                    continue
                if entries or edits:
                    append_entries(self.cfg, entries, snapshot)
                    for txn_id, kwargs in edits:
                        edit_txn(self.cfg, txn_id, **kwargs)
                    wrote = True
                    self.journal.invalidate()
                res.ok = True
            if wrote:
                self.journal.check()
        except (_Abort, HledgerError, JournalEditError) as e:
            snapshot.restore()
            self.journal.invalidate()
            reason = str(e).strip()
            for res in results:
                if res.ok or not res.message:
                    res.message = (
                        reason if isinstance(e, _Abort) else f"journal check failed, nothing written: {reason}"
                    )
                res.ok = False
            return results
        if dry_run:
            return results
        if not wrote:
            # Every row and the statement itself are already in the journal: a
            # second download of the same statement. Keep one copy, not two.
            if self.cfg.inbox_dir.resolve() in path.resolve().parents:
                path.unlink()
            for res in results:
                res.message = "already imported: no new rows"
            return results

        self._store(path, src, stored)
        self.sidecar.save()
        new = sum(r.new for r in results)
        dups = sum(r.duplicates for r in results)
        gitops.commit(self.cfg, f"import: {src.name} {stored} ({new} new, {dups} duplicate)")
        for res in results:
            if not res.message:
                res.message = "imported" if res.new else "already imported: no new rows"
        return results

    def _store(self, path: Path, src: Source, stored: str) -> None:
        dest = self.cfg.statements_dir / src.name / stored
        dest.parent.mkdir(parents=True, exist_ok=True)
        in_inbox = self.cfg.inbox_dir.resolve() in path.resolve().parents
        if dest.exists() and dest.resolve() != path.resolve():
            if in_inbox:
                path.unlink()
        elif in_inbox:
            shutil.move(str(path), str(dest))
        elif dest.resolve() != path.resolve():
            shutil.copy2(path, dest)

    # ---- one statement ---------------------------------------------------------
    def _plan(self, stmt, src, stored, res, closing, unverified) -> tuple[list[Entry], list[tuple[str, dict]]]:
        cfg, journal = self.cfg, self.journal
        res.notes += stmt.notes

        # Check: opening balance plus every row must equal the closing balance.
        if closing is not None:
            stmt.closing = closing
        chk = check_statement(stmt)
        if not chk.ok:
            raise _Abort("arithmetic check failed, nothing written: " + "; ".join(chk.problems))
        total = sum((r.amount for r in stmt.rows), ZERO)
        if stmt.closing is not None and stmt.opening is None:
            stmt.opening = stmt.closing - total
        res.verified = stmt.closing is not None
        if not res.verified and not (unverified or src.allow_unverified):
            raise _Abort(
                "the statement prints no balance to check against. Give its closing balance "
                "(--closing), or set allow_unverified = true for this source."
            )
        if stmt.end is None:
            raise _Abort("the statement has no rows and no period")
        start, end = stmt.start or stmt.end, stmt.end
        res.period = f"{start}..{end}"

        # Deduplicate.
        ids = row_ids(stmt)
        txns = journal.txns()
        existing = {t.id for t in txns if t.id}
        fresh = [(r, rid) for r, rid in zip(stmt.rows, ids, strict=True) if rid not in existing]
        res.new, res.duplicates = len(fresh), len(stmt.rows) - len(fresh)
        new_total = sum((r.amount for r, _ in fresh), ZERO)

        entries: list[Entry] = []
        own_dates = [(p.date or t.date) for t in txns for p in t.postings if p.account == stmt.account]
        if not own_dates:
            # Phase 1: the opening balance comes from the account's first statement.
            if stmt.opening:
                opening = fmt_amount(stmt.opening, stmt.currency)
                entries.append(
                    Entry(
                        start,
                        "opening balance",
                        [PostingLine(stmt.account, f"{opening} = {opening}"), PostingLine("equity:opening")],
                        {"opening": f"{src.name}/{stored}"},
                    )
                )
            elif stmt.opening is None:
                res.notes.append("no opening balance is known for this account; set one with `pfa adjust`")
        else:
            if end < min(own_dates):
                raise _Abort(
                    f"this statement ends {end}, before the account's opening balance on "
                    f"{min(own_dates)}. Extending history backwards is not supported yet."
                )
            if stmt.closing is not None:
                have = journal.balance(stmt.account, stmt.currency, as_of=end)
                if have + new_total != stmt.closing:
                    raise _Abort(
                        f"balances do not join up, nothing written: the journal has {have} {stmt.currency} "
                        f"at {end}, this statement adds {new_total} and closes at {stmt.closing} "
                        f"(off by {stmt.closing - have - new_total}). A statement in between is "
                        f"probably missing; the last one imported for this account ends {self._last_end(stmt.account)}."
                    )

        # Categorise: rules first.
        tracked = cfg.tracked_accounts()
        planned: list[_Planned] = []
        for r, rid in fresh:
            tags = {"id": rid, "src": f"{src.name}/{stored}#{r.row}"}
            rule = self.rules.match(src.name, r.description)
            if rule and rule.account != stmt.account:
                if rule.account in tracked:
                    counter = TRANSIT
                    tags["xfer"] = rule.account
                else:
                    counter = rule.account
            else:
                counter = UNKNOWN_EXPENSE if r.amount < 0 else UNKNOWN_INCOME
            planned.append(_Planned(r, rid, counter, tags))

        # Review: deterministic checks, then the local model if it is running.
        det = deterministic_flags(stmt, ids, payee_history(cfg, txns))
        for p in planned:
            p.flags += det.get(p.id, [])
        self._ask_model(stmt, planned, res)

        # Pair transfers.
        edits = self._pair(stmt, planned, txns, res)

        for p in planned:
            if p.flags:
                p.tags["review"] = " ".join(dict.fromkeys(p.flags))
            comment = f"date: {p.row.post_date.isoformat()}" if p.row.post_date and p.row.post_date != p.row.date else ""
            entries.append(
                Entry(
                    p.row.date,
                    p.row.description,
                    [
                        PostingLine(p.counter, p.counter_amount or fmt_amount(-p.row.amount, stmt.currency)),
                        PostingLine(stmt.account, fmt_amount(p.row.amount, stmt.currency), comment),
                    ],
                    p.tags,
                )
            )
        res.uncategorised = sum(1 for p in planned if p.counter in UNKNOWN)
        res.flagged = sum(1 for p in planned if p.flags)

        # Write: a balance assertion at the statement end.
        period = f"{start}..{end}"
        already = any(
            t.tags.get("period") == period and t.tags.get("statement") and t.posting_to(stmt.account) for t in txns
        )
        if not already:
            zero = fmt_amount(ZERO, stmt.currency)
            tags = {"statement": f"{src.name}/{stored}", "period": period, "rows": str(len(stmt.rows))}
            if stmt.opening is not None:
                tags["start-balance"] = format(stmt.opening, "f")
            tags["verified"] = "yes" if res.verified else "no"
            amount = f"{zero} = {fmt_amount(stmt.closing, stmt.currency)}" if stmt.closing is not None else zero
            entries.append(
                Entry(end, f"statement {src.name} {period}", [PostingLine(stmt.account, amount)], tags)
            )
        return entries, edits

    def _last_end(self, account: str) -> str:
        ends = [
            t.tags["period"].split("..")[-1]
            for t in self.journal.txns()
            if t.tags.get("statement") and t.tags.get("period") and t.posting_to(account)
        ]
        return max(ends) if ends else "never"

    def _ask_model(self, stmt, planned: list[_Planned], res: ImportResult) -> None:
        if not self.model or not planned:
            return
        try:
            categories = [
                a for a in self.journal.accounts()
                if account_type(a) in ("expense", "income") and a not in UNKNOWN
            ]  # fmt: skip
            examples = [
                (r.pattern, r.account)
                for rules in self.rules.by_source.values()
                for r in rules
                if account_type(r.account) in ("expense", "income")
            ]

            def brief(p: _Planned) -> dict:
                return {"id": p.id, "date": p.row.date.isoformat(), "description": p.row.description,
                        "amount": str(p.row.amount), "currency": stmt.currency}  # fmt: skip

            for part in chunks([p for p in planned if p.counter in UNKNOWN]):
                for rid, s in self.model.categorise([brief(p) for p in part], categories, examples).items():
                    self.sidecar.put(rid, category=s.category, confidence=s.confidence)
            by_id = {p.id: p for p in planned}
            for part in chunks(planned):
                for rid, reason in self.model.flag([brief(p) for p in part]).items():
                    self.sidecar.put(rid, flag=reason)
                    by_id[rid].flags.append("model")
        except ModelError as e:
            res.notes.append(f"local model skipped: {e}")

    def _pair(self, stmt, planned: list[_Planned], txns: list[Txn], res: ImportResult) -> list[tuple[str, dict]]:
        cfg = self.cfg
        legs = journal_legs(cfg, txns)
        book = load_book(cfg, txns)
        used: set[str] = set()
        edits: list[tuple[str, dict]] = []
        for p in planned:
            if p.counter != TRANSIT and p.counter not in UNKNOWN:
                continue
            on = p.row.post_date or p.row.date
            common = dict(account=stmt.account, qty=p.row.amount, commodity=stmt.currency, on=on)
            if p.counter == TRANSIT:
                # A rule says this is a transfer; take its mirror in the other account.
                match = find_match(cfg, book, legs, used, want=p.tags["xfer"], **common)
            else:
                # No rule here, but the other side may already name this account.
                match = find_match(cfg, book, legs, used, kinds=("transit",), **common)
                if match and match.xfer != stmt.account:
                    match = None
            if match:
                used.add(match.id)
                p.counter = TRANSIT
                p.counter_amount = conversion_amount(match, p.row.amount, stmt.currency)
                p.tags["xfer"], p.tags["pair"] = match.account, match.id
                edits.append((match.id, pair_existing(match, p.id, stmt.account)))
                res.paired += 1
                continue
            if p.counter in UNKNOWN:
                # Same amount, opposite direction, another of your accounts: likely a
                # transfer, but not certain enough to pair without a look.
                maybe = find_match(cfg, book, legs, used, kinds=("unknown",), **common)
                if maybe and maybe.commodity == stmt.currency:
                    used.add(maybe.id)
                    p.flags.append("possible-transfer")
                    p.tags["maybe"] = maybe.id
                    review = " ".join(dict.fromkeys([*maybe.review, "possible-transfer"]))
                    edits.append((maybe.id, {"set_tags": {"maybe": p.id, "review": review}}))
        return edits
