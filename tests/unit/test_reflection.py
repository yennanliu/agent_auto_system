"""Run reflections: what is written, where, and that it never breaks a run. No network."""
import json
import os
from datetime import datetime

import httpx
import pytest

from src.automation import reflection as rf

NOW = datetime.fromisoformat("2026-12-27T09:30:00+08:00")
RESULT = {
    "summary": "12 matching job(s) scanned on 5 board(s), 8 submitted & confirmed, 4 skipped.",
    "dry_run": False, "applied": [{}] * 8, "manual": [], "warnings": [],
    "skipped": [{"unanswered": ["Rate your Go?", "Why us?"]}, {"unanswered": ["Rate your Go?"]}, {"reason": "ledger"}],
    "llm_answered_count": 7, "llm_sensitive_count": 1, "llm_declined_count": 6,
    "llm_answered": [{"answer": "SECRET-ANSWER", "evidence": "from the résumé"}],
}
METRICS = {"llm_model": "gemini/gemini-2.5-flash", "tokens_in": 179037, "tokens_out": 6317, "cost_usd": 0.0153,
           "duration_secs": 412.5, "retry_count": 0, "eval_score": 100.0}


def _entry(status="success", result=None, **kw):
    return rf.make_entry(job_type="ats_apply", run_id=1303, status=status,
                         result=RESULT if result is None else result, job_name="careers pages", metrics=METRICS,
                         now=NOW, **kw)


def test_entry_holds_counts_gaps_and_decisions_but_no_answers():
    entry = _entry()
    text = rf.comment(entry)
    assert entry["result"] == rf.DONE and not rf.needs_review(entry)
    assert text.startswith("## 09:30 ats_apply（careers pages）：完成")
    assert "來源：agent_auto_system runner，run #1303" in text
    assert "結果筆數：applied 8、manual 0、skipped 3" in text and "真實送出" in text
    assert "模型 gemini/gemini-2.5-flash、輸入 tokens 179037" in text
    assert "必填題答不出來（2 個職缺）：Rate your Go?" in text and "（1 個職缺）：Why us?" in text
    assert "LLM 代答了 7 題，其中敏感題 1 題" in text and "沒有作答的題目：6 題" in text
    assert "SECRET-ANSWER" not in text and "résumé" not in text        # answers and evidence are never written
    assert list(entry["items"]) == ["fact", "gap", "decision"]         # empty sections are left out


@pytest.mark.parametrize("status,result,outcome,review", [
    ("success", {"summary": "ok"}, rf.DONE, False),
    ("success", {"warnings": ["lever:x: could not list jobs"]}, rf.PARTIAL, True),
    ("failed", {"error": "Timeout 30000ms exceeded"}, rf.FAILED, True),
    ("failed", None, rf.FAILED, True),
])
def test_outcome_and_needs_review(status, result, outcome, review):
    entry = _entry(status, result)
    assert entry["result"] == outcome and rf.needs_review(entry) is review


def test_unconfirmed_submits_make_a_run_partial():
    # Run #1324: 44 submits never confirmed, reported as "完成".
    jobs = [{"status": "unconfirmed"}, {"status": "needs_verification"}, {"status": "skipped"}]
    for result in ({"unconfirmed_count": 2, "skipped": jobs}, {"skipped": jobs}):   # greenhouse_apply has no count
        entry = _entry(result={**result, "warnings": ["w"] * 9})
        assert entry["result"] == rf.PARTIAL and rf.needs_review(entry)
        assert entry["items"]["pitfall"][0] == "送出後沒有看到確認：2 筆（雇主可能已收到，要人工確認）"
    assert _entry(result={"unconfirmed_count": 0, "skipped": [{"status": "skipped"}]})["result"] == rf.DONE


def test_lines_are_cut_emails_masked_and_secrets_refused():
    entry = _entry("failed", {"error": "x" * 900 + " mail a.b@example.com", "warnings": ["write to me@x.io " + "y" * 400]})
    lines = [x for found in entry["items"].values() for x in found]
    assert all(len(x) <= rf.LIMIT for x in lines) and "me@x.io" not in " ".join(lines) and "<email>" in " ".join(lines)
    assert rf.check(entry) is None
    assert rf.check(_entry("failed", {"error": "401 for token=abcdef123456"}))
    assert rf.check(_entry("failed", {"error": "bad key ghp_" + "a" * 30}))


def test_off_unless_a_repo_is_configured(monkeypatch):
    monkeypatch.delenv("REFLECT_REPO", raising=False)
    assert rf.config() is None and rf.record_run(1, "ats_apply", "success", {}) is None
    monkeypatch.setenv("REFLECT_REPO", "not a repo")
    assert rf.config() is None


def test_the_test_suite_never_sees_the_developers_env_file(tmp_path):
    # A real .env's REFLECT_REPO once made executor tests post to the real repo.
    import crewai  # noqa: F401 — loads .env on import
    from dotenv import load_dotenv

    assert rf.config() is None
    env = tmp_path / ".env"
    env.write_text("AAS_TEST_LEAK=1\n")
    assert load_dotenv(env) is False and "AAS_TEST_LEAK" not in os.environ


