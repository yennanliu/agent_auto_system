"""LinkedIn request budget, restriction detection and early stops (no browser)."""
import json
import time
from datetime import datetime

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


class _TextPage:
    """A page whose visible body is ``text``."""
    url = "https://www.linkedin.com/jobs/"

    def __init__(self, text): self.text = text

    def get_by_text(self, pattern):
        n = 1 if pattern.search(self.text) else 0
        item = type("E", (), {"is_visible": lambda _s: True})()
        return type("L", (), {"count": lambda _s: n, "nth": lambda _s, _i: item})()

    def locator(self, _sel):
        text = self.text
        return type("B", (), {"inner_text": lambda _s, **_k: text})()


def test_requests_share_one_rate():
    waits: list[float] = []
    for _ in range(3):
        P.spend(sleep=waits.append)
    # slots 0, >=6 and >=12 seconds out
    assert sum(waits) >= 6 + 12 - 1


def test_daily_budget_stops_and_frees_after_24h(monkeypatch):
    monkeypatch.setenv("LINKEDIN_DAILY_BUDGET", "2")
    P.spend(sleep=_no_sleep)
    P.spend(sleep=_no_sleep)
    with pytest.raises(P.LinkedInStop, match="budget used up"):
        P.spend(sleep=_no_sleep)
    assert len(_state()["spent"]) == 2  # a refused request is not counted
    data = _state()
    data["spent"] = [time.time() - P.WINDOW_SECS - 1] * 2
    with open(P.state_path(), "w", encoding="utf-8") as f:
        json.dump(data, f)
    P.spend(sleep=_no_sleep)


def test_restriction_end_is_read_from_the_notice():
    end = datetime(2026, 12, 23, 22, 27).timestamp()
    assert P.restriction_secs(NOTICE, now=end - 5 * 3600) == 5 * 3600
    # an end already past falls back to the stated length, then to a day
    assert P.restriction_secs(NOTICE, now=end + 60) == 8 * 3600
    assert P.restriction_secs("restricted") == P.RESTRICTED_FALLBACK_SECS


def test_restriction_notice_blocks_every_run_past_its_end():
    with pytest.raises(P.LinkedInStop, match="restricted the account"):
        P.stop_if_restricted(_TextPage("Your account has been temporarily restricted for 8 hours"))
    left = _state()["blocked_until"] - time.time()
    assert left == pytest.approx((8 + 12) * 3600, abs=5)
    P.block(60, "shorter")  # never shortens
    assert _state()["blocked_until"] - time.time() == pytest.approx(left, abs=5)
    with pytest.raises(P.LinkedInStop):
        P.spend(sleep=_no_sleep)


def test_ordinary_pages_are_not_restrictions():
    P.stop_if_restricted(_TextPage("Restricted stock units. Build account access tooling."))
    P.stop_if_restricted(object())  # unreadable page
    P.stop_if_throttled(200)
    P.stop_if_throttled(None)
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
