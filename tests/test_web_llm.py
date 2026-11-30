import json

import pytest
from fastapi.testclient import TestClient

from pfa import llm, review
from pfa.hledger import Journal
from pfa.web import charts
from pfa.web.app import create_app


@pytest.fixture
def client(imported):
    return TestClient(create_app(imported))


def test_every_screen_renders(client):
    for path in ("/review", "/review?sort=date", "/budget", "/budget?c=INR&m=2026-10", "/accounts", "/reports", "/reports?c=INR"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "<nav>" in r.text
    assert client.get("/", follow_redirects=False).headers["location"] == "/review"


def test_no_outside_assets_and_a_strict_policy(client):
    for path in ("/review", "/budget", "/accounts", "/reports"):
        r = client.get(path)
        assert "http://" not in r.text and "https://" not in r.text, path
        assert "default-src 'self'" in r.headers["content-security-policy"]
    for asset in ("/static/app.css", "/static/app.js", "/static/htmx.min.js"):
        assert client.get(asset).status_code == 200


def test_only_answers_as_localhost(client):
    assert client.get("/review", headers={"host": "evil.example"}).status_code == 400
    assert client.get("/review", headers={"host": "192.168.1.20:8765"}).status_code == 400
    assert client.get("/review", headers={"host": "127.0.0.1:8765"}).status_code == 200
    assert client.get("/review", headers={"host": "localhost:8765"}).status_code == 200


def test_cross_site_writes_are_refused(client, imported):
    before = imported.budget_csv.read_text()
    form = {"c": "AED", "m": "2026-11", "envelope": "expenses:groceries", "amount": "999"}
    assert client.post("/budget/assign", data=form, headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/budget/assign", data=form, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert imported.budget_csv.read_text() == before
    ok = client.post("/budget/assign", data=form, headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"})
    assert ok.status_code == 200 and "999.00" in imported.budget_csv.read_text()


def test_serve_binds_to_loopback_only(monkeypatch, imported):
    import uvicorn

    from pfa.web import app as web

    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    web.serve(imported, 9999)
    assert seen["host"] == "127.0.0.1" and seen["port"] == 9999


def test_review_and_budget_through_the_app(client, imported):
    item = next(i for i in review.queue(imported, Journal(imported)) if "ZUMA" in i.txn.description)
    r = client.post("/review/approve", data={"id": item.id, "account": "expenses:dining", "pattern": item.pattern, "rule": "on"})
    assert r.status_code == 200 and "set to expenses:dining" in r.text
    assert not [i for i in review.queue(imported, Journal(imported)) if "ZUMA" in i.txn.description]

    r = client.post("/review/approve", data={"id": item.id, "account": "", "pattern": ""})
    assert "choose a category first" in r.text
    r = client.post("/review/approve", data={"id": "000000000000", "account": "expenses:dining"})
    assert "no transaction" in r.text

    r = client.post("/budget/seed", data={"c": "AED", "m": "2026-12"})
    assert "filled from your average monthly spending" in r.text
    r = client.post("/budget/move", data={"c": "AED", "m": "2026-12", "src": "expenses:housing:rent", "dst": "expenses:dining", "amount": "50"})
    assert "Moved 50.00 AED from housing:rent to dining" in r.text
    r = client.post("/budget/assign", data={"c": "AED", "m": "2026-12", "envelope": "expenses:dining", "amount": "lots"})
    assert "not a number" in r.text
    r = client.get("/budget/envelope", params={"c": "AED", "m": "2026-11", "e": "expenses:housing:rent"})
    assert "RENT PAYMENT" in r.text and "7,500.00" in r.text

    r = client.post("/accounts/adjust", data={"account": "assets:uae:cash:self", "balance": "120", "currency": "AED", "on": "2026-11-30"})
    assert "set to 120.00 AED" in r.text
    r = client.post("/reports/run", data={"sql": "SELECT count(*) AS rows FROM postings"})
    assert "<th>rows</th>" in r.text
    r = client.post("/reports/run", data={"sql": "DROP TABLE postings"})
    assert "only SELECT queries" in r.text
    Journal(imported).check()


def test_descriptions_are_escaped(client, imported):
    path = imported.home / "2026.journal"
    text = path.read_text()
    victim = next(i for i in review.queue(imported, Journal(imported)) if i.uncategorised)
    assert victim.txn.description in text
    path.write_text(text.replace(victim.txn.description, "<script>alert(1)</script>", 1))
    page = client.get("/review?sort=date").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_charts_are_plain_svg_with_escaped_labels():
    svg = charts.stacked_columns(["2026-10", "2026-11"], [("a<b", [10.0, 20.0], "var(--s1)"), ("c", [5.0, 0.0], "var(--s2)")], "AED", "t<")
    assert svg.startswith("<svg") and "<script" not in svg and "a<b" not in svg and 'aria-label="t&lt;"' in svg
    line = charts.line_chart(["a", "b", "c"], [("x", [1.0, None, 3.0], "var(--s1)")], "AED", "title")
    assert line.count('class="hit"') == 3
    assert charts.line_chart([], [], "AED", "t") == "" and charts.sparkline([1.0]) == ""
    assert charts.nice_ticks(0, 17200)[-1] >= 17200
    assert [charts.compact(v, 20000, 5000) for v in (0, 5000, 20000)] == ["0", "5K", "20K"]
    assert [charts.compact(v, 23.5, 0.5) for v in (22, 22.5)] == ["22.0", "22.5"]


# ---- the local model ---------------------------------------------------------


def test_model_must_be_on_this_machine(imported):
    assert llm.is_loopback("http://127.0.0.1:8080") and llm.is_loopback("http://localhost:8080/v1") and llm.is_loopback("http://[::1]:1")
    for outside in ("https://api.example.com", "http://192.168.1.5:8080", "http://127.0.0.1.evil.com", "http://0.0.0.0:8080"):
        assert not llm.is_loopback(outside)
    imported.model_url = "https://api.example.com"
    with pytest.raises(llm.ModelError, match="must not leave this machine"):
        llm.LocalModel(imported)
    assert llm.connect(imported) is None


def test_model_may_only_choose_from_known_categories(imported, monkeypatch):
    model = llm.LocalModel(imported)
    reply = [
        {"id": "a", "category": "expenses:dining", "confidence": 0.9},
        {"id": "b", "category": "expenses:invented", "confidence": 1},
        {"id": "c", "category": "expenses:groceries", "confidence": "high"},
    ]
    monkeypatch.setattr(model, "chat", lambda *a, **k: "Here you go:\n```json\n" + json.dumps(reply) + "\n```")
    rows = [{"id": x, "description": "d", "amount": "-1", "currency": "AED"} for x in "abc"]
    out = model.categorise(rows, ["expenses:dining", "expenses:groceries"], [])
    assert set(out) == {"a", "c"} and out["a"].confidence == 0.9 and out["c"].confidence == 0.0
    monkeypatch.setattr(model, "chat", lambda *a, **k: json.dumps([{"id": "a", "reason": "payee  garbled"}, {"id": "zzz", "reason": "x"}]))
    assert model.flag(rows) == {"a": "payee garbled"}
    monkeypatch.setattr(model, "chat", lambda *a, **k: "I cannot help")
    with pytest.raises(llm.ModelError):
        model.categorise(rows, ["expenses:dining"], [])
    monkeypatch.setattr(model, "chat", lambda *a, **k: "```sql\nSELECT 1;\n```")
    assert model.sql("q", "schema") == "SELECT 1"


def test_suggestions_never_reach_the_journal(imported, monkeypatch):
    journal = Journal(imported)
    before = {p.name: p.read_text() for p in imported.home.glob("*.journal")}

    class Fake:
        def categorise(self, rows, categories, examples):
            return {r["id"]: llm.Suggestion("expenses:dining", 0.8) for r in rows}

    n = review.suggest(imported, journal, Fake())
    assert n > 0
    assert before == {p.name: p.read_text() for p in imported.home.glob("*.journal")}
    assert (imported.cache_dir / "suggestions.json").exists()
    item = next(i for i in review.queue(imported, journal) if i.uncategorised and not i.maybe)
    assert item.proposed == "expenses:dining" and item.suggestion.confidence == 0.8
    (imported.cache_dir / "suggestions.json").unlink()  # the cache is disposable
    assert next(i for i in review.queue(imported, journal) if i.id == item.id).proposed == ""
