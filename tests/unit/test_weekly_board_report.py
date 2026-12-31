"""scripts/weekly_board_report.py — new-roles-only lists, the seen store, the cron entry (no network)."""
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "weekly_board_report.py"
_spec = importlib.util.spec_from_file_location("weekly_board_report", _PATH)
wbr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wbr)


def _gh(board, job_id, title="Senior Software Engineer", location="Taipei, Taiwan"):
    return {"title": title, "location": location,
            "url": f"https://job-boards.greenhouse.io/{board}/jobs/{job_id}"}


def _wd(tenant, req, title="Senior Software Engineer", location="Taipei, Taiwan"):
    return {"title": title, "location": location,
            "url": f"https://{tenant}.wd1.myworkdayjobs.com/Ext/job/Taipei/{title.replace(' ', '-')}_{req}"}


def _caches(tmp_path, greenhouse, workday):
    gh, ats = tmp_path / "gh.json", tmp_path / "ats.json"
    gh.write_text(json.dumps({"date": "2026-12-30", "candidates": 9, "dead": [],
                              "boards": greenhouse}))
    ats.write_text(json.dumps({"date": "2026-12-30", "platforms": {"workday": {
        "candidates": 9, "dead": [], "boards": workday}}}))
    return gh, ats


def _run(tmp_path, gh, ats, *extra):
    return wbr.main(["--skip-scan", "--greenhouse-cache", str(gh), "--ats-cache", str(ats),
                     "--seen", str(tmp_path / "seen.json"), "--out-dir", str(tmp_path / "out"),
                     "--greenhouse-ledger", str(tmp_path / "gh_applied.json"),
                     "--ats-ledger", str(tmp_path / "ats_applied.json"), *extra])


@pytest.fixture
def issues(monkeypatch):
    """Record `gh issue create` calls instead of making them."""
    made = []

    def fake(title, files, repo, label):
        made.append({"title": title, "body": files[0].read_text(), "label": label})
        return f"https://github.com/o/r/issues/{len(made)}"

    monkeypatch.setattr(wbr, "create_issue", fake)
    return made


# ── identity ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url, expected", [
    ("https://job-boards.greenhouse.io/acme/jobs/8224018", "8224018"),
    ("https://jobs.acme.co/jobs?gh_jid=8224018&gh_jid=8224018", "8224018"),
    ("https://www.acme.com/careers/position/8905344002?gh_jid=8905344002", "8905344002"),
    ("https://acme.com/careers/backend", "https://acme.com/careers/backend"),
])
def test_greenhouse_posting_id(url, expected):
    assert wbr.greenhouse_id(url) == expected


def test_workday_id_ignores_the_location_segment():
    a = "https://acme.wd1.myworkdayjobs.com/Ext/job/Taipei/Senior-Engineer_R-1"
    b = "https://acme.wd1.myworkdayjobs.com/Ext/job/2-Locations/Senior-Engineer_R-1?source=x"
    assert wbr.workday_id(a) == wbr.workday_id(b) == "acme.wd1|Senior-Engineer_R-1"


def test_ledger_ids_read_both_ledgers(tmp_path):
    gh, ats = tmp_path / "gh.json", tmp_path / "ats.json"
    gh.write_text(json.dumps({"acme/111": {}}))
    ats.write_text(json.dumps({"greenhouse:acme/222": {}, "ashby:x/abc": {},
                               "workday:acme.wd1/Ext/Senior-Engineer_R-1": {}}))
    assert wbr.ledger_ids(gh, ats) == ({"111", "222"}, {"acme.wd1|Senior-Engineer_R-1"})
    assert wbr.ledger_ids(tmp_path / "none", tmp_path / "none") == (set(), set())


# ── new roles only ───────────────────────────────────────────────────────────

def test_first_run_lists_everything_then_only_what_is_new(tmp_path, issues):
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {"acme.wd1/Ext": [_wd("acme", "R-1")]})
    assert _run(tmp_path, gh, ats, "--create-issue", "--label", "job-boards") == 0
    titles = [i["title"] for i in issues]
    assert "Taiwan: 1 Greenhouse companies with new software / AI engineering openings (2026-12-30)" in titles
    assert any(t.startswith("Workday employers with new SWE openings in Asia") for t in titles)
    assert all(i["label"] == "job-boards" for i in issues)
    assert all("**New roles only.**" in i["body"] for i in issues)

    issues.clear()                                   # same boards a week later: nothing to say
    assert _run(tmp_path, gh, ats, "--create-issue") == 0
    assert issues == []

    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1), _gh("acme", 2, "Backend Engineer")]},
                      {"acme.wd1/Ext": [_wd("acme", "R-1"), _wd("acme", "R-2", "AI Engineer")]})
    assert _run(tmp_path, gh, ats, "--create-issue") == 0
    taiwan = next(i for i in issues if i["title"].startswith("Taiwan:"))
    assert "/jobs/2)" in taiwan["body"] and "/jobs/1)" not in taiwan["body"]
    assert "1 of the 2 matching roles open today were already known, 1 are new" in taiwan["body"]
    ai = next(i for i in issues if "new AI engineering openings in Asia" in i["title"])
    assert "AI-Engineer_R-2" in ai["body"] and "R-1)" not in ai["body"]


