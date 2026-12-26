"""Unit tests for src.automation.browser_session — spec registry, freshness,
and the injectable login-task lifecycle (no real browser)."""
import time

import pytest

from src.automation import browser_session as bs


@pytest.fixture(autouse=True)
def _clear_tasks():
    """Each test starts with an empty in-memory task registry."""
    with bs._LOCK:
        bs._TASKS.clear()
    yield
    with bs._LOCK:
        bs._TASKS.clear()


def _wait_until(pred, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


# ── registry ──────────────────────────────────────────────────────────────────

def test_known_specs_present():
    names = {s.name for s in bs.all_specs()}
    assert {"tasker", "tw104", "shopee"} <= names


def test_get_spec_unknown_is_none():
    assert bs.get_spec("nope") is None


def test_state_path_prefers_env(monkeypatch):
    spec = bs.get_spec("tasker")
    monkeypatch.setenv(spec.state_env, "/custom/tasker.json")
    assert bs.state_path(spec) == "/custom/tasker.json"


def test_state_path_falls_back_to_default(monkeypatch):
    spec = bs.get_spec("tasker")
    monkeypatch.delenv(spec.state_env, raising=False)
    assert bs.state_path(spec) == spec.default_state_path


# ── status / freshness ────────────────────────────────────────────────────────

def test_status_unknown_is_none():
    assert bs.session_status("nope") is None


def test_status_missing_file(monkeypatch, tmp_path):
    monkeypatch.setenv("TASKER_STORAGE_STATE", str(tmp_path / "absent.json"))
    st = bs.session_status("tasker")
    assert st["exists"] is False
    assert st["fresh"] is False
    assert st["age_seconds"] is None


def test_status_fresh_file(monkeypatch, tmp_path):
    f = tmp_path / "tasker_state.json"
    f.write_text("{}")
    monkeypatch.setenv("TASKER_STORAGE_STATE", str(f))
    st = bs.session_status("tasker")
    assert st["exists"] is True
    assert st["fresh"] is True
    assert st["age_seconds"] >= 0


def test_status_stale_file(monkeypatch, tmp_path):
    f = tmp_path / "tasker_state.json"
    f.write_text("{}")
    monkeypatch.setenv("TASKER_STORAGE_STATE", str(f))
    # Freeze "now" far in the future so the file reads as older than the TTL.
    spec = bs.get_spec("tasker")
    monkeypatch.setattr(bs, "_now", lambda: time.time() + spec.ttl_seconds + 10)
    st = bs.session_status("tasker")
    assert st["exists"] is True
    assert st["fresh"] is False
    assert st["age_seconds"] > spec.ttl_seconds


def test_all_status_covers_every_spec():
    assert {s["name"] for s in bs.all_status()} == {s.name for s in bs.all_specs()}


# ── login_enabled gate ────────────────────────────────────────────────────────

def test_login_enabled_default(monkeypatch):
    monkeypatch.delenv("BROWSER_LOGIN_ENABLED", raising=False)
    assert bs.login_enabled() is True


def test_login_disabled(monkeypatch):
    monkeypatch.setenv("BROWSER_LOGIN_ENABLED", "0")
    assert bs.login_enabled() is False


# ── start_login lifecycle (injected runner, no browser) ───────────────────────

def test_start_login_unknown_raises():
    with pytest.raises(bs.LoginError, match="Unknown"):
        bs.start_login("nope", runner=lambda *a: {"ok": True})


def test_start_login_disabled_raises(monkeypatch):
    monkeypatch.setenv("BROWSER_LOGIN_ENABLED", "0")
    with pytest.raises(bs.LoginError, match="disabled"):
        bs.start_login("tasker", runner=lambda *a: {"ok": True})


def test_start_login_success(monkeypatch):
    monkeypatch.setenv("BROWSER_LOGIN_ENABLED", "1")

    def runner(spec, on_progress, timeout):
        on_progress("halfway")
        return {"ok": True, "message": "saved", "state_path": "/x/state.json"}

    task = bs.start_login("tasker", runner=runner)
    assert task["status"] == "running"
    assert _wait_until(lambda: (bs.login_status("tasker") or {}).get("status") == "succeeded")
    done = bs.login_status("tasker")
    assert done["message"] == "saved"
    assert done["state_path"] == "/x/state.json"
    assert done["finished_at"] is not None


def test_start_login_failure_result(monkeypatch):
    monkeypatch.setenv("BROWSER_LOGIN_ENABLED", "1")
    task = bs.start_login(
        "tasker", runner=lambda *a: {"ok": False, "message": "timed out"}
    )
    assert task["status"] == "running"
    assert _wait_until(lambda: (bs.login_status("tasker") or {}).get("status") == "failed")
    assert bs.login_status("tasker")["message"] == "timed out"


def test_start_login_runner_exception_marked_failed(monkeypatch):
    monkeypatch.setenv("BROWSER_LOGIN_ENABLED", "1")

    def boom(*_a):
        raise RuntimeError("kaboom")

    bs.start_login("tasker", runner=boom)
    assert _wait_until(lambda: (bs.login_status("tasker") or {}).get("status") == "failed")
    assert "kaboom" in bs.login_status("tasker")["message"]


def test_start_login_rejects_concurrent(monkeypatch):
    monkeypatch.setenv("BROWSER_LOGIN_ENABLED", "1")
    release = {"go": False}

    def slow(spec, on_progress, timeout):
        while not release["go"]:
            time.sleep(0.01)
        return {"ok": True, "message": "done"}

    bs.start_login("tasker", runner=slow)
    try:
        with pytest.raises(bs.LoginError, match="already in progress"):
            bs.start_login("tasker", runner=slow)
    finally:
        release["go"] = True
    assert _wait_until(lambda: (bs.login_status("tasker") or {}).get("status") == "succeeded")


def test_status_reflects_in_progress_login(monkeypatch):
    monkeypatch.setenv("BROWSER_LOGIN_ENABLED", "1")
    release = {"go": False}

    def slow(spec, on_progress, timeout):
        while not release["go"]:
            time.sleep(0.01)
        return {"ok": True, "message": "done"}

    bs.start_login("tasker", runner=slow)
    try:
        st = bs.session_status("tasker")
        assert st["login_in_progress"] is True
    finally:
        release["go"] = True
    assert _wait_until(lambda: (bs.login_status("tasker") or {}).get("status") == "succeeded")


# ── switching accounts (fake browser login, real files) ───────────────────────

@pytest.fixture
def linkedin_files(monkeypatch, tmp_path):
    """A saved session for the old account: state JSON + warm profile."""
    monkeypatch.setenv("LINKEDIN_STORAGE_STATE", str(tmp_path / "li.json"))
    monkeypatch.delenv("LINKEDIN_USER_DATA_DIR", raising=False)
    (tmp_path / "li.json").write_text("old")
    (tmp_path / "linkedin_profile").mkdir()
    (tmp_path / "linkedin_profile" / "who").write_text("old")
    return tmp_path


def _fake_login(monkeypatch, *, ok=True, who="new"):
    def login(spec, on_progress, timeout, *, state=None, profile=None):
        profile = bs.Path(profile)
        assert not profile.exists(), "must start from a blank profile"
        profile.mkdir()
        (profile / "who").write_text(who)
        if ok:
            bs.Path(state).write_text(who)
        return {"ok": ok, "message": "timed out"}
    monkeypatch.setattr(bs, "_browser_login", login)


def _switch():
    return bs._browser_switch_login(bs.get_spec("linkedin"), lambda _m: None, 30)


def _names(path):
    return {p.name for p in path.iterdir()}


def test_switch_replaces_session_and_keeps_previous(linkedin_files, monkeypatch):
    d = linkedin_files
    _fake_login(monkeypatch)
    result = _switch()
    assert result["ok"] and result["state_path"] == str(d / "li.json")
    assert (d / "li.json").read_text() == "new"
    # The profile a later "Refresh login" opens now belongs to the new account.
    assert (bs.Path(bs.profile_dir("linkedin", str(d / "li.json"))) / "who").read_text() == "new"
    assert (d / "li.json.prev").read_text() == "old"
    assert (d / "linkedin_profile.prev" / "who").read_text() == "old"

    _fake_login(monkeypatch, who="third")  # only one previous generation is kept
    assert _switch()["ok"]
    assert (d / "li.json.prev").read_text() == "new"
    assert (d / "linkedin_profile.prev" / "who").read_text() == "new"
    assert _names(d) == {"li.json", "li.json.prev", "linkedin_profile", "linkedin_profile.prev"}


def test_failed_switch_leaves_current_session_untouched(linkedin_files, monkeypatch):
    d = linkedin_files
    (d / "linkedin_profile.new").mkdir()  # leftover of an interrupted switch
    _fake_login(monkeypatch, ok=False)
    assert _switch() == {"ok": False, "message": "timed out"}
    assert (d / "li.json").read_text() == "old"
    assert (d / "linkedin_profile" / "who").read_text() == "old"
    assert _names(d) == {"li.json", "linkedin_profile"}


def test_switch_rolls_back_when_the_swap_fails(linkedin_files, monkeypatch):
    d = linkedin_files
    _fake_login(monkeypatch)

    def fail(*_a):
        raise OSError("disk")

    monkeypatch.setattr(bs.os, "replace", fail)
    with pytest.raises(OSError, match="disk"):
        _switch()
    assert (d / "li.json").read_text() == "old"
    assert (d / "linkedin_profile" / "who").read_text() == "old"


def test_switch_without_an_existing_session(monkeypatch, tmp_path):
    monkeypatch.setenv("LINKEDIN_STORAGE_STATE", str(tmp_path / "li.json"))
    monkeypatch.delenv("LINKEDIN_USER_DATA_DIR", raising=False)
    _fake_login(monkeypatch)
    assert _switch()["ok"]
    assert _names(tmp_path) == {"li.json", "linkedin_profile"}
