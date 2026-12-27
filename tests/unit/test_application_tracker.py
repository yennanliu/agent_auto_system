"""The applications read model (src/jobapply/tracker.py, issue #208 phase 1)."""

import json
from datetime import datetime

import pytest
from sqlmodel import Session, select

from src.automation import spec
from src.jobapply import tracker
from src.models import Application, Job, Run


def _job(title="Backend Engineer", company="Acme Ltd", **extra):
    return {"title": title, "company": company, "location": "Berlin",
            "url": f"https://x.test/{title}", **extra}


# ── pure: result → entries ───────────────────────────────────────────────────

def test_posting_key_folds_legal_suffix_case_and_punctuation():
    assert tracker.posting_key("Acme, Ltd.", "Senior  Backend-Engineer") == \
        tracker.posting_key("ACME", "senior backend engineer")


def test_posting_key_without_company_uses_the_fallback():
    a = tracker.posting_key("", "Build a site", "https://f.test/1")
    assert a != tracker.posting_key("", "Build a site", "https://f.test/2")


@pytest.mark.parametrize("item,list_name,expected", [
    ({"status": "applied"}, "applied", "applied"),
    ({"status": "submitted"}, "applied", "applied"),
    ({}, "applied", "applied"),
    ({"status": "prepared", "submitted": False}, "applied", "dry_run"),
    ({"status": "unconfirmed"}, "skipped", "pending"),
    ({"status": "failed", "reason": "boom"}, "skipped", "failed"),
    ({"status": "manual"}, "manual", "manual"),
    ({}, "external", "manual"),
    ({"status": "skipped", "unanswered": ["Visa?"]}, "skipped", "needs_answer"),
    ({}, "drafted", "drafted"),
])
def test_status_mapping(item, list_name, expected):
    [entry] = tracker.entries_from_result({list_name: [_job(**item)]})
    assert entry["status"] == expected


@pytest.mark.parametrize("item", [
    {"status": "skipped", "reason": "already applied (ledger)"},
    {"status": "skipped", "reason": "title does not match", "filtered": True},
])
def test_ordinary_skips_are_not_stored(item):
    assert tracker.entries_from_result({"skipped": [_job(**item)]}) == []


def test_dry_run_result_never_counts_as_applied():
    [entry] = tracker.entries_from_result({"dry_run": True, "applied": [_job(status="applied")]})
    assert entry["status"] == "dry_run"


def test_unanswered_questions_become_the_reason():
    [entry] = tracker.entries_from_result(
        {"skipped": [_job(status="skipped", unanswered=["Visa?", "Salary?"])]})
    assert entry["reason"] == "Visa?; Salary?"


def test_a_job_listed_twice_keeps_its_best_status():
    job = _job(status="pending")
    [entry] = tracker.entries_from_result({"pending": [job], "skipped": [job]})
    assert entry["status"] == "pending"


@pytest.mark.parametrize("result", [None, "text", {"applied": "nope"}, {"applied": [None, {"company": "x"}]}])
def test_malformed_results_yield_nothing(result):
    assert tracker.entries_from_result(result) == []


def test_ledger_entries_skip_live_claims_and_default_to_applied():
    entries = tracker.entries_from_ledger({
        "a": {"title": "Dev", "company": "Acme", "applied_at": "2026-12-01T10:00:00+00:00"},
        "b": {"title": "Ops", "company": "Acme", "status": "pending"},
        "c": {"title": "QA", "company": "Acme", "status": "claimed"},
        "d": "junk",
    })
    assert {e["title"]: e["status"] for e in entries} == {"Dev": "applied", "Ops": "pending"}
    assert next(e for e in entries if e["title"] == "Dev")["applied_at"] == datetime(2026, 12, 1, 10)


# ── upsert ───────────────────────────────────────────────────────────────────

def _rows(session):
    return session.exec(select(Application).order_by(Application.id)).all()