def test_a_dry_run_remembers_nothing(tmp_path, issues):
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {"acme.wd1/Ext": [_wd("acme", "R-1")]})
    assert _run(tmp_path, gh, ats) == 0
    assert issues == [] and not (tmp_path / "seen.json").exists()
    assert list((tmp_path / "out").rglob("greenhouse_taiwan.md"))


def test_seed_remembers_without_reporting(tmp_path, issues):
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {"acme.wd1/Ext": [_wd("acme", "R-1")]})
    assert _run(tmp_path, gh, ats, "--seed") == 0
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["greenhouse"] == ["1"] and seen["workday"] == ["acme.wd1|Senior-Software-Engineer_R-1"]
    assert _run(tmp_path, gh, ats, "--create-issue") == 0
    assert issues == [] and not list((tmp_path / "out").rglob("*.md"))


def test_applied_roles_and_excluded_employers_are_left_out(tmp_path, issues, monkeypatch):
    gh, ats = _caches(tmp_path,
                      {"acme": [_gh("acme", 1), _gh("acme", 2)], "other": [_gh("other", 3)]},
                      {"acme.wd1/Ext": [_wd("acme", "R-1")], "other.wd1/Ext": [_wd("other", "R-9")]})
    (tmp_path / "gh_applied.json").write_text(json.dumps({"acme/1": {}}))
    monkeypatch.setenv("BOARD_REPORT_EXCLUDE", "Other, ")
    assert _run(tmp_path, gh, ats, "--create-issue") == 0
    taiwan = next(i for i in issues if i["title"].startswith("Taiwan:"))
    assert "/jobs/2)" in taiwan["body"] and "/jobs/1)" not in taiwan["body"]
    assert "other" not in taiwan["body"] and "applied ledger" in taiwan["body"]
    asia = next(i for i in issues if "new SWE openings in Asia" in i["title"])
    assert "acme.wd1/Ext" in asia["body"] and "other.wd1" not in asia["body"]
    # an excluded employer is not remembered: it shows up once the exclusion is lifted
    assert "3" not in json.loads((tmp_path / "seen.json").read_text())["greenhouse"]


def test_seen_is_saved_issue_by_issue(tmp_path, monkeypatch):
    """A run that dies half way must not repeat the issues it already opened."""
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {"acme.wd1/Ext": [_wd("acme", "R-1")]})
    calls = []

    def flaky(title, files, repo, label):
        calls.append(title)
        if title.startswith("Workday"):
            raise subprocess.CalledProcessError(1, ["gh"])
        return "url"

    monkeypatch.setattr(wbr, "create_issue", flaky)
    with pytest.raises(subprocess.CalledProcessError):
        _run(tmp_path, gh, ats, "--create-issue")
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["greenhouse"] == ["1"] and seen["workday"] == []


# ── a broken scan reports nothing ────────────────────────────────────────────

def test_an_empty_scan_reports_nothing(tmp_path, issues):
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {})
    assert _run(tmp_path, gh, ats, "--create-issue") == 1
    assert issues == [] and not (tmp_path / "seen.json").exists()


def test_a_failed_scan_reports_nothing(tmp_path, issues, monkeypatch):
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {"acme.wd1/Ext": [_wd("acme", "R-1")]})

    def boom(*_):
        raise subprocess.CalledProcessError(2, ["python", "scripts/ats_country_boards.py"])

    monkeypatch.setattr(wbr, "scan_all", boom)
    code = wbr.main(["--greenhouse-cache", str(gh), "--ats-cache", str(ats), "--create-issue",
                     "--seen", str(tmp_path / "seen.json"), "--out-dir", str(tmp_path / "out")])
    assert code == 1 and issues == [] and not (tmp_path / "seen.json").exists()


def test_scan_resumes_while_boards_are_unanswered(tmp_path, monkeypatch):
    cache = tmp_path / "gh.json"
    runs = []

    def fake_run(cmd, **_):
        runs.append(cmd)
        answered = ["a"] if len(runs) == 1 else ["a", "b"]   # the 2nd pass gets the throttled board
        cache.write_text(json.dumps({"candidates": 2, "boards": dict.fromkeys(answered, []), "dead": []}))

    monkeypatch.setattr(wbr.subprocess, "run", fake_run)
    wbr.run_scan("greenhouse_country_boards.py", [], cache, wbr.unanswered_greenhouse)
    assert len(runs) == 2 and "--resume" not in runs[0] and "--resume" in runs[1]


# ── one platform at a time, Workday in shards ────────────────────────────────

