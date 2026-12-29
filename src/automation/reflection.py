"""Run reflections: after each run, the runner writes what happened to a GitHub issue.

One issue per day, "運作回顧 YYYY-MM-DD" (label ``reflection``), one comment per
run. A day with a run that did not finish cleanly gets ``needs-review`` and stays
open until a person closes it; other days are closed when the next day's issue is
opened. Titles, labels and headings match my-manager's ``scripts/reflect.py``, so
both can write to the same daily issue.

Only what the program knows is written: the outcome, counts, cost, the error, the
required questions an apply run could not answer. No model writes prose here, and
no answer, name, e-mail or log text is sent.

Off unless ``REFLECT_REPO`` is set. Guards, all in ``post``:

* the target repo must be **private** (this one is public: point it elsewhere);
* an entry that looks like it holds a secret is not sent;
* e-mail addresses are masked and every line is cut to ``LIMIT`` characters.

``record_run`` never raises: a reflection is a note about a run, not part of it.

Env: ``REFLECT_REPO`` (``owner/name``), ``REFLECT_GITHUB_TOKEN`` or
``REFLECT_GH_ACCOUNT`` (token read from ``gh auth token --user <account>``),
``REFLECT_SCOPE`` (``all`` | ``problems``), ``REFLECT_STATE`` (state file path).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
from collections import Counter
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

LABEL, REVIEW = "reflection", "needs-review"
LABELS = {LABEL: ("5319e7", "自動寫的運作回顧"),
          REVIEW: ("d93f0b", "這天有沒完成的工作或事件，等我看過")}
# Entry kinds → comment headings (same set and order as my-manager's reflect.py).
KINDS = {
    "incident": "事件與錯誤",
    "pitfall": "踩坑",
    "howto": "有效的做法",
    "fact": "環境事實",
    "feedback": "我的回饋",
    "gap": "能力缺口",
    "decision": "決策回顧",
}
DONE, PARTIAL, FAILED = "完成", "部分完成", "失敗"
LIMIT = 500          # characters per line: a reflection is a conclusion, not a log
MAX_ITEMS = 6        # lines per kind
SOURCE = "agent_auto_system runner"
API = "https://api.github.com"
SECRET = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|xox[abprs]-[\w-]{10,}"
    r"|aas_[A-Za-z0-9_-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY|\bBearer\s+[\w.~+/-]{20,}"
    r"|\b(?:password|passwd|secret|token|api[_-]?key)\b\s*[:=]\s*\S{6,}",
    re.I,
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
INTRO = """每次工作做完自動寫的回顧，一次一則留言。用途是稽核和學習。

