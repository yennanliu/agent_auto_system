"""src/automation/terminal_login.py — the shared flow behind scripts/*_login.py (no browser)."""
import importlib.util
from contextlib import contextmanager
from pathlib import Path

import pytest

from src.automation import terminal_login as tl

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


class _Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self.sel in self.page.fields else 0

    def is_visible(self):
        return True

    def fill(self, value, timeout=None):
        if self.sel in self.page.broken:
            raise RuntimeError("detached")
        self.page.filled[self.sel] = value


class _Page:
    def __init__(self, fields=(), broken=()):
        self.fields, self.broken, self.filled, self.visited = set(fields), set(broken), {}, []

    def locator(self, sel):
        return _Loc(self, sel)

    def goto(self, url, wait_until=None):
        self.visited.append(url)

    def wait_for_timeout(self, ms):
        pass


class _Ctx:
    def __init__(self, page, save_error=None):
        self.pages, self.saved, self.closed, self.save_error = [page], None, False, save_error

    def storage_state(self, path):
        if self.save_error:
            raise self.save_error
        self.saved = path

    def close(self):
        self.closed = True


# ── prefill ──────────────────────────────────────────────────────────────────

def test_prefill_uses_the_first_present_username_field(capsys):
    page = _Page(fields={"#b", "#c", "#pw"})
    assert tl.prefill(page, ("#a", "#b", "#c"), "#pw", "me", "secret") is True
    assert page.filled == {"#b": "me", "#pw": "secret"}
    assert "Pre-filled" in capsys.readouterr().out


def test_prefill_skips_a_failing_selector_and_keeps_going():
    page = _Page(fields={"#a", "#b", "#pw"}, broken={"#a"})
    assert tl.prefill(page, ("#a", "#b"), "#pw", "me", "secret")
    assert page.filled == {"#b": "me", "#pw": "secret"}


def test_prefill_without_credentials_touches_nothing():
    page = _Page(fields={"#a", "#pw"})
    assert tl.prefill(page, ("#a",), "#pw", "me", "") is False
    assert page.filled == {}


def test_prefill_reports_when_no_field_is_found(capsys):
    assert tl.prefill(_Page(), ("#a",), "#pw", "me", "secret") is False
    assert "Could not auto-fill" in capsys.readouterr().out


# ── terminal_login ───────────────────────────────────────────────────────────

@pytest.fixture
def harness(monkeypatch, tmp_path):
    """A fake Playwright + context; the session state goes under tmp_path."""
    state = {"page": _Page(), "save_error": None}
    monkeypatch.setenv("TASKER_STORAGE_STATE", str(tmp_path / "s" / "tasker.json"))
    monkeypatch.setenv("LINKEDIN_STORAGE_STATE", str(tmp_path / "s" / "linkedin.json"))

    def fake_open(pw, *, user_data_dir, locale, on_progress):
        state.update(locale=locale, profile=user_data_dir)
        state["ctx"] = _Ctx(state["page"], state["save_error"])
        return state["ctx"]

    monkeypatch.setattr(tl, "open_login_context", fake_open)

    @contextmanager
    def factory():
        yield object()

    state["factory"] = factory
    return state


def test_login_saves_the_session_at_the_spec_path(harness, tmp_path, capsys):
    filled = []
    code = tl.terminal_login("tasker", fill=filled.append, playwright_factory=harness["factory"],
                             prompt=lambda _m: "")
    assert code == 0
    assert harness["ctx"].saved == str(tmp_path / "s" / "tasker.json")
    assert harness["ctx"].closed
    assert harness["page"].visited == ["https://www.tasker.com.tw/auth/login"]  # spec default
    assert filled == [harness["page"]]
    assert harness["locale"] == "zh-TW"
    assert harness["profile"] == str(tmp_path / "s" / "tasker_profile")
    assert "TASKER_STORAGE_STATE=" in capsys.readouterr().out


def test_login_url_override(harness):
    tl.terminal_login("tasker", login_url="https://example.test/legacy",
                      playwright_factory=harness["factory"], prompt=lambda _m: "")
    assert harness["page"].visited == ["https://example.test/legacy"]


def test_verify_retries_then_saves(harness):
    answers = iter([False, True])
    prompts = []
    code = tl.terminal_login("linkedin", verify=lambda _p: next(answers), locale="en-US",
                             playwright_factory=harness["factory"], prompt=prompts.append)
    assert code == 0 and harness["ctx"].saved
    assert harness["locale"] == "en-US"
    assert len(prompts) == 2                        # "logged in?" + one re-check


