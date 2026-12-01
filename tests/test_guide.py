"""The in-app guide: every screen and every command is documented where it is used."""

import re

import pytest
from fastapi.testclient import TestClient

from pfa.cli import build_parser, command_reference
from pfa.web import guide
from pfa.web.app import HERE, create_app


@pytest.fixture
def client(imported):
    return TestClient(create_app(imported))


def test_guide_has_every_topic_and_no_outside_assets(client):
    r = client.get("/help")
    assert r.status_code == 200
    for t in guide.TOPICS:
        assert f'id="{t.slug}"' in r.text and f'href="#{t.slug}"' in r.text, t.slug
        assert (HERE / "templates" / "help" / f"_{t.slug}.html").exists(), t.slug
    assert not re.search(r'(?:src|href)="(?:https?:)?//', r.text)
    assert "default-src 'self'" in r.headers["content-security-policy"]


def test_links_inside_the_guide_lead_somewhere(client):
    page = client.get("/help").text
    ids = set(re.findall(r'id="([^"]+)"', page))
    for target in set(re.findall(r'href="(?:/help)?#([^"]+)"', page)):
        assert target in ids, f"#{target} is linked but nothing has that id"
    for path in set(re.findall(r'href="(/[a-z]*)(?:#[^"]*)?"', page)):
        assert client.get(path, follow_redirects=False).status_code in (200, 303), path


def test_every_screen_opens_its_own_help(client):
    screens = {
        "/review": "review", "/budget": "budget", "/accounts": "accounts", "/reports": "reports",
        "/budget/envelope?c=AED&m=2026-11&e=expenses:groceries": "budget",
    }  # fmt: skip
    assert set(screens.values()) == guide.SCREENS
    for path, slug in screens.items():
        page = client.get(path).text
        assert f'data-side-url="/help/panel/{slug}"' in page and f'href="/help#{slug}"' in page, path
        panel = client.get(f"/help/panel/{slug}")
        assert panel.status_code == 200 and guide.BY_SLUG[slug].title in panel.text
        assert "<nav>" not in panel.text  # a fragment for the panel, not a whole page
    assert 'data-side="help"' not in client.get("/help").text  # the guide does not open itself
    assert client.get("/help/panel/nothing").status_code == 404


def test_guide_describes_this_setup_not_a_generic_one(client, imported):
    page = client.get("/help").text
    assert str(imported.inbox_dir) in page and str(imported.budget_csv) in page
    for source in imported.sources:
        assert f"<code>{source.name}</code>" in page
    for account in imported.on_budget:
        assert f"<code>{account}</code>" in page
    assert f'overspending = "{imported.overspending}"' in page.replace("&#34;", '"')

    imported.overspending, imported.month_start_day, imported.model_enabled = "carry", 25, False
    page = TestClient(create_app(imported)).get("/help").text.replace("&#34;", '"')
    assert 'overspending = "carry"' in page and "starts on day 25" in page
    assert "switched off in <code>pfa.toml</code>" in page


def test_every_command_is_in_the_guide(client):
    page = client.get("/help").text
    names = [c["name"] for c in command_reference()]
    sub = next(a for a in build_parser()._actions if getattr(a, "choices", None))
    assert names == list(sub.choices) and len(names) > 15
    for c in command_reference():
        assert f'id="cmd-{c["name"]}"' in page
        assert c["usage"].startswith(f"pfa {c['name']}") and "[-h]" not in c["usage"]
    closing = next(c for c in command_reference() if c["name"] == "import")
    assert ("--closing", "closing balance, for a statement that prints none") in closing["options"]


def test_shortcuts_in_the_guide_match_the_script(client):
    """A key the script handles must be written down, on the Keyboard topic."""
    script = (HERE / "static" / "app.js").read_text()
    handled = set(re.findall(r'case "(\w+)":', script)) | set(re.findall(r'e\.key === "([^"]+)"', script))
    assert {"j", "k", "c", "t", "x", "Enter", "Escape", "?"} <= handled
    names = {"ArrowDown": "↓", "ArrowUp": "↑", "Escape": "Esc"}
    keys = client.get("/help/panel/keys").text
    for key in handled:
        assert f"<kbd>{names.get(key, key)}</kbd>" in keys, key
