"""Human-in-the-loop CAPTCHA after Submit: the run waits for the person at the
headed window and never solves the challenge itself; an unconfirmed submit
leaves a screenshot. Fake page, no browser."""
import pytest

from src.automation.tools import ats_apply_tool as ats
from src.automation.tools import ats_common as common


class _Text:
    def __init__(self, page, txt):
        self.page, self.txt = page, txt

    @property
    def first(self):
        return self

    def is_visible(self):
        return self.page.confirmed and self.txt == "Thank you for applying"


class _Button:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    def count(self):
        return 1

    def is_visible(self):
        return True

    def click(self, timeout=None):
        self.page.clicked = True


class FakePage:
    """Shows a CAPTCHA from Submit on; ``solve_at`` ms later the 'person'
    solves it and the board confirms (None = never solved)."""
    url = "https://jobs.example/apply"

    def __init__(self, captcha="reCAPTCHA", solve_at=None):
        self.captcha, self.solve_at = captcha, solve_at
        self.clicked, self.confirmed, self.clock, self.shots = False, False, 0, []

    def wait_for_timeout(self, ms):
        self.clock += ms
        if self.solve_at is not None and self.clicked and self.clock >= self.solve_at:
            self.confirmed, self.captcha = True, ""

    def evaluate(self, script, *a):
        if "iframe[src]" in script:
            return self.captcha if self.clicked else ""
        return []

    def locator(self, sel):
        return _Button(self)

    def get_by_text(self, txt, exact=False):
        return _Text(self, txt)

    def screenshot(self, path, full_page=False):
        self.shots.append(path)
        open(path, "wb").close()

    def inner_text(self, sel):
        return "Please verify you are human"


def _submit(page, logs):
    return ats.submit_and_confirm(
        page, {"platform": "ashby", "token": "openai", "job_id": "j1"}, {}, dry_run=False,
        label="Ashby", submit_selectors=["button"], success_texts=("Thank you for applying",),
        log=logs.append)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("ATS_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("ATS_HEADLESS", "0")
    monkeypatch.setenv("ATS_CAPTCHA_WAIT_S", "180")


def test_waits_for_the_person_to_solve_it_then_confirms():
    page, logs = FakePage(solve_at=60_000), []      # solved after a minute
    entry = _submit(page, logs)
    assert entry["status"] == "submitted" and entry["submitted"] is True
    assert any(m.startswith("⏸") and "solve it in the browser window" in m for m in logs)
    assert page.clock < 70_000                        # stopped polling once confirmed


def test_unsolved_challenge_is_unconfirmed_with_evidence(monkeypatch):
    monkeypatch.setenv("ATS_CAPTCHA_WAIT_S", "30")
    page, logs = FakePage(solve_at=None), []
    entry = _submit(page, logs)
    assert entry["status"] == "unconfirmed" and entry["submitted"] is False
    assert "reCAPTCHA challenge after Submit was not solved" in entry["reason"]
    assert entry["evidence"].endswith(".png") and page.shots
    txt = entry["evidence"][:-4] + ".txt"
    assert "verify you are human" in open(txt, encoding="utf-8").read()
    assert page.clock <= 32_000                       # bounded by ATS_CAPTCHA_WAIT_S


@pytest.mark.parametrize("env", [{"ATS_HEADLESS": "1"}, {"ATS_CAPTCHA_WAIT_S": "0"}])
def test_headless_or_off_does_not_wait(monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    page, logs = FakePage(solve_at=60_000), []
    entry = _submit(page, logs)
    assert entry["status"] == "unconfirmed" and page.clock <= 1_000
    assert not any(m.startswith("⏸") for m in logs)


def test_no_captcha_keeps_the_old_timeout_and_saves_evidence():
    page, logs = FakePage(captcha="", solve_at=None), []
    entry = _submit(page, logs)
    assert entry["status"] == "unconfirmed" and page.clock == 20_000
    assert "challenge" not in entry["reason"] and entry.get("evidence")


def test_solved_but_board_silent_gives_up_after_20s():
    page, logs = FakePage(solve_at=None), []
    page.wait_for_timeout = (lambda ms, p=page: (setattr(p, "clock", p.clock + ms),
                             p.clock >= 5_000 and setattr(p, "captcha", "")))
    entry = _submit(page, logs)
    assert entry["status"] == "unconfirmed" and page.clock <= 27_000


def test_captcha_challenge_never_raises_and_only_returns_str():
    class Boom:
        def evaluate(self, *_a):
            raise RuntimeError("navigated")

    class Weird:
        def evaluate(self, *_a):
            return object()
    assert common.captcha_challenge(Boom()) == "" and common.captcha_challenge(Weird()) == ""


def test_save_evidence_never_raises():
    class Broken:
        url = "x"

        def screenshot(self, **_k):
            raise RuntimeError("closed")
    assert common.save_evidence(Broken(), "a/b") == ""
