"""Settling 104's "pending" ledger entries from what the job page shows. No browser."""
import json

import pytest

from src.jobapply.tools import tw104_reconcile as rec


class _Button:
    def __init__(self, text):
        self.text = text

    def inner_text(self, timeout=None):
        return self.text


class _Page:
    def __init__(self):
        self.urls = []

    def goto(self, url, **_k):
        self.urls.append(url)

    def wait_for_selector(self, *_a, **_k):
        pass


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    monkeypatch.setattr(rec.pacing, "pace", lambda _log: None)


@pytest.mark.parametrize("button,challenged,want", [
    (_Button("已應徵"), False, "applied"),
    (_Button("應徵"), False, "not_applied"),
    (None, False, "closed"),
    (None, True, "blocked"),
])
def test_read_state_reads_the_apply_button(monkeypatch, button, challenged, want):
    monkeypatch.setattr(rec, "first_visible", lambda _page, _sels: button)
    monkeypatch.setattr(rec.tool, "_bot_challenged", lambda _page: challenged)
    page = _Page()
    assert rec.read_state(page, "abc12") == want
    assert page.urls == ["https://www.104.com.tw/job/abc12"]


def _ledger(tmp_path, entries):
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return str(path)


def test_settle_confirms_only_what_104_shows_as_applied(tmp_path):
    path = _ledger(tmp_path, {
        "a": {"title": "A", "applied_at": "2026-11-25T02:31:44+00:00", "status": "pending"},
        "b": {"title": "B", "status": "pending"},
        "c": {"title": "C", "status": "pending"},
        "d": {"title": "D", "status": "applied"},
    })
    done = rec.settle(path, {"a": "applied", "b": "not_applied", "c": "closed", "d": "applied"})
    ledger = json.loads(open(path, encoding="utf-8").read())
    assert done == {"confirmed": 1, "released": 0}
    assert ledger["a"]["status"] == "applied" and ledger["a"]["confirmed_by"] == "reconcile"
    assert ledger["a"]["applied_at"] == "2026-11-25T02:31:44+00:00"   # the original date is kept
    assert ledger["b"]["status"] == "pending" and ledger["c"]["status"] == "pending"
    assert ledger["d"] == {"title": "D", "status": "applied"}          # never touched


def test_settle_releases_a_never_received_job_only_when_asked(tmp_path):
    path = _ledger(tmp_path, {"b": {"status": "pending"}, "c": {"status": "pending"}})
    assert rec.settle(path, {"b": "not_applied", "c": "closed"}, release=True) == {
        "confirmed": 0, "released": 1}
    ledger = json.loads(open(path, encoding="utf-8").read())
    assert "b" not in ledger and ledger["c"]["status"] == "pending"   # a closed job stays blocked


def test_settle_leaves_an_entry_another_run_changed_meanwhile(tmp_path):
    path = _ledger(tmp_path, {"a": {"status": "claimed", "claimed_at": "2026-12-27T00:00:00+00:00"}})
    assert rec.settle(path, {"a": "applied"}) == {"confirmed": 0, "released": 0}
    assert json.loads(open(path, encoding="utf-8").read())["a"]["status"] == "claimed"


def test_reconcile_with_nothing_pending_opens_no_browser(tmp_path):
    path = _ledger(tmp_path, {"d": {"status": "applied"}})
    assert rec.reconcile(ledger_path=path, state_path="/nonexistent") == {
        "pending": 0, "states": {}, "counts": {}, "stopped": ""}


def test_reconcile_without_a_session_is_an_error_not_a_guess(tmp_path):
    path = _ledger(tmp_path, {"a": {"status": "pending"}})
    out = rec.reconcile(ledger_path=path, state_path=str(tmp_path / "missing.json"))
    assert "No saved 104.com.tw session" in out["error"] and out["states"] == {}
