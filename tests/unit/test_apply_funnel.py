"""The bookkeeping shared by every signed-in apply site's run loop."""
import importlib

import pytest

from src.jobapply.core import sites
from src.jobapply.core.funnel import Tally, clamp


def test_clamp_keeps_a_limit_between_one_and_the_top():
    assert clamp("7", 100) == 7
    assert clamp(0, 100) == 1 and clamp(-3, 100) == 1
    assert clamp(5000, 100) == 100


def test_skip_records_the_reason_and_logs_the_short_note():
    logs: list[str] = []
    tally = Tally(logs.append)
    job = {"job_id": "a1"}
    tally.skip(job, "a1", "already applied (ledger)", note="already applied", extra=1)
    assert tally.skipped == [{"job_id": "a1", "status": "skipped",
                              "reason": "already applied (ledger)", "extra": 1}]
    assert logs == ["↷ a1: already applied — next"]
    assert tally.applied == []


def test_failed_keeps_the_run_going_with_the_exception_on_record():
    logs: list[str] = []
    tally = Tally(logs.append)
    tally.failed({"job_id": "a1"}, "a1", ValueError("boom"))
    assert tally.skipped[0]["status"] == "failed"
    assert tally.skipped[0]["reason"] == "ValueError: boom"
    assert logs == ["✗ a1: ValueError: boom"]


def test_relevance_gate_records_a_rejection_with_its_reason():
    tally = Tally()
    assert tally.relevant(lambda _t, _m: (True, ""), {"job_id": "a"}, "a", "Engineer", "") is True
    assert tally.relevant(lambda _t, _m: (False, "sales role"), {"job_id": "b"}, "b", "Sales", "") is False
    assert tally.relevant(lambda _t, _m: (False, ""), {"job_id": "c"}, "c", "Sales", "") is False
    assert tally.filtered == 2
    assert [j["reason"] for j in tally.skipped] == ["filtered out: sales role",
                                                    "filtered out by task_filter"]
    assert all(j["filtered"] is True and j["status"] == "skipped" for j in tally.skipped)


def test_relevance_gate_fails_open_when_the_judge_raises():
    logs: list[str] = []
    tally = Tally(logs.append)

    def judge(_title, _meta):
        raise RuntimeError("LLM down")
    assert tally.relevant(judge, {"job_id": "a"}, "a", "Engineer", "") is True
    assert tally.skipped == [] and tally.filtered == 0
    assert "keeping (fail-open)" in logs[0]


def test_relevance_gate_calls_the_judge_through_the_sites_wrapper():
    seen: list[tuple] = []

    def call(fn, *args):
        seen.append(args)
        return fn(*args)
    tally = Tally(call=call)
    assert tally.relevant(lambda _t, _m: (True, ""), {}, "a", "Engineer", "Company: Acme")
    assert seen == [("Engineer", "Company: Acme")]


@pytest.mark.parametrize("status,counts", [("prepared", True), ("submitted", True),
                                           ("unconfirmed", False), ("failed", False),
                                           ("skipped", False)])
def test_record_files_an_attempt_by_its_status(status, counts):
    tally = Tally()
    assert tally.record({"status": status}) is counts
    assert len(tally.applied) == int(counts) and len(tally.skipped) == int(not counts)


def test_counts_and_summary_wording():
    tally = Tally(dry_run=False)
    tally.record({"status": "submitted", "submitted": True})
    tally.record({"status": "prepared", "submitted": False})
    tally.record({"status": "unconfirmed"})
    assert tally.counts() == {"applied_count": 2, "submitted_count": 1,
                              "skipped_count": 1, "filtered_count": 0}
    assert tally.verb == "submitted & confirmed" and tally.filtered_note() == "."
    assert Tally(dry_run=True).verb == "prepared (dry-run)"
    tally.relevant(lambda _t, _m: (False, ""), {}, "x", "t", "")
    assert tally.filtered_note() == " (1 filtered by task_filter)."


@pytest.mark.parametrize("site", [s for s in sites.SITES if s.kind == "session"],
                         ids=lambda s: s.job_type)
def test_every_signed_in_site_keeps_its_books_in_one_tally(site):
    """A new signed-in site must not grow its own copy of the bookkeeping."""
    module = importlib.import_module(site.run.split(":")[0])
    assert getattr(module, "Tally", None) is Tally
