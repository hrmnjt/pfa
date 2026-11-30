"""Payee-to-category rules: plain CSV, one file per statement source."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

from .config import Config
from .journal import atomic_write

HEADER = ["pattern", "account", "comment"]

# Words banks put in front of the merchant name; never useful as a payee.
_NOISE = {
    "POS", "PURCHASE", "PUR", "ECOM", "CARD", "NO", "NO.", "VISA", "MASTERCARD", "MC",
    "UPI", "NEFT", "IMPS", "RTGS", "ACH", "REF", "TXN", "TRANSACTION", "DEBIT", "CREDIT",
    "DR", "CR", "TO", "FROM", "BY", "THE", "PAYMENT", "ONLINE", "INTL", "LOCAL",
}  # fmt: skip


def normalise(description: str) -> str:
    return re.sub(r"\s+", " ", description or "").strip().upper()


def payee_key(description: str, words: int = 3) -> str:
    """A short, stable key for the merchant in a bank description.

    Takes the first few consecutive words that look like a name, skipping
    leading bank noise and anything with digits in it. The result is always a
    substring of the normalised description, so it works directly as a rule.
    """
    tokens = normalise(description).split(" ")
    i = 0
    while i < len(tokens) and (
        tokens[i].strip(".,:-/*") in _NOISE or any(c.isdigit() for c in tokens[i]) or len(tokens[i]) < 2
    ):
        i += 1
    picked = []
    for tok in tokens[i:]:
        if any(c.isdigit() for c in tok) or not any(c.isalpha() for c in tok):
            break
        picked.append(tok)
        if len(picked) == words:
            break
    return " ".join(picked) or normalise(description)


@dataclass(frozen=True)
class Rule:
    pattern: str
    account: str
    comment: str = ""
    source: str = ""

    def matches(self, normalised: str) -> bool:
        p = self.pattern.strip()
        if len(p) > 2 and p.startswith("/") and p.endswith("/"):
            try:
                return re.search(p[1:-1], normalised, re.IGNORECASE) is not None
            except re.error:
                return False
        return bool(p) and p.upper() in normalised


class Rules:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.by_source: dict[str, list[Rule]] = {}
        self.reload()

    def reload(self) -> None:
        self.by_source = {}
        if not self.cfg.rules_dir.exists():
            return
        for path in sorted(self.cfg.rules_dir.glob("*.csv")):
            rules = []
            for row in csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))):
                pattern, account = (row.get("pattern") or "").strip(), (row.get("account") or "").strip()
                if pattern and account and not pattern.startswith("#"):
                    rules.append(Rule(pattern, account, (row.get("comment") or "").strip(), path.stem))
            self.by_source[path.stem] = rules

    def match(self, source: str, description: str) -> Rule | None:
        """The source's own rules first, then every other source's. Longest pattern wins."""
        text = normalise(description)
        own = self.by_source.get(source, [])
        others = [r for name, rules in self.by_source.items() if name != source for r in rules]
        for pool in (own, others):
            hits = [r for r in pool if r.matches(text)]
            if hits:
                return max(enumerate(hits), key=lambda ir: (len(ir[1].pattern), ir[0]))[1]
        return None

    def add(self, source: str, pattern: str, account: str, comment: str = "") -> bool:
        """Append a rule to the source's file. Returns False if it already exists."""
        pattern = pattern.strip()
        if not pattern:
            return False
        existing = self.by_source.get(source, [])
        for r in existing:
            if r.pattern.upper() == pattern.upper():
                if r.account == account:
                    return False
                self._rewrite(source, [x for x in existing if x.pattern.upper() != pattern.upper()])
                break
        path = self.cfg.rules_dir / f"{source}.csv"
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if not text.strip():
            writer.writerow(HEADER)
            text = ""
        elif not text.endswith("\n"):
            text += "\n"
        writer.writerow([pattern, account, comment])
        atomic_write(path, text + buf.getvalue())
        self.reload()
        return True

    def _rewrite(self, source: str, rules: list[Rule]) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(HEADER)
        for r in rules:
            writer.writerow([r.pattern, r.account, r.comment])
        atomic_write(self.cfg.rules_dir / f"{source}.csv", buf.getvalue())
        self.reload()

    def count(self) -> int:
        return sum(len(v) for v in self.by_source.values())
