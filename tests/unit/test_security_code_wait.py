"""A board that e-mails a security code after Submit: a headed run keeps the page
open while the person types it, and never types one itself. Fake page, no browser."""
import pytest

from src.jobapply.tools import ats_apply_tool as ats
from src.jobapply.tools import greenhouse_apply_tool as gh

THANKS, CODE = "Thank you for applying", "security code"


class _Loc:
    def __init__(self, page, text=""):
        self.page, self.text = page, text

    @property
    def first(self):
        return self

    def count(self):
        return 1

    def is_visible(self):
        return (self.text == CODE and self.page.clicks > 0 and not self.page.confirmed
                or self.text == THANKS and self.page.confirmed
                or not self.text)

    def click(self, timeout=None):
        self.page.clicks += 1


class FakePage:
    """Asks for a code from Submit on; ``typed_at`` ms later the 'person' enters
    it (None = never), or closes the window at ``closed_at``."""
    url = "https://jobs.example/apply"

    def __init__(self, typed_at=None, closed_at=None):
        self.typed_at, self.closed_at = typed_at, closed_at
        self.clicks, self.clock, self.confirmed = 0, 0, False

    def wait_for_timeout(self, ms):
        self.clock += ms
        if self.closed_at is not None and self.clock >= self.closed_at:
            raise RuntimeError("Target page, context or browser has been closed")
        if self.typed_at is not None and self.clock >= self.typed_at:
            self.confirmed = True

    def evaluate(self, script, *a):
        return "" if "iframe[src]" in script else []

    def locator(self, sel):
        return _Loc(self)

    def get_by_text(self, txt, exact=False):
        return _Loc(self, txt)


def _via_ats(page, log, monkeypatch):
    return ats.submit_and_confirm(
        page, {"platform": "ashby", "token": "acme", "job_id": "1"}, {}, dry_run=False,
        label="Ashby", submit_selectors=["button"], success_texts=(THANKS,),
        verify_texts=(CODE,), log=log)


def _via_greenhouse(page, log, monkeypatch):
    monkeypatch.setattr(gh, "_open_form", lambda *a: True)
    monkeypatch.setattr(gh, "_fill_form", lambda *a: [])
    monkeypatch.setattr(gh, "_refill_cleared", lambda *a: None)
    job = {"token": "acme", "job_id": "1", "title": "Engineer", "company": "Acme",
           "location": "Remote", "url": "https://jobs.example/apply"}
    return gh._apply_to_job(page, job, [], False, log)


@pytest.fixture(params=[_via_ats, _via_greenhouse], ids=["submit_and_confirm", "greenhouse"])
def submit(request, monkeypatch):
    monkeypatch.setenv("ATS_HEADLESS", "0")
    monkeypatch.setenv("ATS_CODE_WAIT_S", "180")
    return lambda page, logs: request.param(page, logs.append, monkeypatch)


def test_waits_for_the_person_to_type_the_code_then_confirms(submit):
    page, logs = FakePage(typed_at=60_000), []
    entry = submit(page, logs)
    assert entry["status"] == "submitted" and entry["submitted"] is True
    assert any(m.startswith("⏸") and "type it in the browser window" in m for m in logs)
    assert page.clicks == 1 and page.clock < 62_000     # never re-submits; stops once confirmed


def test_no_code_typed_still_needs_verification(submit, monkeypatch):
    monkeypatch.setenv("ATS_CODE_WAIT_S", "30")
    page, logs = FakePage(), []
    entry = submit(page, logs)
    assert entry["status"] == "needs_verification" and entry["submitted"] is False
    assert page.clicks == 1 and page.clock <= 32_000


def test_window_closed_while_waiting_is_recorded_not_raised(submit):
    """Submit was clicked, so the ledger must get its pending entry."""
    entry = submit(FakePage(closed_at=10_000), [])
    assert entry["status"] == "needs_verification"


@pytest.mark.parametrize("env", [{"ATS_HEADLESS": "1"}, {"ATS_CODE_WAIT_S": "0"}])
def test_headless_or_off_does_not_wait(submit, monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    page, logs = FakePage(typed_at=60_000), []
    entry = submit(page, logs)
    assert entry["status"] == "needs_verification" and page.clock <= 1_000
    assert not any(m.startswith("⏸") for m in logs)