def test_verify_never_passing_does_not_save(harness, capsys):
    prompts = []
    code = tl.terminal_login("linkedin", verify=lambda _p: False,
                             playwright_factory=harness["factory"], prompt=prompts.append)
    assert code == 1
    assert harness["ctx"].saved is None and harness["ctx"].closed
    assert len(prompts) == 1 + (tl._VERIFY_TRIES - 1)   # no prompt after the last check
    assert "not saving a broken session" in capsys.readouterr().out


def test_save_failure_returns_1_and_closes(harness, capsys):
    harness["save_error"] = RuntimeError("browser closed")
    code = tl.terminal_login("tasker", playwright_factory=harness["factory"], prompt=lambda _m: "")
    assert code == 1 and harness["ctx"].closed
    assert "Could not save session" in capsys.readouterr().out


def test_unknown_session_name():
    with pytest.raises(KeyError):
        tl.terminal_login("nope")


# ── the scripts wire the right session ───────────────────────────────────────

def _load(script):
    spec = importlib.util.spec_from_file_location(script, _SCRIPTS / f"{script}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("script,name,user_env,url", [
    ("104_login", "tw104", "TW104_USERNAME", None),
    ("shopee_login", "shopee", "SHOPEE_USERNAME", None),
    ("linkedin_login", "linkedin", "LINKEDIN_USERNAME", None),
    ("tasker_login", "tasker", "TASKER_USERNAME", None),
])
def test_login_scripts_delegate_to_their_session(monkeypatch, script, name, user_env, url):
    mod = _load(script)
    seen = {}
    monkeypatch.setattr(mod, "terminal_login", lambda n, **kw: seen.update(name=n, **kw) or 0)
    monkeypatch.setenv(user_env, "0912345678")
    assert mod.main() == 0
    assert seen["name"] == name and callable(seen["fill"])
    assert seen.get("login_url") == url
    assert tl.get_spec(name) is not None


def test_tasker_email_accounts_use_the_legacy_login(monkeypatch):
    mod = _load("tasker_login")
    seen = {}
    monkeypatch.setattr(mod, "terminal_login", lambda n, **kw: seen.update(kw) or 0)
    monkeypatch.setenv("TASKER_USERNAME", "me@example.com")
    mod.main()
    assert seen["login_url"].endswith("/auth/legacy")


def test_linkedin_requires_a_positive_marker_before_saving():
    mod = _load("linkedin_login")
    from src.automation.tools.linkedin_apply_tool import _AUTHED_SELECTORS
    assert mod._looks_logged_in(_Page(fields={_AUTHED_SELECTORS[0]})) is True
    assert mod._looks_logged_in(_Page()) is False


def test_confirm_unverified_lets_the_operator_save(harness):
    answers = iter(["", "", "", "y"])              # Enter, 2 re-checks, "save anyway?" → y
    code = tl.terminal_login("tasker", verify=lambda _p: False, confirm_unverified=True,
                             playwright_factory=harness["factory"],
                             prompt=lambda _m: next(answers, ""))
    assert code == 0 and harness["ctx"].saved


def test_confirm_unverified_declined_does_not_save(harness, capsys):
    code = tl.terminal_login("tasker", verify=lambda _p: False, confirm_unverified=True,
                             playwright_factory=harness["factory"], prompt=lambda _m: "n")
    assert code == 1 and harness["ctx"].saved is None and harness["ctx"].closed
    assert "Not saved" in capsys.readouterr().out


@pytest.mark.parametrize("site,session", [("au", "seek"), ("sg", "jobstreet")])
def test_seek_login_uses_the_site_session_and_url(monkeypatch, site, session):
    mod = _load("seek_login")
    seen = {}
    monkeypatch.setattr(mod, "terminal_login", lambda n, **kw: seen.update(name=n, **kw) or 0)
    assert mod.main(["--site", site]) == 0
    info = mod.site_info(mod.resolve_site(site))
    assert seen["name"] == session == info["session"]
    assert seen["login_url"] == f"{info['base']}/oauth/login?returnUrl=%2F"
    assert seen["confirm_unverified"] is True and seen["verify"] is mod._seek_logged_in
    assert tl.get_spec(session).state_env == info["state_env"]


def test_seek_login_rejects_an_unknown_site(capsys):
    assert _load("seek_login").main(["--site", "xx"]) == 2