def test_upsert_inserts_then_only_moves_forward(db_session: Session):
    applied = tracker.entries_from_result({"applied": [_job()]})
    assert tracker.upsert(db_session, "ats_apply", applied) == 1
    later = tracker.entries_from_result({"skipped": [_job(status="failed", reason="boom")]})
    assert tracker.upsert(db_session, "ats_apply", later) == 0
    db_session.commit()
    [row] = _rows(db_session)
    assert (row.status, row.reason) == ("applied", "") and row.applied_at is not None


def test_upsert_upgrades_and_records_the_run(db_session: Session):
    tracker.upsert(db_session, "ats_apply",
                   tracker.entries_from_result({"skipped": [_job(status="skipped", unanswered=["Visa?"])]}))
    tracker.upsert(db_session, "ats_apply", tracker.entries_from_result({"applied": [_job()]}), run_id=None)
    db_session.commit()
    [row] = _rows(db_session)
    assert row.status == "applied" and row.reason == ""


def test_upsert_fills_what_a_ledger_import_did_not_know(db_session: Session):
    tracker.upsert(db_session, "ats_apply",
                   tracker.entries_from_ledger({"k": {"title": "Backend Engineer", "company": "Acme Ltd"}}))
    assert tracker.upsert(db_session, "ats_apply", tracker.entries_from_result({"applied": [_job()]}),
                          user_id=None) == 1
    db_session.commit()
    [row] = _rows(db_session)
    assert row.url == "https://x.test/Backend Engineer" and row.location == "Berlin"


def test_same_posting_on_two_channels_is_two_rows_flagged_cross_channel(db_session: Session):
    entries = tracker.entries_from_result({"applied": [_job()]})
    tracker.upsert(db_session, "linkedin_apply", entries)
    tracker.upsert(db_session, "ats_apply", entries)
    tracker.upsert(db_session, "ats_apply", tracker.entries_from_result({"applied": [_job(title="Other")]}))
    db_session.commit()
    assert len(_rows(db_session)) == 3
    assert tracker.cross_channel(db_session) == {entries[0]["posting_key"]}


def test_upsert_handles_more_keys_than_one_query_batch(db_session: Session):
    entries = tracker.entries_from_result({"applied": [_job(title=f"Role {i}") for i in range(1200)]})
    assert tracker.upsert(db_session, "tw104_apply", entries) == 1200
    assert tracker.upsert(db_session, "tw104_apply", entries) == 0


# ── hook + sync ──────────────────────────────────────────────────────────────

def _run(session, job_type, result, user_id=None):
    job = Job(name="j", job_type=job_type, payload="{}")
    session.add(job)
    session.commit()
    run = Run(job_id=job.id, status="success", result=json.dumps(result), user_id=user_id)
    session.add(run)
    session.commit()
    return run


def test_every_apply_spec_carries_the_hook():
    assert tracker.tracked_job_types() == {
        "tasker_apply", "tw104_apply", "linkedin_apply", "greenhouse_apply", "ats_apply",
        "seek_apply", "freelancer_bids", "proposal_drafts"}


def test_result_hook_records_the_run(test_engine, db_session, mocker):
    mocker.patch.object(tracker, "_engine", return_value=test_engine)
    result = {"applied": [_job()]}
    run = _run(db_session, "ats_apply", result)
    spec.run_result_hook("ats_apply", run.id, result)
    [row] = _rows(db_session)
    assert (row.channel, row.status, row.run_id) == ("ats_apply", "applied", run.id)


def test_result_hook_ignores_untracked_types_and_never_raises(test_engine, db_session, mocker):
    spec.run_result_hook("web_scraper", 1, {"applied": [_job()]})
    mocker.patch.object(tracker, "_engine", side_effect=RuntimeError("db down"))
    spec.run_result_hook("ats_apply", 1, {"applied": [_job()]})
    mocker.patch.object(tracker, "record_result", side_effect=RuntimeError("bug"))
    spec.run_result_hook("ats_apply", 1, {"applied": [_job()]})
    assert _rows(db_session) == []


