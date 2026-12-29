"""Terminal-driven headed login shared by ``scripts/*_login.py``.

Each storage-state automation (tasker / 104 / Shopee / LinkedIn) logs in ONCE in a
real browser and persists the Playwright ``storage_state``. The env var, default
path and login URL live in ``browser_session._SPECS``; this module runs the
operator-facing flow on top of it (open → prefill → wait for Enter → optional
verify → save), so a login script only declares its form selectors.

The UI-driven equivalent is ``browser_session.start_login`` (Admin → Sessions).
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from src.automation.browser_session import (
    get_spec,
    open_login_context,
    profile_dir,
    session_state_path,
)

_VERIFY_TRIES = 3


def prefill(page, user_selectors: Sequence[str], password_selector: str,
            username: str, password: str, timeout: int = 6000) -> bool:
    """Best-effort: type the .env credentials into the login form so the operator
    only has to solve the captcha / OTP. Fills the first visible username field
    of ``user_selectors`` and the password field; returns True if anything was
    filled. Never raises — a missing field just means manual entry."""
    if not (username and password):
        return False
    filled = False
    for sel in user_selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.fill(username, timeout=timeout)
                filled = True
                break
        except Exception:  # noqa: BLE001 — selector drift / page mid-navigation
            continue
    try:
        pw = page.locator(password_selector).first
        if pw.count() and pw.is_visible():
            pw.fill(password, timeout=timeout)
            filled = True
    except Exception:  # noqa: BLE001
        pass
    print("✓ Pre-filled credentials from .env" if filled
          else "· Could not auto-fill — please enter credentials manually")
    return filled


def _confirm_logged_in(page, label: str, verify: Callable[[object], bool],
                       challenge: str, done_hint: str, prompt: Callable[[str], str],
                       confirm_unverified: bool = False) -> bool:
    """Re-check ``verify`` up to _VERIFY_TRIES times, prompting between tries.
    Snapshotting a logged-OUT page produces a session that fails on every run.
    With ``confirm_unverified`` (for a check not yet proven against a live
    account) the operator may still choose to save after the last try."""
    for attempt in range(_VERIFY_TRIES):
        if verify(page):
            return True
        if attempt < _VERIFY_TRIES - 1:
            print(f"\n⚠ {label} still shows you as logged OUT. Saving now would produce a "
                  f"broken session. Finish logging in — complete any {challenge} / security "
                  f"checkpoint until {done_hint} — then press Enter to re-check.")
            prompt("Press Enter to re-check (or Ctrl-C to abort)... ")
    if confirm_unverified:
        answer = prompt("\n? Could not confirm the sign-in automatically. If the browser shows "
                        "you signed in, save anyway? [y/N] ")
        if (answer or "").strip().lower() == "y":
            return True
        print("✗ Not saved.")
        return False
    print(f"\n✗ Still logged out after {_VERIFY_TRIES} checks — not saving a broken "
          f"session. Re-run once {done_hint}.")
    return False


def terminal_login(
    name: str,
    *,
    fill: Callable[[object], object] | None = None,
    verify: Callable[[object], bool] | None = None,
    login_url: str | None = None,
    locale: str = "zh-TW",
    challenge: str = "captcha / OTP",
    done_hint: str = "you can see your account",
    confirm_unverified: bool = False,
    playwright_factory: Callable | None = None,
    prompt: Callable[[str], str] = input,
) -> int:
    """Run the headed login for session ``name`` and save its storage state.

    ``fill(page)`` prefills the form; ``verify(page)`` (optional) must return True
    before the session is saved (``confirm_unverified`` lets the operator override
    a failed check); ``login_url`` overrides the spec's URL. Returns a
    process exit code (0 saved, 1 not saved)."""
    spec = get_spec(name)
    if spec is None:
        raise KeyError(f"unknown browser session {name!r}")
    state = session_state_path(name)
    out = Path(state)
    out.parent.mkdir(parents=True, exist_ok=True)
    if playwright_factory is None:
        from playwright.sync_api import sync_playwright as playwright_factory

    with playwright_factory() as pw:
        ctx = open_login_context(pw, user_data_dir=profile_dir(name, state),
                                 locale=locale, on_progress=print)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(login_url or spec.login_url, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
            if fill:
                fill(page)

            print("\n" + "=" * 70)
            print(f"A browser window is open. Log in to {spec.label} manually")
            print(f"(handle any {challenge}). When {done_hint},")
            print("come back here and press Enter to save the session.")
            print("=" * 70)
            prompt("\nPress Enter once you are logged in... ")

            if verify and not _confirm_logged_in(page, spec.label, verify, challenge,
                                                done_hint, prompt, confirm_unverified):
                return 1
            try:
                ctx.storage_state(path=str(out))
            except Exception as exc:  # noqa: BLE001 — browser may have been closed manually
                print(f"\n✗ Could not save session (was the browser closed?): {exc}")
                return 1
            print(f"\n✓ Session saved to {out.resolve()}")
            print(f"  Make sure .env has: {spec.state_env}={state}")
            return 0
        finally:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
