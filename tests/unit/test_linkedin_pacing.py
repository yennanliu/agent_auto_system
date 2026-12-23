"""LinkedIn request budget, restriction detection and early stops (no browser)."""
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.automation.tools import linkedin_apply_tool as t
from src.automation.tools import linkedin_pacing as P
from tests.unit.test_linkedin_apply import _EASY, _fake_run, _job

NOTICE = ("您的帳戶存取權限已被限制，期限：8 小時\n我什麼時候能重新取得存取權限?\n"
          "您的帳戶受限至 2026 年 12 月 23 日 的 下午10:27（CST）為止。")


def _state():
    with open(P.state_path(), encoding="utf-8") as f:
        return json.load(f)


def _no_sleep(_s):
    pass


@pytest.fixture
def clock(monkeypatch):
    """A clock that only moves when told to; no jitter."""
    c = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(P, "time", SimpleNamespace(time=lambda: c.now))
    monkeypatch.setattr(P, "JITTER", 0)
    monkeypatch.setenv("LINKEDIN_MIN_INTERVAL_SECS", "6")
    monkeypatch.setenv("LINKEDIN_BLOCK_MARGIN_HOURS", "12")
    return c


class _El:
    def __init__(self, text): self.text = text
    def is_visible(self): return True

    def inner_text(self, **_k):
        if self.text is None:
            raise RuntimeError("page went away")
        return self.text


class _Loc(_El):
    """Locator over ``texts``; as an element it is the first of them."""
    def __init__(self, texts):
        super().__init__(texts[0] if texts else "")
        self.texts = texts

    def count(self): return len(self.texts)
    def nth(self, i): return _El(self.texts[i])
    def filter(self, has_text): return _Loc([x for x in self.texts if has_text.search(x)])


class _NoticePage:
    """``heading`` is a heading / dialog element, ``text`` is running text.
    ``readable=False``: elements are found but their text can't be read."""
    url = "https://www.linkedin.com/jobs/"

    def __init__(self, heading="", text="", readable=True):
        self.heading, self.text, self.readable = heading, text, readable

    def get_by_text(self, pattern):
        found = [x for x in (self.heading, self.text) if pattern.search(x)]
        return _Loc(found if self.readable else [None for _ in found])

    def locator(self, sel):
        if sel == "body":
            return _Loc([f"{self.heading}\n{self.text}" if self.readable else None])
        return _Loc([self.heading])


def test_requests_share_one_rate(clock):
    waits: list[float] = []
    for _ in range(3):
        slept: list[float] = []
        P.spend(sleep=slept.append)
        waits.append(sum(slept))
    assert waits == pytest.approx([0, 6, 12])


def test_daily_budget_stops_and_frees_after_24h(clock, monkeypatch):
    monkeypatch.setenv("LINKEDIN_DAILY_BUDGET", "2")
    start = clock.now
    P.spend(sleep=_no_sleep)
    P.spend(sleep=_no_sleep)
    with pytest.raises(P.LinkedInStop, match="budget used up"):
        P.spend(sleep=_no_sleep)
    # Counted at the time they go out; the refused one is not counted.
    assert _state()["spent"] == [start, start + 6]
    clock.now = start + P.WINDOW_SECS + 1  # only the first has aged out
    P.spend(sleep=_no_sleep)
    with pytest.raises(P.LinkedInStop, match="budget used up"):
        P.spend(sleep=_no_sleep)


