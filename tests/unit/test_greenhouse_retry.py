"""scripts/greenhouse_retry.py — log parsing, throttle streak, ledger release (no network)."""
import argparse
import importlib.util
import json
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "greenhouse_retry.py"
_spec = importlib.util.spec_from_file_location("greenhouse_retry", _PATH)
gr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gr)

BEFORE = "2026-12-04T09:00:00+00:00"           # the ledger's format
RUN_END = gr._utc("2026-12-04T10:00:00")       # the API's: naive UTC

LOG = [
    "[0/20 applied | scan #1] acme/111 — Backend Engineer",
    "✓ acme/111: submitted AND confirmed",
    "[1/20 applied | scan #2] beta/222 — SRE",
    "⚠ 222: e-mail security code required — NOT counting as applied",
    "[1/20 applied | scan #3] gamma/333 — ML Engineer",
    "↷ gamma/333: already applied — next",
    "[1/20 applied | scan #4] delta/444 — Data Engineer",
    "⚠ 444: e-mail security code required — NOT counting as applied",
]


def test_outcomes_pair_security_code_with_scanned_board():
    assert gr.outcomes(LOG) == [
        ("confirmed", "acme/111"), ("verify", "beta/222"), ("verify", "delta/444")]


def test_outcomes_skip_security_code_without_scan_line():
    assert gr.outcomes(["⚠ 999: e-mail security code required"]) == []


def test_log_messages_accepts_json_string_and_list():
    raw = json.dumps([{"ts": "01:00", "msg": "a"}, {"ts": "01:01", "msg": "b"}])
    assert gr.log_messages(raw) == ["a", "b"]
    assert gr.log_messages([{"msg": "c"}]) == ["c"]
    assert gr.log_messages(None) == []


def test_verify_streak_counts_only_trailing_codes():
    ev = gr.outcomes(LOG)
    assert gr.verify_streak(ev) == 2
    assert gr.verify_streak(ev + [("confirmed", "x/1")]) == 0
    assert gr.verify_streak([]) == 0


def test_releasable_only_pending_and_never_confirmed():
    ledger = {
        "beta/222": {"status": "pending", "applied_at": BEFORE},
        "delta/444": {"status": "applied"},   # confirmed later — never touched
        "eps/555": {"status": "pending", "applied_at": BEFORE},  # confirmed in another run
        "zeta/666": "legacy-entry",           # old string entry = applied
    }
    verified = dict.fromkeys(["beta/222", "delta/444", "eps/555", "zeta/666", "missing/1"], RUN_END)
    assert gr.releasable(ledger, verified, confirmed={"eps/555"}) == ["beta/222"]


def test_a_job_submitted_again_after_the_wall_is_never_released():
    # Released, re-applied, Submit clicked but unconfirmed: the employer may have it.
    ledger = {"beta/222": {"status": "pending", "applied_at": "2026-12-05T09:00:00+00:00"},
              "gamma/333": {"status": "pending"}}  # no time: can't tell, so keep it
    assert gr.releasable(ledger, dict.fromkeys(ledger, RUN_END), confirmed=set()) == []


def test_release_edits_the_ledger_only_with_apply(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    before = {"beta/222": {"status": "pending", "applied_at": BEFORE},
              "delta/444": {"status": "pending", "applied_at": BEFORE}}
    path.write_text(json.dumps(before))
    log = [{"msg": m} for m in LOG]
    runs = [{"id": 1, "log": log[:4], "finished_at": "2026-12-04T10:00:00"},
            {"id": 2, "log": log[4:], "finished_at": None}]  # still running
    monkeypatch.setattr(gr, "recent_runs", lambda c, since: runs)
    args = argparse.Namespace(since="2026-12-04", ledger=str(path), apply=False)
    gr.release(args, c=object())
    assert json.loads(path.read_text()) == before
    args.apply = True
    gr.release(args, c=object())
    assert json.loads(path.read_text()) == {"delta/444": before["delta/444"]}


def test_cli_parses_retry_defaults(monkeypatch):
    seen = []
    monkeypatch.setattr(gr, "retry", seen.append)  # main() binds the subcommand at call time
    gr.main(["retry", "uk", "germany", "--since", "2026-12-04"])
    a = seen[0]
    assert a.countries == ["uk", "germany"] and a.since == "2026-12-04"
    assert (a.batch_size, a.batches, a.max_per_board, a.max_verify_streak) == (20, 3, 8, 3)
