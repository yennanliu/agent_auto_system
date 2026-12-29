"""GET /api/applications + POST /api/applications/sync (issue #208)."""

import pytest
from sqlmodel import Session, select

from src.jobapply import tracker
from src.models import Application, User


def _seed(session: Session, channel: str, title: str, status: str, user_id=None, company="Acme"):
    entry = {"posting_key": tracker.posting_key(company, title), "company": company, "title": title,
             "location": "", "url": "", "ext_ref": "", "status": status, "reason": "", "applied_at": None}
    tracker.upsert(session, channel, [entry], user_id=user_id)
    session.commit()


@pytest.fixture
def seeded(db_session):
    _seed(db_session, "ats_apply", "Backend Engineer", "applied")
    _seed(db_session, "linkedin_apply", "Backend Engineer", "manual")
    _seed(db_session, "ats_apply", "Data Engineer", "needs_answer", company="Globex")
    _seed(db_session, "tw104_apply", "後端工程師", "applied", company="某公司")


async def test_requires_login(anon_client):
    assert (await anon_client.get("/api/applications")).status_code == 401


async def test_lists_with_counts_and_cross_channel_flag(client, seeded):
    body = (await client.get("/api/applications")).json()
    assert body["total"] == 4
    assert body["counts"]["applied"] == 2 and body["counts"]["manual"] == 1
    assert body["attention"] == 2
    assert body["channels"] == ["ats_apply", "linkedin_apply", "tw104_apply"]
    flags = {(i["channel"], i["title"]): i["cross_channel"] for i in body["items"]}
    assert flags[("ats_apply", "Backend Engineer")] and flags[("linkedin_apply", "Backend Engineer")]
    assert not flags[("ats_apply", "Data Engineer")]
    assert "posting_key" not in body["items"][0]


@pytest.mark.parametrize("query,titles", [
    ("status=applied", {"Backend Engineer", "後端工程師"}),
    ("status=attention", {"Backend Engineer", "Data Engineer"}),
    ("channel=ats_apply", {"Backend Engineer", "Data Engineer"}),
    ("q=globex", {"Data Engineer"}),
    ("q=後端", {"後端工程師"}),
    ("channel=ats_apply&status=applied", {"Backend Engineer"}),
])
async def test_filters(client, seeded, query, titles):
    body = (await client.get(f"/api/applications?{query}")).json()
    assert {i["title"] for i in body["items"]} == titles and body["total"] == len(body["items"])


async def test_status_counts_ignore_the_status_filter(client, seeded):
    body = (await client.get("/api/applications?status=applied&channel=ats_apply")).json()
    assert body["counts"]["needs_answer"] == 1 and body["counts"]["manual"] == 0


async def test_pagination(client, seeded):
    body = (await client.get("/api/applications?limit=1&offset=1")).json()
    assert len(body["items"]) == 1 and body["total"] == 4


async def test_non_admin_sees_only_their_own_rows(client, db_session, seeded):
    admin = db_session.exec(select(User)).first()
    _seed(db_session, "seek_apply", "Mine", "applied", user_id=admin.id)
    admin.is_admin = False
    db_session.add(admin)
    db_session.commit()
    body = (await client.get("/api/applications")).json()
    assert [i["title"] for i in body["items"]] == ["Mine"] and body["channels"] == ["seek_apply"]
    assert (await client.post("/api/applications/sync")).status_code == 403


async def test_sync_is_admin_and_rebuilds(client, db_session, tmp_path, monkeypatch):
    for _channel, env, _default in tracker.LEDGERS:
        monkeypatch.setenv(env, str(tmp_path / "missing.json"))
    (tmp_path / "ats.json").write_text('{"k": {"title": "Dev", "company": "Acme"}}')
    monkeypatch.setenv("ATS_LEDGER", str(tmp_path / "ats.json"))
    resp = await client.post("/api/applications/sync")
    assert resp.status_code == 200 and resp.json()["from_ledgers"] == 1
    assert db_session.exec(select(Application)).one().title == "Dev"