def test_sync_replays_runs_then_ledgers_and_is_idempotent(db_session, tmp_path, monkeypatch):
    _run(db_session, "ats_apply", {"skipped": [_job(status="skipped", unanswered=["Visa?"])]})
    _run(db_session, "ats_apply", {"applied": [_job()]})
    _run(db_session, "web_scraper", {"applied": [_job(title="Not tracked")]})
    ledger = tmp_path / "tw104.json"
    ledger.write_text(json.dumps({"x": {"title": "工程師", "company": "某公司", "status": "applied"}}))
    for _channel, env, _default in tracker.LEDGERS:
        monkeypatch.setenv(env, str(tmp_path / "missing.json"))
    monkeypatch.setenv("TW104_LEDGER", str(ledger))

    counts = tracker.sync(db_session)
    assert counts == {"runs": 2, "from_runs": 2, "from_ledgers": 1}
    assert {(r.channel, r.title, r.status) for r in _rows(db_session)} == {
        ("ats_apply", "Backend Engineer", "applied"), ("tw104_apply", "工程師", "applied")}
    assert tracker.sync(db_session) == {"runs": 2, "from_runs": 0, "from_ledgers": 0}


# ── a ledger row and a run row for the same job ──────────────────────────────

def _one(company, title, url):
    return tracker.entries_from_result({"applied": [{"company": company, "title": title, "url": url}]})


@pytest.mark.parametrize("key,ref", [
    ("workday:acme.wd1/Search/Dev_R1", "Dev_R1"), ("appier/4869920", "4869920"), ("8yecp", "8yecp"),
])
def test_ledger_ref_is_the_job_id_inside_the_key(key, ref):
    assert tracker._ledger_ref(key) == ref


def test_ledger_row_without_company_joins_the_run_row_by_job_id(db_session):
    """Run first, ledger second (sync order)."""
    tracker.upsert(db_session, "tw104_apply", _one("某公司", "工程師", "https://www.104.com.tw/job/8yecp"))
    tracker.upsert(db_session, "tw104_apply",
                   tracker.entries_from_ledger({"8yecp": {"title": "工程師", "company": ""}}))
    db_session.commit()
    [row] = _rows(db_session)
    assert (row.company, row.ext_ref) == ("某公司", "8yecp")


def test_run_row_joins_an_earlier_ledger_row_and_adopts_the_real_key(db_session):
    """Ledger first, run second (the live hook after a sync)."""
    tracker.upsert(db_session, "tw104_apply",
                   tracker.entries_from_ledger({"8yecp": {"title": "工程師", "company": "", "status": "pending"}}))
    tracker.upsert(db_session, "tw104_apply", _one("某公司", "工程師", "https://www.104.com.tw/job/8yecp"))
    db_session.commit()
    [row] = _rows(db_session)
    assert (row.company, row.status) == ("某公司", "applied")
    assert row.posting_key == tracker.posting_key("某公司", "工程師")


def test_an_id_shared_by_two_urls_matches_neither(db_session):
    tracker.upsert(db_session, "ats_apply", _one("A", "Dev", "https://x.test/jobs/12345/a"))
    tracker.upsert(db_session, "ats_apply", _one("B", "Ops", "https://x.test/jobs/12345/b"))
    tracker.upsert(db_session, "ats_apply",
                   tracker.entries_from_ledger({"x:12345": {"title": "QA", "company": ""}}))
    db_session.commit()
    assert len(_rows(db_session)) == 3


def test_two_openings_of_one_role_stay_two_rows(db_session):
    result = {"applied": [_job(job_id="111", location="Berlin"), _job(job_id="222", location="Paris")]}
    assert tracker.upsert(db_session, "greenhouse_apply", tracker.entries_from_result(result)) == 2
    assert tracker.upsert(db_session, "greenhouse_apply", tracker.entries_from_result(result)) == 0
    tracker.upsert(db_session, "greenhouse_apply", tracker.entries_from_ledger({
        "acme/111": {"title": "Backend Engineer", "company": "Acme Ltd"},
        "acme/222": {"title": "Backend Engineer", "company": "Acme Ltd"}}))
    db_session.commit()
    assert sorted(r.ext_ref for r in _rows(db_session)) == ["111", "222"]


