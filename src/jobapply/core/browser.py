"""Browser plumbing shared by the apply tools: the stealth Chromium launch, the wait for a
person to solve a post-Submit CAPTCHA (never solved by code), visible-element
lookups, URL path checks and ``off_loop`` (run blocking work off a live event loop).
"""
import asyncio
import contextvars
import os
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor


def noop(_msg: str) -> None:
    pass


def off_loop(fn: Callable, *args):
    """Call ``fn(*args)`` on a loop-free worker thread when an asyncio loop is
    running here. Playwright's sync API keeps one alive, and crewai's sync
    kickoff refuses to run inside a running loop — so the LLM callbacks
    (relevance gate / screening answers) must not run on this thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return fn(*args)
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, fn, *args).result()


def url_path_has(url: str, segments: tuple[str, ...]) -> bool:
    """True when the URL's path contains one of ``segments`` as a whole path
    segment: "/acme/123/thanks" has "thanks"; "/thanksgiving-co/123" does not."""
    from urllib.parse import urlparse
    parts = [p for p in urlparse(url or "").path.split("/") if p]
    return any(seg in parts for seg in segments)


# ── browser helpers ──────────────────────────────────────────────────────────

# ATS forms carry invisible reCAPTCHA / hCaptcha, which scores headless or
# automation-flagged browsers low and silently rejects the submission. Real
# Chrome, headed, by default.
STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]


STEALTH_IGNORE = ["--enable-automation"]


def launch_browser(pw, headless: bool):
    try:
        return pw.chromium.launch(channel="chrome", headless=headless,
                                  args=STEALTH_ARGS, ignore_default_args=STEALTH_IGNORE)
    except Exception:  # noqa: BLE001 — Chrome not installed / not launchable
        return pw.chromium.launch(headless=headless, args=STEALTH_ARGS)


def page_alive(browser, page) -> bool:
    """False once the browser crashed or the page / its window was closed —
    in a headed run the person at the screen can close the window."""
    try:
        return browser.is_connected() is True and page.is_closed() is False
    except Exception:  # noqa: BLE001 — a dead driver can raise here too
        return False


def close_quietly(browser) -> None:
    try:
        browser.close()
    except Exception:  # noqa: BLE001 — already gone
        pass


# ── human-in-the-loop CAPTCHA ────────────────────────────────────────────────
# Some boards (OpenAI's Ashby: reCAPTCHA Enterprise) answer the Submit click of
# an automated browser with an image challenge. A CAPTCHA is NEVER solved or
# bypassed by code: in a headed run the person at the screen is asked to solve
# it, and the run waits for them (ATS_CAPTCHA_WAIT_S, default 180 s; 0 = off).

# A challenge is "shown" when its frame is laid out on screen: reCAPTCHA keeps
# its bframe parked at top:-10000px / visibility:hidden until it challenges.
_CAPTCHA_JS = r"""
() => {
  const kinds = [
    ['reCAPTCHA', f => /recaptcha/.test(f.src) && /bframe/.test(f.src)],
    ['hCaptcha', f => /hcaptcha/.test(f.src) && /frame=challenge/.test(f.src)],
    ['Turnstile', f => /challenges\.cloudflare\.com/.test(f.src)],
    ['DataDome', f => /captcha-delivery\.com/.test(f.src)],
  ];
  const shown = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 30 || r.height < 30 || r.bottom < 0 || r.top > innerHeight + 2000) return false;
    for (let e = el; e; e = e.parentElement) {
      const st = getComputedStyle(e);
      if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return false;
    }
    return true;
  };
  for (const f of document.querySelectorAll('iframe[src]'))
    for (const [name, test] of kinds) if (test(f) && shown(f)) return name;
  return '';
}
"""


def captcha_challenge(page) -> str:
    """The CAPTCHA asking for a human on the page right now ("reCAPTCHA",
    "hCaptcha", "Turnstile", "DataDome"), or "" — never raises."""
    try:
        kind = page.evaluate(_CAPTCHA_JS)
    except Exception:  # noqa: BLE001 — page navigated / closed mid-check
        return ""
    return kind if isinstance(kind, str) else ""


def headless_run() -> bool:
    return os.getenv("ATS_HEADLESS", os.getenv("GREENHOUSE_HEADLESS", "0")) == "1"


def _human_wait_s(env: str) -> int:
    """Seconds to wait for a person at the browser window; 0 when off or
    headless (nobody can see it)."""
    if headless_run():
        return 0
    try:
        return max(0, int(os.getenv(env, "180")))
    except ValueError:
        return 180


def captcha_wait_s() -> int:
    """Seconds to wait for a person to solve a challenge."""
    return _human_wait_s("ATS_CAPTCHA_WAIT_S")


def code_wait_s() -> int:
    """Seconds to wait for a person to type an e-mailed security code."""
    return _human_wait_s("ATS_CODE_WAIT_S")


def wait_for_human(page, done, kind: str, jid: str, log=lambda _m: None) -> bool:
    """A challenge (``kind``) appeared after Submit: ask the person at the
    screen to solve it and poll ``done()`` (the board's confirmation, or any
    other terminal state) until it is true, the challenge has been gone for 20 s
    without one (solved, but the board still said nothing), or the wait runs
    out. Returns ``done()``'s last answer. Off / headless → returns at once."""
    wait = captcha_wait_s()
    if not wait:
        log(f"⚠ {jid}: {kind} challenge after Submit — "
            + ("headless run, nobody can solve it (run headed: ATS_HEADLESS=0)"
               if headless_run() else "ATS_CAPTCHA_WAIT_S=0, not waiting"))
        return bool(done())
    log(f"⏸ {jid}: {kind} challenge after Submit — solve it in the browser window "
        f"(waiting up to {wait} s; the run never solves a CAPTCHA itself)")
    gone = 0.0
    for _ in range(wait):
        page.wait_for_timeout(1000)
        if done():
            return True
        gone = 0.0 if captcha_challenge(page) else gone + 1
        if gone >= 20:
            break
    log(f"⚠ {jid}: {kind} — no confirmation after the wait")
    return bool(done())


