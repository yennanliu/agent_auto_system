"""LinkedIn session plumbing: the site URLs, the logged-out check, and the paced page
open that stops every run when LinkedIn refuses. Split out of ``linkedin_apply_tool``.
"""
from collections.abc import Callable

from src.jobapply.tools import linkedin_pacing as pacing

_BASE = "https://www.linkedin.com"


# LinkedIn moved job search to /jobs/search-results/ (Nov 2026, "AI search"
# UI); the old /jobs/search/ now redirects there and drops `location=`.
_SEARCH = _BASE + "/jobs/search-results/"


_JOB_VIEW = _BASE + "/jobs/view/"


# ── session / auth ───────────────────────────────────────────────────────────

_LOGIN_URL_MARKERS = ("/login", "/authwall", "/checkpoint", "/uas/login", "/signup")


_AUTHED_SELECTORS = (
    "img.global-nav__me-photo", ".global-nav__me", "a[href*='/feed/']",
    "input.jobs-search-box__text-input", ".jobs-search-results-list",
)


def _looks_logged_out(page) -> bool:
    """Positive login signals beat LinkedIn's ever-present marketing header. We
    only declare "logged out" when an auth wall is actually showing."""
    try:
        if any(m in (page.url or "") for m in _LOGIN_URL_MARKERS):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        for sel in _AUTHED_SELECTORS:
            if page.locator(sel).count() > 0:
                return False
    except Exception:  # noqa: BLE001
        pass
    try:
        loc = page.locator("a:has-text('Sign in'), button:has-text('Sign in')")
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:  # noqa: BLE001
        return False


def _open(page, url: str, log: Callable) -> None:
    """Load a LinkedIn page within the shared request budget. Raises
    pacing.LinkedInStop when LinkedIn must be left alone."""
    pacing.spend(log, sleep=lambda secs: page.wait_for_timeout(secs * 1000))
    # Chrome turns ANY empty-bodied error (404 as well as 429 / 999) into the same
    # goto exception, so the real status is read from the response itself.
    statuses: list[int] = []

    def note(resp) -> None:
        try:
            if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                statuses.append(resp.status)
        except Exception:  # noqa: BLE001 — e.g. a response without a frame
            pass

    page.on("response", note)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    finally:
        page.remove_listener("response", note)
        for status in statuses:
            pacing.stop_if_throttled(status)


def _stop_if_refused(page) -> None:
    """Raise pacing.LinkedInStop when the loaded page is a restriction notice or
    a login wall instead of what was asked for."""
    pacing.stop_if_restricted(page)
    if any(m in (page.url or "") for m in _LOGIN_URL_MARKERS):
        raise pacing.LinkedInStop("LinkedIn ended the session (login page shown)")
