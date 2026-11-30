"""Shared fixtures. Everything runs on synthetic statements; there is no real data here."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest

from pfa import config
from pfa.demo import build_demo
from pfa.hledger import Journal
from pfa.importer import Importer

END = date(2026, 11, 30)


@pytest.fixture(scope="session")
def hledger_available():
    if shutil.which("hledger") is None:
        pytest.skip("hledger is not installed")


@pytest.fixture(scope="session")
def demo_inbox(tmp_path_factory, hledger_available) -> Path:
    """Three months of statements, generated but not yet imported."""
    home = tmp_path_factory.mktemp("inbox") / "finance"
    build_demo(home, months=3, end=END)
    return home


@pytest.fixture(scope="session")
def demo_imported(tmp_path_factory, demo_inbox) -> Path:
    """The same directory after a full import. Treat as read-only."""
    home = tmp_path_factory.mktemp("imported") / "finance"
    shutil.copytree(demo_inbox, home)
    results = Importer(config.load(home)).import_inbox()
    assert all(r.ok for r in results), [r.message for r in results if not r.ok]
    return home


@pytest.fixture
def fresh(tmp_path, demo_inbox) -> config.Config:
    """A private copy with statements waiting in the inbox."""
    home = tmp_path / "finance"
    shutil.copytree(demo_inbox, home)
    return config.load(home)


@pytest.fixture
def imported(tmp_path, demo_imported) -> config.Config:
    """A private copy with everything imported, safe to change."""
    home = tmp_path / "finance"
    shutil.copytree(demo_imported, home)
    return config.load(home)


@pytest.fixture
def journal(imported) -> Journal:
    return Journal(imported)