def test_only_one_platform_is_reported_and_remembered(tmp_path, issues):
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {"acme.wd1/Ext": [_wd("acme", "R-1")]})
    assert _run(tmp_path, gh, ats, "--create-issue", "--only", "greenhouse") == 0
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["greenhouse"] == ["1"] and seen["workday"] == []
    assert issues and all("Workday" not in issue["title"] for issue in issues)


def test_only_greenhouse_does_not_need_a_workday_cache(tmp_path, issues):
    gh, ats = _caches(tmp_path, {"acme": [_gh("acme", 1)]}, {})
    assert _run(tmp_path, gh, ats, "--create-issue", "--only", "greenhouse") == 0 and issues


def test_only_one_platform_is_scanned(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(wbr, "run_scan", lambda script, extra, *_: calls.append((script, extra)))
    code = wbr.main(["--only", "workday", "--scan-only", "--shard", "2/6",
                     "--ats-cache", str(tmp_path / "part.json")])
    assert code == 0
    assert calls == [("ats_country_boards.py", ["--platform", "workday", "--shard", "2/6"])]


def test_a_shard_is_never_reported_as_the_whole(tmp_path):
    with pytest.raises(SystemExit):
        wbr.main(["--only", "workday", "--shard", "2/6"])


def _shard(folder, name, boards, dead=(), candidates=None):
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(json.dumps({"date": "2026-12-31", "platforms": {"workday": {
        "boards": boards, "dead": list(dead),
        "candidates": len(boards) + len(dead) if candidates is None else candidates}}}))


def test_workday_shards_are_merged_then_reported(tmp_path, issues, monkeypatch, capsys):
    monkeypatch.setattr(wbr, "run_scan", lambda *_: pytest.fail("merging must not scan"))
    shards = tmp_path / "shards"
    _shard(shards, "workday_1.json", {"acme.wd1/Ext": [_wd("acme", "R-1")]}, dead=["gone.wd1/x"])
    _shard(shards, "workday_2.json", {"beta.wd5/Jobs": [_wd("beta", "R-2")]}, candidates=3)
    ats = tmp_path / "ats.json"
    code = wbr.main(["--only", "workday", "--workday-shards", str(shards), "--expect-shards", "3",
                     "--ats-cache", str(ats), "--create-issue",
                     "--seen", str(tmp_path / "seen.json"), "--out-dir", str(tmp_path / "out")])
    assert code == 0 and issues
    state = json.loads(ats.read_text())["platforms"]["workday"]
    assert set(state["boards"]) == {"acme.wd1/Ext", "beta.wd5/Jobs"}
    assert state["dead"] == ["gone.wd1/x"] and state["candidates"] == 5
    assert len(json.loads((tmp_path / "seen.json").read_text())["workday"]) == 2
    out = capsys.readouterr().out
    assert "2 unanswered" in out and "1 of 3 shards did not arrive" in out


def test_no_shard_with_a_live_board_reports_nothing(tmp_path, issues):
    shards = tmp_path / "shards"
    shards.mkdir()
    code = wbr.main(["--only", "workday", "--workday-shards", str(shards), "--create-issue",
                     "--ats-cache", str(tmp_path / "ats.json"),
                     "--seen", str(tmp_path / "seen.json"), "--out-dir", str(tmp_path / "out")])
    assert code == 1 and issues == [] and not (tmp_path / "seen.json").exists()


def test_shards_split_the_boards_without_overlap():
    acb = wbr._load("ats_country_boards")
    tokens = [f"tenant{i}.wd{i % 5 + 1}/Site{i}" for i in range(600)]
    parts = [[t for t in tokens if acb.in_shard(t, (i, 6))] for i in range(1, 7)]
    assert sorted(t for part in parts for t in part) == sorted(tokens)
    assert min(len(part) for part in parts) > 60                 # roughly even
    assert acb.parse_shard("2/6") == (2, 6)
    for bad in ("0/6", "7/6", "x"):
        with pytest.raises(Exception):
            acb.parse_shard(bad)


# ── the workflow runs this script ────────────────────────────────────────────

def test_the_weekly_workflow_runs_the_script_and_keeps_the_seen_file():
    root = Path(__file__).resolve().parents[2]
    workflow = root / ".github" / "workflows" / "weekly-board-report.yml"
    if not (root / ".github").exists():       # the Docker test image ships no .github/ or report/
        pytest.skip("no .github/ in this tree")
    text = workflow.read_text()
    assert "scripts/weekly_board_report.py --only greenhouse --create-issue" in text
    assert "--only workday --workday-shards shards" in text
    shards = int(re.search(r"WORKDAY_SHARDS: (\d+)", text).group(1))
    assert f"shard: {list(range(1, shards + 1))}" in text      # the matrix covers every shard
    assert "schedule:" in text and "issues: write" in text and "contents: write" in text
    assert f"git add {Path(wbr.DEFAULT_SEEN).parent}" in text
    assert (root / wbr.DEFAULT_SEEN).exists(), "seed file: without it the first run lists every open role"
