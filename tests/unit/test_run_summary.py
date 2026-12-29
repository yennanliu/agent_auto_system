"""Bounded run summaries for API / MCP callers (src/run_summary.py)."""

import json

from src.models import Job, Run
from src.run_summary import SUMMARY_MAX_BYTES, _size, summarize, summarize_result


def _run(result, *, log=None, **kw):
    return Run(id=7, job_id=3, status=kw.pop("status", "success"), result=json.dumps(result),
               log=json.dumps(log or []), **kw)


def _job(job_type="email_collect"):
    return Job(id=3, name="j", job_type=job_type, payload="{}")


def test_large_result_stays_under_budget():
    leads = [{"name": f"Biz {i}", "email": f"a{i}@x.com", "notes": "n" * 2000} for i in range(5000)]
    log = [{"ts": "t", "msg": "m" * 500} for _ in range(200)]
    out = summarize(_run({"leads": leads, "discovered_count": 5000}, log=log), _job(),
                    log_tail=100, items=50)
    assert _size(out) <= SUMMARY_MAX_BYTES
    assert out["result"]["counts"] == {"leads": 5000}
    assert out["result"]["scalars"]["discovered_count"] == 5000
    assert out["result"]["truncated"] is True


def test_quality_cost_and_links():
    run = _run({"x": 1}, validation_passed=False, validation_reason="no leads",
               eval_score=42.0, cost_usd=0.5, tokens_in=10, served_model="m2", llm_model="m1",
               fallback_used=True, trigger="api")
    out = summarize(run, _job())
    assert out["quality"]["validation_passed"] is False
    assert out["quality"]["validation_reason"] == "no leads"
    assert out["model"] == {"requested": "m1", "served": "m2", "fallback_used": True}
    assert out["cost"]["usd"] == 0.5 and out["trigger"] == "api"
    assert out["links"]["full"] == "/api/runs/7"


def test_error_is_kept():
    out = summarize(_run({"error": "Boom " * 500}, status="failed"), _job())
    assert out["result"]["error"].startswith("Boom") and len(out["result"]["error"]) <= 1000


def test_apply_result_lists_applied_then_failed_then_skipped():
    result = {
        "summary": "203 scanned, 3 prepared (dry-run), 200 skipped.",
        "dry_run": True, "jobs_found": 203,
        "skipped": [{"title": f"S{i}", "reason": "location", "status": "skipped",
                     "answers": ["long"] * 50} for i in range(199)]
                   + [{"title": "F", "status": "failed", "reason": "Timeout"}],
        "applied": [{"title": f"A{i}", "company": "Co", "answers": [{"q": "x"}]} for i in range(3)],
    }
    out = summarize(_run(result), _job("greenhouse_apply"), items=6)["result"]
    assert [i["title"] for i in out["items"]] == ["A0", "A1", "A2", "F", "S0", "S1"]
    assert [i["_list"] for i in out["items"][:4]] == ["applied"] * 3 + ["skipped"]
    assert "answers" not in out["items"][0] and "answers" not in out["items"][4]
    assert out["summary"].startswith("203 scanned")
    assert out["counts"] == {"skipped": 200, "applied": 3}
    assert out["scalars"] == {"dry_run": True, "jobs_found": 203}


def test_generic_uses_largest_list_and_cuts_strings():
    out = summarize_result({"a": [1], "b": [{"t": "x" * 1000, "n": [1, 2, 3]}] * 4}, items=2)
    assert len(out["items"]) == 2 and out["items"][0]["_list"] == "b"
    assert len(out["items"][0]["t"]) == 300 and out["items"][0]["n"] == 3
    assert out["truncated"] is True


def test_non_dict_and_missing_results():
    assert summarize_result(None, items=5)["items"] == []
    assert summarize_result("plain text", items=5)["text"] == "plain text"


def test_log_tail():
    log = [{"ts": str(i), "msg": f"m{i}"} for i in range(30)]
    out = summarize(_run({}, log=log), _job(), log_tail=3)
    assert [e["msg"] for e in out["log_tail"]] == ["m27", "m28", "m29"]
    assert summarize(_run({}, log=log), _job(), log_tail=0)["log_tail"] == []


def test_fixed_part_is_bounded_too():
    # Free-form strings outside the result, cut-only text and many lists must not
    # push the summary past the budget (CJK = 3 bytes per character).
    result = {"summary": "字" * 5000, "error": "錯" * 5000,
              **{f"{i}{'名' * 100}": [1] for i in range(500)}}
    run = _run(result, validation_reason="驗" * 9999, llm_model="模" * 999,
               served_model="模" * 999)
    job = Job(id=3, name="名" * 9999, job_type="email_collect", payload="{}")
    out = summarize(run, job)
    assert _size(out) <= SUMMARY_MAX_BYTES
    assert len(out["result"]["counts"]) == 20
    assert out["result"]["truncated"] is True


def test_cut_summary_marks_truncated():
    out = summarize_result({"summary": "s" * 5000}, items=10)
    assert len(out["summary"]) == 1000 and out["truncated"] is True


def test_nan_in_result_becomes_null_and_serializes():
    run = Run(id=7, job_id=3, status="success", result='{"score": NaN, "rows": [Infinity]}',
              log="[]")
    out = summarize(run, _job())
    assert out["result"]["items"] == [None]
    # Starlette's JSONResponse renders with allow_nan=False: NaN would be a 500.
    json.dumps(out, allow_nan=False, default=str)