- 內容**沒有經過審核**；事件的初判可能是錯的。
- 不會自動回灌給 agent。值得留下來的，由我改進設定、skill 或程式。
- 有 `needs-review` 代表這天有沒完成的工作或事件，我看過再關。
- 不應該出現密碼、token、個資、log 原文。看到就直接刪掉。"""


# ── the entry (pure) ─────────────────────────────────────────────────────────

def clean(text, limit: int = LIMIT) -> str:
    """One line, e-mails masked, cut to ``limit``."""
    text = _EMAIL.sub("<email>", " ".join(str(text or "").split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _lists(result: dict) -> dict[str, list]:
    return {k: v for k, v in result.items() if isinstance(v, list)}


def _unanswered(result: dict) -> list[str]:
    """Required questions that cost applications, most frequent first."""
    seen: Counter = Counter()
    for job in result.get("skipped") or []:
        if isinstance(job, dict):
            seen.update(q for q in (job.get("unanswered") or []) if isinstance(q, str))
    return [f"必填題答不出來（{n} 個職缺）：{clean(q, 160)}" for q, n in seen.most_common(MAX_ITEMS)]


def _unconfirmed(result: dict) -> int:
    """Submits the site never confirmed: counted by the tool, or read off its rows."""
    count = result.get("unconfirmed_count")
    if isinstance(count, int):
        return count
    return sum(1 for job in result.get("skipped") or []
               if isinstance(job, dict) and job.get("status") in ("unconfirmed", "needs_verification"))


def make_entry(*, job_type: str, run_id: int, status: str, result: dict | None,
               job_name: str = "", metrics: dict | None = None, now: datetime | None = None) -> dict:
    """What one finished run is worth writing down, from its stored result and metrics."""
    result = result if isinstance(result, dict) else {}
    metrics = metrics or {}
    warnings = [w for w in (result.get("warnings") or []) if isinstance(w, str)]
    error = result.get("error")
    unconfirmed = _unconfirmed(result)
    if status != "success":
        outcome = FAILED
    else:
        outcome = PARTIAL if warnings or error or unconfirmed else DONE
    items: dict[str, list[str]] = {k: [] for k in KINDS}
    if error:
        items["incident"].append(f"錯誤：{clean(error, 300)}")
    if status != "success" and metrics.get("validation_reason"):
        items["incident"].append(f"驗證沒過：{clean(metrics['validation_reason'], 300)}")
    if unconfirmed:
        items["pitfall"].append(f"送出後沒有看到確認：{unconfirmed} 筆（雇主可能已收到，要人工確認）")
    items["pitfall"] += [clean(w, 200) for w in warnings[:MAX_ITEMS]]
    if len(warnings) > MAX_ITEMS:
        items["pitfall"].append(f"另外還有 {len(warnings) - MAX_ITEMS} 則警告")
    counts = "、".join(f"{k} {len(v)}" for k, v in list(_lists(result).items())[:8] if k != "warnings")
    if counts:
        items["fact"].append(f"結果筆數：{counts}")
    numbers = [f"{label} {metrics[key]}" for key, label in (
        ("llm_model", "模型"), ("tokens_in", "輸入 tokens"), ("tokens_out", "輸出 tokens"),
        ("cost_usd", "費用 USD"), ("duration_secs", "秒數"), ("retry_count", "重試"),
        ("eval_score", "評分")) if metrics.get(key) not in (None, "", 0)]
    if numbers:
        items["fact"].append("、".join(numbers))
    if "dry_run" in result:
        items["fact"].append("dry-run：沒有送出" if result["dry_run"] else "真實送出")
    items["gap"] += _unanswered(result)
    if result.get("llm_declined_count"):
        items["gap"].append(f"LLM 被問了但沒有作答的題目：{result['llm_declined_count']} 題（見 llm_declined）")
    if result.get("llm_answered_count"):
        items["decision"].append(
            f"LLM 代答了 {result['llm_answered_count']} 題，其中敏感題 "
            f"{result.get('llm_sensitive_count', 0)} 題（見 llm_answered，送出前要看）")
    now = now or datetime.now().astimezone()
    return {
        "at": now.isoformat(timespec="seconds"),
        "job": clean(job_type, 60),
        "scope": clean(job_name, 80),
        "run_id": run_id,
        "result": outcome,
        "summary": clean(result.get("summary") if isinstance(result.get("summary"), str) else "", 300),
        "source": SOURCE,
        "items": {k: v for k, v in items.items() if v},
    }


def needs_review(entry: dict) -> bool:
    return entry["result"] != DONE or bool(entry["items"].get("incident"))


def title(day: str) -> str:
    return f"運作回顧 {day}"


def comment(entry: dict) -> str:
    """One run, one comment."""
    name = entry["job"] + (f"（{entry['scope']}）" if entry["scope"] else "")
    out = [f"## {entry['at'][11:16]} {name}：{entry['result']}"]
    out += ["", entry["summary"]] if entry["summary"] else []
    out += ["", f"來源：{entry['source']}，run #{entry['run_id']}"]
    for kind, heading in KINDS.items():
        if found := entry["items"].get(kind):
            out += ["", f"### {heading}（{len(found)}）", *(f"- {x}" for x in found)]
    return "\n".join(out)


def check(entry: dict) -> str | None:
    """Why this entry must not be sent, or None."""
    texts = [entry["summary"], entry["scope"], *(x for found in entry["items"].values() for x in found)]
    if any(SECRET.search(x) for x in texts):
        return "looks like it holds a password or token"
    return None


# ── configuration ────────────────────────────────────────────────────────────

def config() -> dict | None:
    """The reflection settings, or None when the feature is off."""
    repo = os.getenv("REFLECT_REPO", "").strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return None
    return {"repo": repo,
            "account": os.getenv("REFLECT_GH_ACCOUNT", "").strip(),
            "scope": os.getenv("REFLECT_SCOPE", "all").strip().lower(),
            "state": Path(os.getenv("REFLECT_STATE", "data/reflect.json"))}


def _token(cfg: dict) -> str:
    token = os.getenv("REFLECT_GITHUB_TOKEN", "").strip()
    if token:
        return token
    if cfg["account"]:
        out = subprocess.run(["gh", "auth", "token", "--user", cfg["account"]],  # noqa: S603, S607
                             capture_output=True, text=True, timeout=20, check=False)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    raise RuntimeError("no GitHub token: set REFLECT_GITHUB_TOKEN, or REFLECT_GH_ACCOUNT with gh signed in")


def _client(cfg: dict):
    import httpx
    return httpx.Client(base_url=API, timeout=20, headers={
        "Authorization": f"Bearer {_token(cfg)}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agent-auto-system-reflection"})


# ── GitHub ───────────────────────────────────────────────────────────────────

def _call(client, method: str, path: str, **kw):
    resp = client.request(method, path, **kw)
    if resp.status_code >= 400:
        raise RuntimeError(f"GitHub {method} {path.split('?')[0]}: HTTP {resp.status_code}")
    return resp.json() if resp.content else None


@contextlib.contextmanager
def _locked(path: Path):
    """One writer at a time on this machine, so a day never gets two issues."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("w") as lock:
        try:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:  # Windows: no lock; a duplicate issue is the worst case
            pass
        yield


