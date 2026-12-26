"""Browser plumbing shared by the apply tools: the stealth Chromium launch, visible-element
lookups, URL path checks and ``off_loop`` (run blocking work off a live event loop).
"""
import asyncio
import contextvars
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