def test_unusable_state_stops_instead_of_forgetting(monkeypatch, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    (tmp_path / "file").write_text("")
    for path in (bad, tmp_path / "file" / "p.json"):  # corrupt; unwritable
        monkeypatch.setenv("LINKEDIN_PACING_STATE", str(path))
        for call in (P.check, lambda: P.spend(sleep=_no_sleep), lambda: P.block(60, "x")):
            with pytest.raises(P.LinkedInStop, match="pacing state"):
                call()
    assert bad.read_text() == "{not json"  # evidence kept, not overwritten


def test_failed_state_write_stops_the_request(monkeypatch):
    def full(*_a):
        raise OSError("disk full")
    monkeypatch.setattr(P._shared, "_write", full)
    with pytest.raises(P.LinkedInStop, match="can't be saved"):
        P.spend(sleep=_no_sleep)


def test_restriction_end_is_read_from_the_notice():
    end = datetime(2026, 12, 23, 22, 27).timestamp()
    heading, body = NOTICE.split("\n", 1)
    assert P.restriction_secs(heading, body, now=end - 5 * 3600) == 5 * 3600
    # an end already past falls back to the stated length, then to a day
    assert P.restriction_secs(heading, body, now=end + 60) == 8 * 3600
    assert P.restriction_secs("restricted", "40 hours per week") == P.RESTRICTED_FALLBACK_SECS


def test_restriction_notice_blocks_every_run_past_its_end(clock):
    with pytest.raises(P.LinkedInStop, match="restricted the account"):
        P.stop_if_restricted(_NoticePage("Your account has been temporarily restricted for 8 hours"))
    until = clock.now + (8 + 12) * 3600
    assert _state()["blocked_until"] == until
    P.block(60, "shorter")  # never shortens
    assert _state()["blocked_until"] == until
    with pytest.raises(P.LinkedInStop):
        P.spend(sleep=_no_sleep)


def test_real_notice_counts_wherever_it_is(clock):
    with pytest.raises(P.LinkedInStop, match="restricted the account"):
        P.stop_if_restricted(_NoticePage(text="您的帳戶存取權限已被限制，期限：8 小時"))


def test_notice_whose_text_cannot_be_read_still_blocks(clock):
    with pytest.raises(P.LinkedInStop, match="restricted the account"):
        P.stop_if_restricted(_NoticePage(NOTICE, readable=False))
    assert _state()["blocked_until"] == clock.now + P.RESTRICTED_FALLBACK_SECS + 12 * 3600


def test_ordinary_pages_are_not_restrictions():
    P.stop_if_restricted(_NoticePage("Backend Engineer", "Restricted stock units."))
    # employer-written text must not take every run down
    P.stop_if_restricted(_NoticePage(
        "Backend Engineer", "Your account has been restricted to remote roles. 40 hours per week."))
    P.stop_if_restricted(object())  # unreadable page
    P.stop_if_throttled(200)
    P.stop_if_throttled(404)
    P.check()


class _NavPage:
    """goto() gets ``status``, then fails the way Chrome does on an empty body."""
    main_frame = object()

    def __init__(self, status): self.status, self.listeners = status, []
    def wait_for_timeout(self, _ms): pass
    def on(self, _event, fn): self.listeners.append(fn)
    def remove_listener(self, _event, fn): self.listeners.remove(fn)

    def goto(self, _url, **_k):
        request = SimpleNamespace(is_navigation_request=lambda: True)
        for fn in self.listeners:
            fn(SimpleNamespace(request=request, frame=self.main_frame, status=self.status))
        raise RuntimeError("net::ERR_HTTP_RESPONSE_CODE_FAILURE")


@pytest.mark.parametrize("status", [404, 500])
def test_empty_error_page_is_not_a_throttle(status):
    page = _NavPage(status)
    with pytest.raises(RuntimeError, match="ERR_HTTP"):
        t._open(page, "https://www.linkedin.com/jobs/view/1/", lambda _m: None)
    assert page.listeners == []
    P.check()  # nothing was blocked


@pytest.mark.parametrize("status", [429, 999])
def test_empty_throttle_page_blocks(status):
    with pytest.raises(P.LinkedInStop, match=str(status)):
        t._open(_NavPage(status), "https://www.linkedin.com/jobs/view/1/", lambda _m: None)
    with pytest.raises(P.LinkedInStop):
        P.check()


def test_throttle_status_blocks():
    with pytest.raises(P.LinkedInStop, match="429"):
        P.stop_if_throttled(429)


def test_blocked_run_never_opens_a_browser(monkeypatch, tmp_path):
    P.block(3600, "LinkedIn restricted the account")
    state = tmp_path / "s.json"
    state.write_text("{}")
    monkeypatch.setattr(t, "_launch_browser",
                        lambda _pw: pytest.fail("must not open a browser"))
    r = t.run_linkedin_apply(keywords="x", state_path=str(state))
    assert "off limits until" in r["error"]


def test_run_stops_with_partial_results_when_budget_runs_out(monkeypatch, tmp_path):
    monkeypatch.setenv("LINKEDIN_DAILY_BUDGET", "3")  # login page + two lookups
    jobs = [_job(str(i)) for i in range(1, 6)]
    r, opened, _ = _fake_run(monkeypatch, tmp_path, jobs, {j["job_id"]: _EASY for j in jobs},
                             job_types="contract")
    assert opened == []
    assert "budget used up" in r["stopped_reason"] and "Stopped early" in r["summary"]
    assert r["jobs_found"] == 3  # the third job is where it ran out
    assert "error" not in r


def test_known_postings_are_not_looked_up_again(monkeypatch, tmp_path):
    jobs = [_job("1")]
    _fake_run(monkeypatch, tmp_path, jobs, {"1": _EASY}, job_types="contract")
    r, _, _ = _fake_run(monkeypatch, tmp_path, jobs, {"1": AssertionError("looked up twice")},
                        job_types="contract")
    assert r["warnings"] == []
    assert "Full-time" in r["skipped"][0]["reason"]


def test_irrelevant_titles_cost_no_lookup(monkeypatch, tmp_path):
    r, _, _ = _fake_run(monkeypatch, tmp_path, [_job("1")], {"1": AssertionError("looked up")},
                        job_types="contract", relevance_fn=lambda *_a: (False, "no"))
    assert r["filtered_count"] == 1 and r["warnings"] == []


def test_run_gives_up_after_forms_stop_opening(monkeypatch, tmp_path):
    jobs = [_job(str(i)) for i in range(1, 21)]
    r, opened, _ = _fake_run(monkeypatch, tmp_path, jobs, {}, max_applications=20,
                             outcome={"status": "failed", "reason": t._MODAL_NOT_OPEN})
    assert len(opened) == t.MAX_UNOPENED_FORMS
    assert "did not open" in r["stopped_reason"]


def test_a_job_that_errors_breaks_the_unopened_streak(monkeypatch, tmp_path):
    def outcome(n):
        if n == 5:
            raise RuntimeError("click failed in an opened form")
        return {"status": "failed", "reason": t._MODAL_NOT_OPEN}
    jobs = [_job(str(i)) for i in range(1, 21)]
    r, opened, _ = _fake_run(monkeypatch, tmp_path, jobs, {}, max_applications=20,
                             outcome=outcome)
    assert len(opened) == 10  # 4 unopened, the error, then a full streak of 5
    assert "did not open" in r["stopped_reason"]