def test_shared_ledger_entry_joins_the_channel_that_applied(db_session, tmp_path, monkeypatch):
    """ats_apply's Greenhouse adapter writes the Greenhouse ledger."""
    _run(db_session, "ats_apply", {"applied": [_job(job_id="111")]})
    for _channel, env, _default in tracker.LEDGERS:
        monkeypatch.setenv(env, str(tmp_path / "missing.json"))
    (tmp_path / "gh.json").write_text(json.dumps({
        "acme/111": {"title": "Backend Engineer", "company": "Acme Ltd"},
        "acme/999": {"title": "Only In Ledger", "company": "Acme Ltd"}}))
    monkeypatch.setenv("GREENHOUSE_LEDGER", str(tmp_path / "gh.json"))
    tracker.sync(db_session)
    assert {(r.channel, r.title) for r in _rows(db_session)} == {
        ("ats_apply", "Backend Engineer"), ("greenhouse_apply", "Only In Ledger")}
    assert tracker.cross_channel(db_session) == set()


@pytest.mark.parametrize("channel,key,url", [
    ("tw104_apply", "8yecp", "https://www.104.com.tw/job/8yecp"),
    ("greenhouse_apply", "appier/4869920", "https://job-boards.greenhouse.io/appier/jobs/4869920"),
    ("greenhouse_apply", "not a key", ""),
    ("ats_apply", "lever:acme/abc", ""),
])
def test_ledger_entry_gets_a_url_where_the_key_spells_one(channel, key, url):
    [entry] = tracker.entries_from_ledger({key: {"title": "Dev", "company": "Acme"}}, channel)
    assert entry["url"] == url


def test_ledger_rows_are_dated_when_applied_not_when_imported(db_session):
    tracker.upsert(db_session, "tw104_apply", tracker.entries_from_ledger(
        {"8yecp": {"title": "Dev", "company": "Acme", "applied_at": "2026-11-01T08:00:00+00:00"}}))
    db_session.commit()
    [row] = _rows(db_session)
    assert row.updated_at == row.first_seen_at == row.applied_at == datetime(2026, 11, 1, 8)


def test_settle_turns_a_checked_pending_row_into_not_received_and_replay_keeps_it(db_session):
    """The site was asked and has no application: that finding must survive a
    rebuild that replays the run which saw "unconfirmed"."""
    from datetime import datetime, timedelta

    job = {"job_id": "8w445", "title": "Golang Developer", "company": "Acme",
           "url": "https://www.104.com.tw/job/8w445", "status": "unconfirmed"}
    ran_at = datetime(2026, 11, 25, 23, 55)
    tracker.upsert(db_session, "tw104_apply", tracker.entries_from_result({"skipped": [job]}),
                   seen_at=ran_at)
    db_session.commit()
    row = db_session.exec(select(Application)).one()
    assert row.status == "pending"

    assert tracker.settle(db_session, "tw104_apply", ["8w445", "nope"], "104 has no application") == 1
    db_session.commit()
    assert row.status == "not_received" and row.reason == "104 has no application"
    assert "not_received" not in tracker.ATTENTION

    # The old run replayed (sync): older than the check, so it changes nothing.
    tracker.upsert(db_session, "tw104_apply", tracker.entries_from_result({"skipped": [job]}),
                   seen_at=ran_at)
    db_session.commit()
    assert db_session.exec(select(Application)).one().status == "not_received"

    # A later run really applies: newer evidence moves the row on.
    done = {**job, "status": "submitted", "submitted": True}
    tracker.upsert(db_session, "tw104_apply", tracker.entries_from_result({"applied": [done]}),
                   seen_at=datetime.now() + timedelta(days=1))
    db_session.commit()
    assert db_session.exec(select(Application)).one().status == "applied"


def test_settle_never_touches_a_row_that_is_not_pending(db_session):
    job = {"job_id": "98knu", "title": "Dev", "company": "Acme", "status": "submitted",
           "submitted": True}
    tracker.upsert(db_session, "tw104_apply", tracker.entries_from_result({"applied": [job]}))
    db_session.commit()
    assert tracker.settle(db_session, "tw104_apply", ["98knu"], "x") == 0
    assert db_session.exec(select(Application)).one().status == "applied"
