"""The v1 safe-mode guard for API-token requests (src/side_effects.py)."""

import pytest

from src import rate_limit
from src.side_effects import NOT_AVAILABLE, SAFE_MODE_REQUIRED, decide, is_safe_mode


@pytest.mark.parametrize("job_type,payload,code", [
    ("hacker_news_digest", {}, None),
    ("email_collect", {"smtp_check": True}, None),
    ("greenhouse_apply", {"dry_run": True}, None),
    ("seek_apply", {"dry_run": True, "keywords": "x"}, None),
    ("freelancer_bids", {"submit_bids": False}, None),
    ("greenhouse_apply", {}, SAFE_MODE_REQUIRED),            # default doesn't count
    ("greenhouse_apply", {"dry_run": False}, SAFE_MODE_REQUIRED),
    ("greenhouse_apply", {"dry_run": "true"}, SAFE_MODE_REQUIRED),  # type matters
    ("greenhouse_apply", {"dry_run": 1}, SAFE_MODE_REQUIRED),
    ("seek_apply", {"dry_run": False}, SAFE_MODE_REQUIRED),
    ("freelancer_bids", {"submit_bids": True}, SAFE_MODE_REQUIRED),
    ("freelancer_bids", {}, SAFE_MODE_REQUIRED),
    # A Workday dry run still creates employer accounts when this is on.
    ("ats_apply", {"dry_run": True, "create_workday_accounts": False}, None),
    ("ats_apply", {"dry_run": True, "create_workday_accounts": True}, SAFE_MODE_REQUIRED),
    ("ats_apply", {"dry_run": True}, SAFE_MODE_REQUIRED),
    ("email_sender", {"to": "a@b.c"}, NOT_AVAILABLE),
    ("google_form_fill", {}, NOT_AVAILABLE),
    ("greenhouse_apply", "not a dict", SAFE_MODE_REQUIRED),
    ("no_such_type", {}, None),
])
def test_decision_table(job_type, payload, code):
    d = decide(job_type, payload)
    assert d.allowed is (code is None)
    assert d.code == (code or "")


def test_pipeline_checks_every_step():
    ok = {"steps": [{"job_type": "hacker_news_digest", "payload": {}},
                    {"job_type": "greenhouse_apply", "payload": {"dry_run": True}}]}
    assert decide("pipeline", ok).allowed
    bad = {"steps": [{"job_type": "hacker_news_digest", "payload": {}},
                     {"job_type": "linkedin_apply", "payload": {"dry_run": False}}]}
    d = decide("pipeline", bad)
    assert not d.allowed and d.code == SAFE_MODE_REQUIRED and "step 2" in d.reason
    nested = {"steps": [{"job_type": "pipeline", "payload": {
        "steps": [{"job_type": "email_sender", "payload": {}}]}}]}
    assert decide("pipeline", nested).code == NOT_AVAILABLE
    templated = {"steps": [{"job_type": "tasker_apply",
                            "payload": {"dry_run": "{{steps.0.result.x}}"}}]}
    assert decide("pipeline", templated).code == SAFE_MODE_REQUIRED


def test_is_safe_mode():
    assert is_safe_mode("greenhouse_apply", {"dry_run": True})
    assert not is_safe_mode("greenhouse_apply", {"dry_run": False})
    assert not is_safe_mode("hacker_news_digest", {})
    assert not is_safe_mode("email_sender", {})


def test_rate_limit_window(monkeypatch):
    rate_limit.reset()
    monkeypatch.setenv("API_RUN_RATE_LIMIT", "2/m")
    assert rate_limit.check(1, now=0) is None
    assert rate_limit.check(1, now=1) is None
    assert rate_limit.check(1, now=2) == pytest.approx(58)
    assert rate_limit.check(2, now=2) is None          # per token
    assert rate_limit.check(1, now=61) is None          # window slid
    rate_limit.reset()


def test_rate_limit_bad_config_falls_back(monkeypatch):
    rate_limit.reset()
    monkeypatch.setenv("API_RUN_RATE_LIMIT", "lots")
    assert rate_limit._limit() == (30, 3600)
    monkeypatch.setenv("API_RUN_RATE_LIMIT", "0/h")
    assert rate_limit.check(9, now=0) is not None
    rate_limit.reset()


def test_rate_limit_retry_after_rounds_up(monkeypatch):
    """Retry-After is whole seconds: truncating 58.5 to 58 would send the client
    back half a second too early, into another 429."""
    rate_limit.reset()
    monkeypatch.setenv("API_RUN_RATE_LIMIT", "1/m")
    assert rate_limit.check(3, now=0.5) is None
    assert rate_limit.check(3, now=2) == 59
    rate_limit.reset()
