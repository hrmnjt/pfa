"""The local model: it suggests and flags, and never writes to the journal.

Talks to a llama.cpp server over its OpenAI-compatible API. Only loopback
addresses are accepted, so statement text cannot be sent off the machine by a
mistyped setting. What the model returns is kept in a cache file under
``.pfa/`` that can be deleted at any time.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlparse

import httpx

from .config import Config
from .journal import atomic_write


class ModelError(Exception):
    pass


def is_loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class Suggestion:
    category: str = ""
    confidence: float = 0.0
    flag: str = ""  # why the model thinks the row looks wrong, if it does


class Sidecar:
    """Model output keyed by transaction id. Disposable."""

    def __init__(self, cfg: Config):
        self.path = cfg.cache_dir / "suggestions.json"
        self._data: dict[str, dict] | None = None

    def _load(self) -> dict[str, dict]:
        if self._data is None:
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._data = {}
        return self._data

    def get(self, txn_id: str) -> Suggestion | None:
        raw = self._load().get(txn_id)
        return Suggestion(**raw) if raw else None

    def put(self, txn_id: str, **fields) -> None:
        data = self._load()
        current = data.get(txn_id, asdict(Suggestion()))
        current.update({k: v for k, v in fields.items() if v not in (None, "")})
        data[txn_id] = current

    def drop(self, txn_id: str) -> None:
        self._load().pop(txn_id, None)

    def save(self) -> None:
        if self._data is not None:
            atomic_write(self.path, json.dumps(self._data, indent=1, sort_keys=True))


def _extract_json(text: str):
    """Models wrap JSON in prose or code fences often enough to plan for it."""
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    for opener, closer in (("[", "]"), ("{", "}")):
        start, end = text.find(opener), text.rfind(closer)
        if 0 <= start < end:
            try:
                return json.loads(text[start : end + 1])
            except ValueError:
                continue
    raise ModelError("the model did not return JSON")


class LocalModel:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.url = cfg.model_url.rstrip("/")
        if not is_loopback(self.url):
            raise ModelError(
                f"model.url is {self.url!r}. Only a loopback address (127.0.0.1, localhost) "
                "is accepted: statement data must not leave this machine."
            )

    def available(self) -> bool:
        if not self.cfg.model_enabled:
            return False
        try:
            # trust_env=False: never route through a proxy from the environment
            with httpx.Client(timeout=2.0, trust_env=False) as client:
                return client.get(f"{self.url}/v1/models").status_code < 500
        except httpx.HTTPError:
            return False

    def chat(self, system: str, user: str, max_tokens: int = 2048) -> str:
        body = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        if self.cfg.model_name:
            body["model"] = self.cfg.model_name
        try:
            with httpx.Client(timeout=self.cfg.model_timeout, trust_env=False) as client:
                r = client.post(f"{self.url}/v1/chat/completions", json=body)
                r.raise_for_status()
                return r.json()["choices"][0]["message"]["content"] or ""
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
            raise ModelError(f"local model request failed: {e}") from None

    # ---- tasks -----------------------------------------------------------
    def categorise(self, rows: list[dict], categories: list[str], examples: list[tuple[str, str]]) -> dict[str, Suggestion]:
        """Suggest a category for each row. ``rows`` are {id, description, amount, currency}."""
        if not rows:
            return {}
        system = (
            "You categorise bank transactions for a personal budget. For each transaction pick "
            "exactly one category from the list, or \"unknown\" if none fits. Negative amounts are "
            "money out. Reply with a JSON array only: "
            '[{"id": "...", "category": "...", "confidence": 0.0-1.0}]'
        )
        shown = "\n".join(f"- {d} -> {c}" for d, c in examples[:40])
        user = (
            "Categories:\n" + "\n".join(f"- {c}" for c in categories)
            + ("\n\nExamples already approved:\n" + shown if shown else "")
            + "\n\nTransactions:\n" + json.dumps(rows, ensure_ascii=False)
        )  # fmt: skip
        allowed = set(categories)
        out: dict[str, Suggestion] = {}
        for item in _as_list(_extract_json(self.chat(system, user))):
            if not isinstance(item, dict):
                continue
            category = str(item.get("category", "")).strip()
            if category in allowed:  # the model may only choose, never invent
                out[str(item.get("id", ""))] = Suggestion(category, _confidence(item.get("confidence")))
        return out

    def flag(self, rows: list[dict]) -> dict[str, str]:
        """Rows that look wrong: a garbled payee, a date out of order, an odd amount."""
        if not rows:
            return {}
        system = (
            "You review rows parsed from a bank statement, in statement order. Flag only rows "
            "that look like a parsing mistake or need a human look: garbled or truncated payee "
            "text, a date out of sequence, or an amount wildly out of line for that payee. Most "
            "rows are fine; return an empty array if nothing stands out. Reply with a JSON array "
            'only: [{"id": "...", "reason": "short reason"}]'
        )
        known = {r["id"] for r in rows}
        out = {}
        for item in _as_list(_extract_json(self.chat(system, json.dumps(rows, ensure_ascii=False)))):
            if isinstance(item, dict) and str(item.get("id")) in known and item.get("reason"):
                out[str(item["id"])] = re.sub(r"\s+", " ", str(item["reason"]))[:200]
        return out

    def sql(self, question: str, schema: str) -> str:
        system = (
            "You write one DuckDB SQL SELECT statement that answers the question, using only the "
            "tables and columns in the schema. Amounts in `spend` are positive for money spent. "
            "Never mix currencies in one sum: group by currency. Reply with the SQL only."
        )
        text = self.chat(system, f"Schema:\n{schema}\n\nQuestion: {question}", max_tokens=600)
        m = re.search(r"```(?:sql)?\s*(.+?)```", text, re.DOTALL | re.IGNORECASE)
        return (m.group(1) if m else text).strip().rstrip(";")


def _as_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for v in value.values():
            if isinstance(v, list):
                return v
    return []


def _confidence(value) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def chunks(items: list, size: int = 30):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def connect(cfg: Config) -> LocalModel | None:
    """The model if it is enabled and answering; otherwise None and the app carries on."""
    if not cfg.model_enabled:
        return None
    try:
        model = LocalModel(cfg)
    except ModelError:
        return None
    return model if model.available() else None
