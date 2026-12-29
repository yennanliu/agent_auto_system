"""GET /api/resume-reports…: the Résumés page's data, diff and TXT/PDF files."""
import json

import pytest

from src.models import Job, Run, User

BASE = "ANN LEE\nann@example.com\n- Built the billing service in Java for 40 teams"
NEW = "ANN LEE\nann@example.com\n- Built the billing service in Java and Go for 40 teams"


def _run(session, user_id=None, job_type="resume_tailor", **entry):
    job = Job(name="Resume Tailor", job_type=job_type, payload="{}", created_by=user_id)
    session.add(job)
    session.commit()
    result = {"summary": "1 job(s)", "warnings": [], "resumes": [{"name": "a.txt", "text": BASE}],
              "jobs": [{"index": 0, "title": "Dev", "status": "tailored", "variant": "a.txt",
                        "tailored": NEW, "jd": "JD", **entry}]}
    run = Run(job_id=job.id, user_id=user_id, status="success", result=json.dumps(result))
    session.add(run)
    session.commit()
    return run.id


async def test_requires_login(anon_client):
    assert (await anon_client.get("/api/resume-reports")).status_code == 401


async def test_list_and_report_with_diff(client, db_session):
    rid = _run(db_session)
    _run(db_session, job_type="web_scraper")
    listed = (await client.get("/api/resume-reports")).json()
    assert [r["id"] for r in listed] == [rid] and "jobs" not in listed[0]
    body = (await client.get(f"/api/resume-reports/{rid}")).json()
    assert [ln["op"] for ln in body["jobs"][0]["diff"]["lines"]] == ["same", "same", "changed"]


async def test_other_run_types_and_missing_runs_are_404(client, db_session):
    other = _run(db_session, job_type="web_scraper")
    assert (await client.get(f"/api/resume-reports/{other}")).status_code == 404
    assert (await client.get("/api/resume-reports/99999")).status_code == 404


async def test_a_run_without_a_result_opens_empty(client, db_session):
    rid = _run(db_session)
    run = db_session.get(Run, rid)
    run.result, run.status = None, "running"
    db_session.add(run)
    db_session.commit()
    body = (await client.get(f"/api/resume-reports/{rid}")).json()
    assert body["jobs"] == [] and body["status"] == "running"


async def test_non_admins_see_only_their_own(client, db_session, seed_admin):
    from src.auth import hash_password
    mine_user = User(username="bob", password_hash=hash_password("password123"), is_admin=False)
    db_session.add(mine_user)
    db_session.commit()
    mine, other = _run(db_session, user_id=mine_user.id), _run(db_session)
    await client.post("/api/auth/login", json={"username": "bob", "password": "password123"})
    assert [r["id"] for r in (await client.get("/api/resume-reports")).json()] == [mine]
    for path in ("", "/jobs/0/resume.pdf", "/jobs/0/resume.txt"):
        assert (await client.get(f"/api/resume-reports/{other}{path}")).status_code == 404


async def test_files_only_for_a_resume_that_passed_the_fact_check(client, db_session, mocker):
    mocker.patch("src.jobapply.tools.resume_report.resume_pdf", return_value=b"%PDF-1.4")
    ok = await client.get(f"/api/resume-reports/{_run(db_session)}/jobs/0/resume.pdf")
    assert ok.content == b"%PDF-1.4" and "ANN_LEE_Resume.pdf" in ok.headers["content-disposition"]
    run_id = _run(db_session)
    txt = await client.get(f"/api/resume-reports/{run_id}/jobs/0/resume.txt")
    report = (await client.get(f"/api/resume-reports/{run_id}")).json()
    assert txt.text == report["jobs"][0]["tailored"]
    assert "ANN_LEE_Resume.txt" in txt.headers["content-disposition"]
    assert (await client.get(f"/api/resume-reports/{run_id}/jobs/0/resume.exe")).status_code == 422
    unsafe = _run(db_session, status="needs_review")
    for fmt in ("txt", "pdf"):
        assert (await client.get(f"/api/resume-reports/{unsafe}/jobs/0/resume.{fmt}")).status_code == 409
        assert (await client.get(f"/api/resume-reports/{unsafe}/jobs/7/resume.{fmt}")).status_code == 404


@pytest.mark.parametrize("admin", [True, False])
def test_only_an_admins_run_is_trusted_with_any_path(db_session, test_engine, mocker, admin):
    from src.jobapply.flows.resume_tailor_flow import _owner_is_trusted
    mocker.patch("src.database.get_engine", return_value=test_engine)
    user = User(username="u", password_hash="x", is_admin=admin)
    db_session.add(user)
    db_session.commit()
    assert _owner_is_trusted(_run(db_session, user_id=user.id)) is admin
    assert _owner_is_trusted(_run(db_session)) is False      # a run nobody owns
