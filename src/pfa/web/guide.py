"""The in-app guide: what each topic is called and which screen it explains.

The words live in ``templates/help/_<slug>.html``. Each one is written once
and shown twice: as a section of the full guide at ``/help``, and on its own
in the side panel a screen opens with ``?``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Topic:
    slug: str
    title: str
    summary: str
    screen: bool = False  # True when a screen of the same name opens it with "?"


TOPICS = (
    Topic("start", "The weekly flow", "What the app is for and the three steps you repeat."),
    Topic("review", "Review", "Import statements, give rows a category, clear flags.", screen=True),
    Topic("budget", "Budget", "Envelopes, to-assign, covering overspending.", screen=True),
    Topic("accounts", "Accounts", "Balances, statement coverage, checkpoints, undo.", screen=True),
    Topic("reports", "Reports", "Trends, recurring payments, net worth, questions in SQL.", screen=True),
    Topic("importing", "Statements and importing", "How a file becomes journal entries, and what stops it."),
    Topic("files", "Where everything lives", "The finance directory, file by file."),
    Topic("settings", "Your setup", "What pfa.toml says right now and what each setting does."),
    Topic("service", "Running it all the time", "Let macOS start the app at login and keep it up."),
    Topic("privacy", "Privacy and backups", "What stays on this machine, and what is left to you."),
    Topic("keys", "Keyboard", "Every shortcut in one place."),
    Topic("commands", "Commands", "Everything the screens do, from the terminal."),
    Topic("feedback", "Feedback on the app", "Note what is broken or missing, on the screen it is about."),
    Topic("limits", "Not built", "What the app does not do."),
)
BY_SLUG = {t.slug: t for t in TOPICS}
SCREENS = frozenset(t.slug for t in TOPICS if t.screen)
