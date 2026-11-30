"""The review queue: uncategorised and flagged rows, and what approving does.

The queue is not stored anywhere. It is whatever the journal says still needs
a look: a posting to an ``unknown`` account, or a ``review:`` tag.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from . import gitops
from .config import TRANSIT, UNKNOWN_EXPENSE, UNKNOWN_INCOME, Config, account_type
from .hledger import HledgerError, Journal, Txn
from .importer import (
    UNKNOWN,
    Leg,
    conversion_amount,
    find_match,
    journal_legs,
    pair_existing,
    split_postings,
)
from .journal import JournalEditError, Snapshot, declare_account, edit_txn, valid_account
from .llm import Sidecar, Suggestion
from .prices import load_book
from .rules import Rule, Rules, normalise, payee_key

FLAG_TEXT = {
    "date-order": "date out of sequence",
    "garbled-payee": "payee text looks garbled",
    "unusual-amount": "unusual amount for this payee",
    "possible-transfer": "looks like a transfer between your accounts",
    "model": "flagged by the local model",
}


class ReviewError(Exception):
    pass


@dataclass
class QueueItem:
    txn: Txn
    account: str
    counter: str
    amount: Decimal
    commodity: str
    source: str
    flags: list[str] = field(default_factory=list)
    suggestion: Suggestion | None = None
    pattern: str = ""
    maybe: Txn | None = None
    maybe_account: str = ""

    @property
    def id(self) -> str:
        return self.txn.id

    @property
    def uncategorised(self) -> bool:
        return self.counter in UNKNOWN

    @property
    def flag_text(self) -> list[str]:
        out = []
        for f in self.flags:
            text = FLAG_TEXT.get(f, f)
            if f == "model" and self.suggestion and self.suggestion.flag:
                text = f"model: {self.suggestion.flag}"
            out.append(text)
        return out

    @property
    def proposed(self) -> str:
        """The category offered for one-key approval, if there is one."""
        if self.maybe_account:
            return self.maybe_account
        return self.suggestion.category if self.suggestion and self.suggestion.category else ""


def source_of(txn: Txn) -> str:
    return txn.src.split("/", 1)[0] if "/" in txn.src else ""


def queue(cfg: Config, journal: Journal, sidecar: Sidecar | None = None) -> list[QueueItem]:
    sidecar = sidecar or Sidecar(cfg)
    txns = journal.txns()
    by_id = {t.id: t for t in txns if t.id}
    items = []
    for t in txns:
        if not t.id:
            continue
        parts = split_postings(cfg, t)
        if not parts:
            continue
        own, counter = parts
        if counter.account not in UNKNOWN and not t.review:
            continue
        a = own.amounts[0]
        maybe = by_id.get(t.tags.get("maybe", ""))
        maybe_parts = split_postings(cfg, maybe) if maybe else None
        items.append(
            QueueItem(
                txn=t,
                account=own.account,
                counter=counter.account,
                amount=a.qty,
                commodity=a.commodity,
                source=source_of(t),
                flags=t.review,
                suggestion=sidecar.get(t.id),
                pattern=payee_key(t.description),
                maybe=maybe,
                maybe_account=maybe_parts[0].account if maybe_parts else "",
            )
        )
    items.sort(key=lambda i: (i.txn.date, i.txn.index))
    return items


def category_choices(journal: Journal, cfg: Config) -> list[str]:
    """Accounts offered when categorising: categories first, then own accounts."""
    names = [a for a in journal.accounts() if a not in UNKNOWN and a != TRANSIT]
    order = {"expense": 0, "income": 1, "asset": 2, "liability": 3, "equity": 4}
    return sorted(names, key=lambda a: (order.get(account_type(a), 9), a))


class Reviewer:
    def __init__(self, cfg: Config, journal: Journal):
        self.cfg = cfg
        self.journal = journal
        self.rules = Rules(cfg)
        self.sidecar = Sidecar(cfg)

    def _snapshot(self) -> Snapshot:
        paths = sorted(self.cfg.home.glob("*.journal")) + sorted(self.cfg.rules_dir.glob("*.csv"))
        return Snapshot(paths)

    def _commit(self, snapshot: Snapshot, message: str) -> None:
        self.journal.invalidate()
        try:
            self.journal.check()
        except HledgerError as e:
            snapshot.restore()
            self.journal.invalidate()
            self.rules.reload()
            raise ReviewError(f"that change would break the journal, so it was undone: {e}") from None
        self.sidecar.save()
        gitops.commit(self.cfg, message)

    def _recategorise(self, txn: Txn, account: str, legs: list[Leg], used: set[str], book) -> bool:
        """Point one transaction at ``account``. True if it was paired as a transfer."""
        parts = split_postings(self.cfg, txn)
        if not parts:
            raise ReviewError(f"{txn.id}: not a simple imported transaction; edit it by hand")
        own, counter = parts
        clear = {"review": None, "maybe": None}
        if account in self.cfg.tracked_accounts() and account != own.account:
            a = own.amounts[0]
            match = find_match(
                self.cfg, book, legs, used,
                account=own.account, qty=a.qty, commodity=a.commodity, on=own.date or txn.date, want=account,
            )  # fmt: skip
            tags = {"xfer": account, **clear}
            if match:
                used.add(match.id)
                tags["pair"] = match.id
                edit_txn(self.cfg, match.id, **pair_existing(match, txn.id, own.account))
            edit_txn(self.cfg, txn.id, set_tags=tags, replace_account=(counter.account, TRANSIT))
            if match:
                converted = conversion_amount(match, a.qty, a.commodity)
                if converted:
                    edit_txn(self.cfg, txn.id, set_amount=(TRANSIT, converted))
            return bool(match)
        edit_txn(self.cfg, txn.id, set_tags=clear, replace_account=(counter.account, account))
        return False

    def approve(self, txn_id: str, account: str, pattern: str = "", make_rule: bool = True) -> dict:
        """Categorise a row; with a pattern, also every waiting row it matches."""
        account = account.strip()
        if not valid_account(account):
            raise ReviewError(f"{account!r} is not an account name (use lower case, like expenses:groceries)")
        txn = self.journal.by_id(txn_id)
        if txn is None:
            raise ReviewError(f"no transaction {txn_id}")
        parts = split_postings(self.cfg, txn)
        if parts and parts[0].account == account:
            raise ReviewError("a transaction cannot be a transfer to its own account")
        pattern = pattern.strip()

        targets = [txn]
        if make_rule and pattern:
            rule = Rule(pattern, account)  # matched in memory; the file is written below
            for item in queue(self.cfg, self.journal, self.sidecar):
                if item.id != txn_id and item.uncategorised and rule.matches(normalise(item.txn.description)):
                    targets.append(item.txn)

        snapshot = self._snapshot()
        snapshot.add(self.cfg.accounts_journal)
        txns = self.journal.txns()
        target_ids = {t.id for t in targets}
        legs = [leg for leg in journal_legs(self.cfg, txns) if leg.id not in target_ids]
        book = load_book(self.cfg, txns)
        used: set[str] = set()
        paired = 0
        try:
            for t in targets:
                paired += self._recategorise(t, account, legs, used, book)
                self.sidecar.drop(t.id)
            if account_type(account) in ("expense", "income"):
                declare_account(self.cfg, account)
            if make_rule and pattern:
                source = source_of(txn) or "manual"
                snapshot.add(self.cfg.rules_dir / f"{source}.csv")
                self.rules.add(source, pattern, account)
        except JournalEditError as e:
            snapshot.restore()
            self.journal.invalidate()
            self.rules.reload()
            raise ReviewError(str(e)) from None
        self._commit(snapshot, f"review: {pattern or txn.description[:40]} -> {account} ({len(targets)} row(s))")
        return {"rows": len(targets), "paired": paired, "rule": bool(make_rule and pattern)}

    def dismiss(self, txn_id: str) -> None:
        """The row is fine as it is: clear its flags."""
        txn = self.journal.by_id(txn_id)
        if txn is None:
            raise ReviewError(f"no transaction {txn_id}")
        snapshot = self._snapshot()
        try:
            edit_txn(self.cfg, txn_id, set_tags={"review": None, "maybe": None})
            other = self.journal.by_id(txn.tags.get("maybe", ""))
            if other and other.tags.get("maybe") == txn_id:
                flags = " ".join(f for f in other.review if f != "possible-transfer")
                edit_txn(self.cfg, other.id, set_tags={"maybe": None, "review": flags or None})
        except JournalEditError as e:
            snapshot.restore()
            raise ReviewError(str(e)) from None
        self.sidecar.drop(txn_id)
        self._commit(snapshot, f"review: cleared flags on {txn.description[:40]}")

    def pair(self, txn_id: str) -> dict:
        """Confirm a possible transfer, and remember both sides as rules.

        Every other waiting pair between the same two payees is confirmed with
        it, so a monthly transfer is settled for the whole backlog at once.
        """
        txn = self.journal.by_id(txn_id)
        other = self.journal.by_id(txn.tags.get("maybe", "")) if txn else None
        if txn is None or other is None:
            raise ReviewError("no transfer candidate is recorded for this row")
        if not split_postings(self.cfg, txn) or not split_postings(self.cfg, other):
            raise ReviewError("these rows cannot be paired automatically; edit them by hand")

        keys = {payee_key(txn.description), payee_key(other.description)}
        by_id = {t.id: t for t in self.journal.txns() if t.id}
        pairs, seen = [(txn, other)], {txn.id, other.id}
        for a in by_id.values():
            b = by_id.get(a.tags.get("maybe", ""))
            if not b or a.id in seen or b.id in seen or b.tags.get("maybe") != a.id:
                continue
            if {payee_key(a.description), payee_key(b.description)} == keys:
                pairs.append((a, b))
                seen |= {a.id, b.id}

        snapshot = self._snapshot()
        for t in (txn, other):
            snapshot.add(self.cfg.rules_dir / f"{source_of(t) or 'manual'}.csv")
        try:
            for a, b in pairs:
                mine, theirs = split_postings(self.cfg, a), split_postings(self.cfg, b)
                if not mine or not theirs:
                    continue
                for t, (_, counter), (their_own, _) in ((a, mine, theirs), (b, theirs, mine)):
                    flags = " ".join(f for f in t.review if f != "possible-transfer")
                    edit_txn(
                        self.cfg,
                        t.id,
                        set_tags={"xfer": their_own.account, "pair": (b if t is a else a).id,
                                  "maybe": None, "review": flags or None},
                        replace_account=(counter.account, TRANSIT),
                    )  # fmt: skip
                    self.sidecar.drop(t.id)
            for t, partner in ((txn, other), (other, txn)):
                self.rules.add(source_of(t) or "manual", payee_key(t.description), split_postings(self.cfg, partner)[0].account)
        except JournalEditError as e:
            snapshot.restore()
            self.journal.invalidate()
            self.rules.reload()
            raise ReviewError(str(e)) from None
        accounts = sorted({split_postings(self.cfg, t)[0].account for t in (txn, other)})
        self._commit(snapshot, f"review: paired {len(pairs)} transfer(s) {accounts[0]} <-> {accounts[1]}")
        return {"rows": 2 * len(pairs), "paired": len(pairs), "rule": True}


def unpaired_transfers(cfg: Config, journal: Journal, older_than_days: int = 10, today: date | None = None) -> list[Txn]:
    """Transfer legs still waiting for their other side after a reasonable wait."""
    today = today or date.today()
    out = []
    for t in journal.txns():
        if t.id and not t.tags.get("pair") and t.posting_to(TRANSIT) and (today - t.date).days > older_than_days:
            out.append(t)
    return out


__all__ = [
    "FLAG_TEXT", "QueueItem", "ReviewError", "Reviewer", "UNKNOWN_EXPENSE", "UNKNOWN_INCOME",
    "category_choices", "queue", "source_of", "unpaired_transfers",
]  # fmt: skip


def suggest(cfg: Config, journal: Journal, model) -> int:
    """Ask the local model for a category for each waiting row that has none yet.

    The answers go to the cache file only. Nothing reaches the journal until a
    suggestion is approved on the review screen.
    """
    from .llm import chunks

    sidecar = Sidecar(cfg)
    rules = Rules(cfg)
    waiting = [i for i in queue(cfg, journal, sidecar) if i.uncategorised and not (i.suggestion and i.suggestion.category)]
    categories = [a for a in journal.accounts() if account_type(a) in ("expense", "income") and a not in UNKNOWN]
    examples = [
        (r.pattern, r.account)
        for group in rules.by_source.values()
        for r in group
        if account_type(r.account) in ("expense", "income")
    ]
    stored = 0
    for part in chunks(waiting):
        brief = [
            {"id": i.id, "date": i.txn.date.isoformat(), "description": i.txn.description,
             "amount": str(i.amount), "currency": i.commodity}
            for i in part
        ]  # fmt: skip
        for txn_id, s in model.categorise(brief, categories, examples).items():
            sidecar.put(txn_id, category=s.category, confidence=s.confidence)
            stored += 1
    sidecar.save()
    return stored