def wait_for_code(page, confirmed, jid: str, log=lambda _m: None) -> bool:
    """The board e-mailed a security code after Submit: keep its page open so
    the person at the screen can type the code there, and poll ``confirmed()``
    until it is true or the wait runs out. The run never reads the mailbox or
    types a code itself. Off / headless → returns False at once.

    Never raises (a closed window is a "no"): Submit was already clicked, so the
    caller must get to record the job as pending."""
    wait = code_wait_s()
    if not wait:
        return False
    log(f"⏸ {jid}: security code e-mailed — type it in the browser window and submit "
        f"(waiting up to {wait} s)")
    try:
        for _ in range(wait):
            page.wait_for_timeout(1000)
            if confirmed():
                return True
    except Exception:  # noqa: BLE001 — window closed while waiting
        pass
    return False


def save_evidence(page, jid: str) -> str:
    """Screenshot + visible text of the page as it was left (an unconfirmed
    submit), under ATS_EVIDENCE_DIR (default data/screenshots/unconfirmed,
    git-ignored). Returns the screenshot path, "" on any failure."""
    try:
        folder = os.getenv("ATS_EVIDENCE_DIR", "data/screenshots/unconfirmed")
        os.makedirs(folder, exist_ok=True)
        stem = os.path.join(folder, re.sub(r"[^A-Za-z0-9_-]+", "_", jid)[:120]
                            + time.strftime("_%Y%m%d-%H%M%S"))
        page.screenshot(path=stem + ".png", full_page=True)
        with open(stem + ".txt", "w", encoding="utf-8") as fh:
            fh.write(f"{page.url}\n\n{page.inner_text('body')[:20000]}")
        return stem + ".png"
    except Exception:  # noqa: BLE001 — evidence must never cost the run
        return ""


def first_visible(page, selectors: list[str]):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def visible_text(page, texts) -> str | None:
    for txt in texts:
        try:
            if page.get_by_text(txt, exact=False).first.is_visible():
                return txt
        except Exception:  # noqa: BLE001
            continue
    return None
