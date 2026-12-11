"""scripts/ats_live_smoke.py: a throttle / bot wall is "blocked", not drift.
The live run is replaced by canned run_ats_apply results; nothing goes online."""
import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ats_live_smoke.py"
_spec = importlib.util.spec_from_file_location("ats_live_smoke", _PATH)
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)

WORKABLE_429 = ("workable:huggingface: could not list jobs (Client error '429 Too Many Requests' "
                "for url 'https://apply.workable.com/api/v3/accounts/huggingface/jobs'")
JOBSTREET_403 = ("jobstreet_sg: source unavailable (Client error '403 Forbidden' for url "
                 "'https://sg.jobstreet.com/api/jobsearch/v5/search?siteKey=SG-Main')")
GREENHOUSE_500 = ("greenhouse:acme: could not list jobs (Server error '500 Internal Server Error' "
                  "for url 'https://boards-api.greenhouse.io/v1/boards/acme/jobs'")


@pytest.fixture
def run(mocker, tmp_path):
    def _run(result, board="", source=""):
        mocker.patch.object(smoke.ats, "run_ats_apply", return_value=result)
        return smoke.check_board(board, tmp_path, 5, source=source)
    return _run


@pytest.mark.parametrize("message, throttled", [
    (WORKABLE_429, True), (JOBSTREET_403, True), (GREENHOUSE_500, False),
    ("resolver: workable throttled us (HTTP 429)", True),
    ("Client error '404 Not Found' for url 'x'", False),
    ("the source returned no jobs and no leads", False),
])
def test_throttle_statuses_are_the_canaries_transient_ones(message, throttled):
    assert smoke._throttled(message) is throttled


def test_a_throttled_board_is_blocked_not_failed(run):
    assert run({"warnings": [WORKABLE_429]}, board="workable:huggingface")[0] == "blocked"


def test_a_bot_walled_source_is_blocked(run):
    assert run({"warnings": [JOBSTREET_403]}, source="jobstreet_sg")[0] == "blocked"


def test_hn_routing_to_a_throttled_board_is_blocked(run):
    out = {"warnings": [WORKABLE_429, WORKABLE_429.replace("huggingface", "polaron")],
           "total_listed": 0, "manual": [{"title": "x"}]}
    assert run(out, source="hn")[0] == "blocked"


def test_any_real_failure_among_throttles_is_still_failed(run):
    outcome, detail = run({"warnings": [WORKABLE_429, GREENHOUSE_500]}, board="greenhouse:acme")
    assert outcome == "FAILED" and "500" in detail


def test_a_throttled_listing_does_not_hide_a_failed_form(run):
    # One routed board throttles its listing, another board's form fails to load.
    out = {"warnings": [WORKABLE_429], "total_listed": 3,
           "skipped": [{"job_id": "gh-1", "status": "failed", "reason": "form definition: HTTP 500"}]}
    outcome, detail = run(out, source="hn")
    assert outcome == "FAILED" and "gh-1" in detail


def test_a_real_failure_after_three_throttles_is_still_failed(run):
    throttled = [{"job_id": f"w-{i}", "status": "failed", "reason": "HTTP 429"} for i in range(3)]
    real = {"job_id": "gh-9", "status": "failed", "reason": "form definition: HTTP 500"}
    outcome, detail = run({"total_listed": 4, "skipped": throttled + [real]}, board="greenhouse:acme")
    assert outcome == "FAILED" and detail.endswith("(+1 more)")


def test_unrelated_warnings_do_not_hide_or_cause_a_failure(run):
    # A resolver throttle warning next to a healthy source: still ok.
    out = {"warnings": ["resolver: workable throttled us (HTTP 429); skipped workable"],
           "total_listed": 0, "manual": [{"title": "x"}]}
    assert run(out, source="himalayas") == ("ok", "1 lead(s) listed for manual apply")


def test_strict_mode_fails_the_exit_code_on_blocked(mocker, monkeypatch):
    mocker.patch.object(smoke, "check_board", return_value=("blocked", WORKABLE_429))
    monkeypatch.setattr("sys.argv", ["ats_live_smoke.py", "--boards", "workable:huggingface", "--sources", ""])
    assert smoke.main() == 0
    monkeypatch.setattr("sys.argv", ["ats_live_smoke.py", "--boards", "workable:huggingface", "--sources", "",
                                     "--strict"])
    assert smoke.main() == 1