class _GitHub:
    """A fake of the few GitHub endpoints used; ``calls`` lists every write."""

    def __init__(self, private=True, issues=()):
        self.private, self.issues, self.calls, self.comments = private, list(issues), [], []

    def __call__(self, req):
        path, body = req.url.path, json.loads(req.content or b"{}")
        if req.method != "GET":
            self.calls.append((req.method, path, body))
        if path == "/repos/o/r":
            return httpx.Response(200, json={"private": self.private})
        if path == "/repos/o/r/labels":
            return httpx.Response(201, json={})
        if path == "/repos/o/r/issues" and req.method == "GET":
            return httpx.Response(200, json=self.issues)
        if path == "/repos/o/r/issues":
            issue = {"number": 100 + len(self.issues), "title": body["title"], "state": "open",
                     "labels": [{"name": n} for n in body["labels"]]}
            self.issues.append(issue)
            return httpx.Response(201, json=issue)
        if path.endswith("/comments"):
            self.comments.append(body["body"])
            return httpx.Response(201, json={"html_url": f"https://github.com/o/r/issues/1#c{len(self.comments)}"})
        if path.endswith("/labels"):
            return httpx.Response(200, json=[])
        number = int(path.rsplit("/", 1)[1])
        issue = next(i for i in self.issues if i["number"] == number)
        if req.method == "PATCH":
            issue["state"] = body["state"]
        return httpx.Response(200, json=issue)


def _post(gh, tmp_path, entry):
    cfg = {"repo": "o/r", "account": "", "scope": "all", "state": tmp_path / "reflect.json"}
    client = httpx.Client(base_url=rf.API, transport=httpx.MockTransport(gh))
    return rf.post(cfg, entry, client)


def _issue(number, day, state="open", review=False):
    return {"number": number, "title": rf.title(day), "state": state,
            "labels": [{"name": rf.LABEL}] + ([{"name": rf.REVIEW}] if review else [])}


def test_a_public_repo_is_refused_before_anything_is_written(tmp_path):
    gh = _GitHub(private=False)
    with pytest.raises(RuntimeError, match="public"):
        _post(gh, tmp_path, _entry())
    assert gh.calls == []


def test_first_run_of_the_day_opens_the_issue_and_closes_clean_earlier_days(tmp_path):
    gh = _GitHub(issues=[_issue(7, "2026-12-26"), _issue(6, "2026-12-25", review=True)])
    url = _post(gh, tmp_path, _entry())
    assert url.endswith("#c1") and gh.comments[0].startswith("## 09:30 ats_apply")
    opened = next(i for i in gh.issues if i["title"] == "運作回顧 2026-12-27")
    assert [x["name"] for x in opened["labels"]] == [rf.LABEL]            # a clean run: no needs-review
    assert gh.issues[0]["state"] == "closed" and gh.issues[1]["state"] == "open"   # the flagged day waits for a person
    # The second run of the day comments on the same issue, even if the list hasn't caught up.
    gh.issues = [i for i in gh.issues if i["number"] != opened["number"]]
    listed = list(gh.issues)
    gh.issues.append(opened)
    real = gh.__call__

    def lagging(req):
        if req.url.path == "/repos/o/r/issues" and req.method == "GET":
            return httpx.Response(200, json=listed)
        return real(req)
    _post(lagging, tmp_path, _entry())
    assert sum(1 for c in gh.calls if c[0] == "POST" and c[1] == "/repos/o/r/issues") == 1


def test_a_problem_flags_the_day_and_reopens_it_if_closed(tmp_path):
    gh = _GitHub(issues=[_issue(9, "2026-12-27", state="closed")])
    _post(gh, tmp_path, _entry("failed", {"error": "boom"}))
    assert gh.issues[0]["state"] == "open"
    assert ("POST", "/repos/o/r/issues/9/labels", {"labels": [rf.REVIEW]}) in gh.calls
    assert "### 事件與錯誤（1）" in gh.comments[0] and "錯誤：boom" in gh.comments[0]


def test_record_run_never_raises_and_respects_scope(monkeypatch, mocker):
    monkeypatch.setenv("REFLECT_REPO", "o/r")
    mocker.patch.object(rf, "_job_name", return_value="")
    post = mocker.patch.object(rf, "post", side_effect=RuntimeError("GitHub down"))
    assert rf.record_run(1, "ats_apply", "success", {"summary": "ok"}) is None and post.call_count == 1
    mocker.patch.object(rf, "make_entry", side_effect=ValueError("bug"))
    assert rf.record_run(1, "ats_apply", "success", {}) is None
    mocker.stopall()
    mocker.patch.object(rf, "_job_name", return_value="")
    monkeypatch.setenv("REFLECT_SCOPE", "problems")
    post = mocker.patch.object(rf, "post", return_value="url")
    assert rf.record_run(1, "ats_apply", "success", {"summary": "ok"}) is None and post.call_count == 0
    assert rf.record_run(2, "ats_apply", "failed", {"error": "x"}) == "url"
