"""Configuration: where the finance directory is and how it is laid out.

Everything the app needs to know about the user's setup lives in
``<home>/pfa.toml``. The file is plain text, sits next to the journal, and is
committed to the finance repository along with it.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

UNKNOWN_EXPENSE = "expenses:unknown"
UNKNOWN_INCOME = "income:unknown"
TRANSIT = "assets:transit"
OPENING = "equity:opening"
ADJUSTMENTS = "equity:adjustments"


class ConfigError(Exception):
    pass


def default_home() -> Path:
    env = os.environ.get("PFA_HOME")
    return Path(env).expanduser() if env else Path.home() / "finance"


def has_prefix(account: str, prefix: str) -> bool:
    """True when ``account`` is ``prefix`` or one of its sub-accounts."""
    return account == prefix or account.startswith(prefix + ":")


def account_type(account: str) -> str:
    """Top-level accounting type: asset, liability, equity, income or expense."""
    head = account.split(":", 1)[0].lower()
    return {
        "assets": "asset",
        "asset": "asset",
        "liabilities": "liability",
        "liability": "liability",
        "equity": "equity",
        "income": "income",
        "revenue": "income",
        "revenues": "income",
        "expenses": "expense",
        "expense": "expense",
    }.get(head, "other")


@dataclass(frozen=True)
class Source:
    """One statement source: a bank export format tied to journal accounts."""

    name: str
    kind: str  # "pdf" or "csv"
    currency: str
    account: str = ""
    # key -> account, for formats shared by several accounts (two cards, the
    # Wio saving spaces). The key is looked for in the file name and its text.
    accounts: dict[str, str] = field(default_factory=dict)
    match: tuple[str, ...] = ()
    detect: tuple[str, ...] = ()
    invert: bool = False
    keychain: str = ""
    # Accept statements that print no balance to check against (a card CSV
    # export, say). They are still deduplicated, and are shown as unverified.
    allow_unverified: bool = False
    layout: dict = field(default_factory=dict)

    def all_accounts(self) -> list[str]:
        out = [self.account] if self.account else []
        out.extend(a for a in self.accounts.values() if a not in out)
        return out


@dataclass
class Config:
    home: Path
    reporting_currency: str = "AED"
    hledger_bin: str = "hledger"
    budget_currencies: list[str] = field(default_factory=lambda: ["AED", "INR"])
    month_start_day: int = 1
    overspending: str = "reset"  # "reset" (YNAB rule) or "carry"
    on_budget: list[str] = field(default_factory=list)
    remittance_envelope: str = "india:remittance"
    goals: dict[str, Decimal] = field(default_factory=dict)
    model_enabled: bool = True
    model_url: str = "http://127.0.0.1:8080"
    model_name: str = ""
    model_timeout: float = 60.0
    transfer_window_days: int = 4
    fx_window_days: int = 7
    fx_tolerance: float = 0.12
    sources: list[Source] = field(default_factory=list)

    # ---- paths -----------------------------------------------------------
    @property
    def main_journal(self) -> Path:
        return self.home / "main.journal"

    @property
    def accounts_journal(self) -> Path:
        return self.home / "accounts.journal"

    @property
    def prices_journal(self) -> Path:
        return self.home / "prices.journal"

    @property
    def budget_csv(self) -> Path:
        return self.home / "budget.csv"

    @property
    def rules_dir(self) -> Path:
        return self.home / "rules"

    @property
    def statements_dir(self) -> Path:
        return self.home / "statements"

    @property
    def inbox_dir(self) -> Path:
        return self.home / "inbox"

    @property
    def cache_dir(self) -> Path:
        return self.home / ".pfa"

    @property
    def duckdb_path(self) -> Path:
        return self.home / "analytics.duckdb"

    def year_journal(self, year: int) -> Path:
        return self.home / f"{year}.journal"

    # ---- account helpers -------------------------------------------------
    def is_on_budget(self, account: str) -> bool:
        return any(has_prefix(account, p) for p in self.on_budget)

    def tracked_accounts(self) -> set[str]:
        """Accounts that receive statements, so both legs of a transfer show up."""
        out: set[str] = set()
        for s in self.sources:
            out.update(s.all_accounts())
        return out

    def source(self, name: str) -> Source:
        for s in self.sources:
            if s.name == name:
                return s
        raise ConfigError(f"no source named {name!r} in pfa.toml")

    def source_for_account(self, account: str) -> Source | None:
        for s in self.sources:
            if account in s.all_accounts():
                return s
        return None


def _source(raw: dict) -> Source:
    try:
        name = raw["name"]
        kind = raw["kind"]
        currency = raw["currency"]
    except KeyError as e:
        raise ConfigError(f"[[source]] is missing {e.args[0]!r}") from None
    if kind not in ("pdf", "csv"):
        raise ConfigError(f"source {name!r}: kind must be 'pdf' or 'csv', not {kind!r}")
    account = raw.get("account", "")
    accounts = dict(raw.get("accounts", {}))
    if not account and not accounts:
        raise ConfigError(f"source {name!r}: set 'account' or an [source.accounts] table")
    return Source(
        name=name,
        kind=kind,
        currency=currency,
        account=account,
        accounts={str(k): v for k, v in accounts.items()},
        match=tuple(raw.get("match", ())),
        detect=tuple(raw.get("detect", ())),
        invert=bool(raw.get("invert", False)),
        keychain=raw.get("keychain", ""),
        allow_unverified=bool(raw.get("allow_unverified", False)),
        layout=dict(raw.get("layout", {})),
    )


def load(home: Path | None = None) -> Config:
    home = (home or default_home()).expanduser().resolve()
    path = home / "pfa.toml"
    if not path.exists():
        raise ConfigError(f"{path} not found. Run `pfa init --home {home}` first.")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None

    general = raw.get("general", {})
    budget = raw.get("budget", {})
    model = raw.get("model", {})
    transfers = raw.get("transfers", {})

    overspending = budget.get("overspending", "reset")
    if overspending not in ("reset", "carry"):
        raise ConfigError("budget.overspending must be 'reset' or 'carry'")
    start_day = int(budget.get("month_start_day", 1))
    if not 1 <= start_day <= 28:
        raise ConfigError("budget.month_start_day must be between 1 and 28")

    goals = {
        acct: Decimal(str(spec.get("target", 0) if isinstance(spec, dict) else spec))
        for acct, spec in raw.get("goals", {}).items()
    }

    cfg = Config(
        home=home,
        reporting_currency=general.get("reporting_currency", "AED"),
        hledger_bin=general.get("hledger", "hledger"),
        budget_currencies=list(budget.get("currencies", ["AED", "INR"])),
        month_start_day=start_day,
        overspending=overspending,
        on_budget=list(budget.get("on_budget", [])),
        remittance_envelope=budget.get("remittance_envelope", "india:remittance"),
        goals=goals,
        model_enabled=bool(model.get("enabled", True)),
        model_url=model.get("url", "http://127.0.0.1:8080"),
        model_name=model.get("model", ""),
        model_timeout=float(model.get("timeout", 60)),
        transfer_window_days=int(transfers.get("window_days", 4)),
        fx_window_days=int(transfers.get("fx_window_days", 7)),
        fx_tolerance=float(transfers.get("fx_tolerance", 0.12)),
        sources=[_source(s) for s in raw.get("source", [])],
    )
    names = [s.name for s in cfg.sources]
    if len(names) != len(set(names)):
        raise ConfigError("pfa.toml: source names must be unique")
    return cfg