def _just_opened(cfg: dict, client, day: str) -> dict | None:
    """Today's issue when this machine opened it moments ago: the issue list
    lags a few seconds behind a create."""
    try:
        last = json.loads(cfg["state"].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (last.get("repo"), last.get("title")) != (cfg["repo"], title(day)):
        return None
    try:
        return _call(client, "GET", f"/repos/{cfg['repo']}/issues/{int(last['number'])}")
    except (RuntimeError, KeyError, ValueError):
        return None


def _open_day(cfg: dict, client, day: str, found: list[dict]) -> dict:
    """Open the day's issue; close earlier days nobody needs to look at."""
    repo = cfg["repo"]
    for name, (color, about) in LABELS.items():
        resp = client.post(f"/repos/{repo}/labels", json={"name": name, "color": color, "description": about})
        if resp.status_code not in (201, 422):      # 422: it exists already
            raise RuntimeError(f"GitHub label {name}: HTTP {resp.status_code}")
    issue = _call(client, "POST", f"/repos/{repo}/issues",
                  json={"title": title(day), "body": INTRO, "labels": [LABEL]})
    cfg["state"].write_text(json.dumps({"repo": repo, "title": title(day), "number": issue["number"]}),
                            encoding="utf-8")
    for i in found:
        if i["state"] == "open" and REVIEW not in [x["name"] for x in i["labels"]]:
            _call(client, "PATCH", f"/repos/{repo}/issues/{i['number']}", json={"state": "closed"})
    return issue


def post(cfg: dict, entry: dict, client=None) -> str:
    """Write one reflection; returns the comment's URL. Raises RuntimeError when
    it must not or cannot be written."""
    if problem := check(entry):
        raise RuntimeError(problem)
    owns = client is None
    client = client or _client(cfg)
    try:
        repo = cfg["repo"]
        if not _call(client, "GET", f"/repos/{repo}").get("private"):
            raise RuntimeError(f"{repo} is public: reflections are only written to a private repo")
        with _locked(cfg["state"]):
            day = entry["at"][:10]
            found = [i for i in _call(client, "GET", f"/repos/{repo}/issues",
                                      params={"labels": LABEL, "state": "all", "per_page": 30})
                     if "pull_request" not in i]
            today = next((i for i in found if i["title"] == title(day)), None) \
                or _just_opened(cfg, client, day) or _open_day(cfg, client, day, found)
            number = today["number"]
            if needs_review(entry):
                if today["state"] != "open":    # closed after a look, then something else went wrong
                    _call(client, "PATCH", f"/repos/{repo}/issues/{number}", json={"state": "open"})
                _call(client, "POST", f"/repos/{repo}/issues/{number}/labels", json={"labels": [REVIEW]})
            made = _call(client, "POST", f"/repos/{repo}/issues/{number}/comments", json={"body": comment(entry)})
            return made["html_url"]
    finally:
        if owns:
            client.close()


# ── the runner's entry point ─────────────────────────────────────────────────

def _job_name(run_id: int) -> str:
    try:
        from sqlmodel import Session

        from src.database import get_engine
        from src.models import Job, Run
        with Session(get_engine()) as session:
            run = session.get(Run, run_id)
            job = session.get(Job, run.job_id) if run else None
            return job.name if job else ""
    except Exception:  # noqa: BLE001 — the name is a nicety
        return ""


def record_run(run_id: int, job_type: str, status: str, result: dict | None,
               metrics: dict | None = None) -> str | None:
    """Write the reflection for a finished run. Returns the comment URL, or None
    when the feature is off, the run isn't in scope, or it could not be written.
    Never raises."""
    try:
        cfg = config()
        if cfg is None:
            return None
        entry = make_entry(job_type=job_type, run_id=run_id, status=status, result=result,
                           job_name=_job_name(run_id), metrics=metrics)
        if cfg["scope"] == "problems" and not needs_review(entry):
            return None
        url = post(cfg, entry)
        logger.info("reflection for run %s written: %s", run_id, url)
        return url
    except Exception as exc:  # noqa: BLE001 — a note about the run, never a run failure
        logger.warning("reflection for run %s not written: %s", run_id, exc)
        return None
