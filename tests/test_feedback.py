"""Feedback notes: about the app, kept apart from the money."""

import subprocess
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from pfa import feedback, gitops
from pfa.cli import main
from pfa.web.app import create_app


@pytest.fixture
def client(imported):
    return TestClient(create_app(imported))


def test_notes_round_trip_and_stay_out_of_the_finance_history(imported):
    assert feedback.read(imported) == [] and feedback.markdown([]) == ""
    when = datetime(2026, 12, 1, 9, 30)
    a = feedback.add(imported, "  Cover should pick the source for me  ", "missing", page="/budget?c=AED&m=2026-12",
                     screen="budget", section="Envelopes", target="td.avail > button#c-expenses-dining.small.cover",
                     label="Cover", viewport="1440x900", theme="dark", now=when)  # fmt: skip
    b = feedback.add(imported, "two\nlines", "nonsense", page="https://evil.example/x", screen="Bud get", viewport="wide")
    assert a.text == "Cover should pick the source for me" and a.at == "2026-12-01 09:30" and a.kind_label == "Missing"
    assert (b.kind, b.page, b.screen, b.viewport, b.where) == ("confusing", "", "", "", "Somewhere")
    assert [n.id for n in feedback.read(imported)] == [a.id, b.id] and a.id != b.id

    path = feedback.path(imported)
    assert path.parent == imported.cache_dir
    if gitops.is_repo(imported.home):  # .pfa/ is ignored, so a note can never ride along in a commit
        status = subprocess.run(["git", "-C", str(imported.home), "status", "--porcelain"], capture_output=True, text=True)
        assert status.stdout == ""
        assert not gitops.commit(imported, "nothing to commit")

    feedback.remove(imported, a.id)
    assert [n.id for n in feedback.read(imported)] == [b.id]
    with pytest.raises(feedback.FeedbackError, match="already gone"):
        feedback.remove(imported, a.id)
    assert feedback.clear(imported) == 1 and not path.exists() and feedback.clear(imported) == 0


def test_a_note_needs_words_and_a_damaged_line_loses_only_itself(imported):
    with pytest.raises(feedback.FeedbackError, match="write a note first"):
        feedback.add(imported, "   ")
    with pytest.raises(feedback.FeedbackError, match="too long"):
        feedback.add(imported, "x" * (feedback.MAX_TEXT + 1))
    assert not feedback.path(imported).exists()
    kept = feedback.add(imported, "kept")
    with feedback.path(imported).open("a") as f:
        f.write("{not json\n[1, 2]\n")
    assert [n.id for n in feedback.read(imported)] == [kept.id]


def test_markdown_says_where_and_cannot_be_broken_out_of(imported):
    feedback.add(imported, "The total is in the wrong column.\nIt should sit under Spent.", "broken",
                 page="/budget?c=AED&m=2026-12", screen="budget", section="Envelopes",
                 target="table.budget > tfoot > tr > th:nth-child(4)", viewport="1440x900", theme="light",
                 now=datetime(2026, 12, 1, 9, 30))  # fmt: skip
    feedback.add(imported, "No way to rename an envelope", "missing", screen="budget", section="Enve`lopes\nx",
                 target="a`b\n- injected", label="Co`ver")  # fmt: skip
    text = feedback.markdown(feedback.read(imported))
    assert text.startswith("# pfa: feedback on the app\n") and "2 notes taken inside the app" in text
    assert "## 1. Broken: Budget" in text and "- Page: `/budget?c=AED&m=2026-12`" in text
    assert "- About: `table.budget > tfoot > tr > th:nth-child(4)`, in “Envelopes”" in text
    assert "- Window: 1440x900, light" in text and "- Noted: 2026-12-01 09:30" in text
    assert "The total is in the wrong column.\nIt should sit under Spent." in text
    assert "## 2. Missing: Budget" in text and "- About: “Co'ver” `a'b - injected`, in “Enve'lopes x”" in text
    version = feedback.code_version()
    assert (f"against {version}" in text) if version else ("against" not in text)


def test_feedback_through_the_app(client, imported):
    for path in ("/review", "/budget", "/accounts", "/reports", "/help"):
        page = client.get(path).text
        assert 'data-side="feedback" data-side-url="/feedback/panel"' in page, path
        assert '<span id="feedback-count" class="count" hidden>0</span>' in page
    panel = client.get("/feedback/panel")
    assert panel.status_code == 200 and "No notes yet" in panel.text and "<nav>" not in panel.text

    form = {"text": "Which month does Average cover? <b>unclear</b>", "kind": "confusing", "page": "/budget?c=AED&m=2026-12",
            "screen": "budget", "target": "table.budget > thead > tr > th:nth-child(2)", "label": "Average",
            "section": "Envelopes", "viewport": "1440x900", "theme": "dark"}  # fmt: skip
    r = client.post("/feedback", data=form)
    assert r.status_code == 200 and "Noted: confusing, Budget." in r.text and 'data-saved="1"' in r.text
    assert "&lt;b&gt;unclear&lt;/b&gt;" in r.text and "<b>unclear</b>" not in r.text
    assert '<span id="feedback-count" class="count" hx-swap-oob="true">1</span>' in r.text
    assert "1 note waiting" in r.text and "“Average”" in r.text
    note = feedback.read(imported)[0]
    assert (note.screen, note.label, note.theme) == ("budget", "Average", "dark")

    r = client.post("/feedback", data={"text": "  "})
    assert "write a note first" in r.text and 'data-saved="1"' not in r.text and len(feedback.read(imported)) == 1

    assert 'class="count">1</span>' in client.get("/review").text
    full = client.get("/feedback")
    assert full.status_code == 200 and "<nav>" in full.text and "hx-swap-oob" not in full.text
    assert 'data-side="feedback"' not in full.text  # the page does not open itself in a panel
    md = client.get("/feedback.md")
    assert md.headers["content-type"].startswith("text/plain") and md.text == feedback.markdown(feedback.read(imported))

    r = client.post("/feedback/delete", data={"id": note.id})
    assert "Note deleted." in r.text and feedback.read(imported) == []
    assert "already gone" in client.post("/feedback/delete", data={"id": note.id}).text
    client.post("/feedback", data={"text": "one"})
    client.post("/feedback", data={"text": "two"})
    r = client.post("/feedback/clear")
    assert "2 notes cleared." in r.text and "No notes yet" in r.text and client.get("/feedback.md").text == ""


def test_other_sites_cannot_leave_notes(client, imported):
    r = client.post("/feedback", data={"text": "planted"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and feedback.read(imported) == []


def test_feedback_from_the_terminal(imported, capsys):
    home = ["--home", str(imported.home)]
    assert main([*home, "feedback"]) == 0 and "no feedback notes" in capsys.readouterr().out
    feedback.add(imported, "The Pair button needs a label", "confusing", screen="review")
    assert main([*home, "feedback"]) == 0
    assert capsys.readouterr().out == feedback.markdown(feedback.read(imported))
    assert main([*home, "feedback", "--clear"]) == 0 and "1 feedback note(s) deleted" in capsys.readouterr().out
    assert feedback.read(imported) == []
