"""
One-time interactive login for the LinkedIn Easy Apply automation.

LinkedIn guards login with 2FA / CAPTCHA / device checks, so we log in ONCE in a
real (headed) browser and persist the session (cookies). The linkedin_apply
automation then reuses that session on every run — the same pattern as the 104 /
Shopee / tasker.com.tw scripts.

Usage:
    uv run playwright install chromium      # first time only
    uv run python scripts/linkedin_login.py

A Chromium window opens at linkedin.com/login. Log in manually (complete any
CAPTCHA / 2FA), and once you can see your feed, return to the terminal and press
Enter. The session is written to LINKEDIN_STORAGE_STATE
(default: data/linkedin_state.json).
"""
import os
import sys

from dotenv import load_dotenv

from src.automation.terminal_login import prefill, terminal_login

load_dotenv()


def _looks_logged_in(page) -> bool:
    """True only when an authenticated marker is positively found. Unlike the
    tool's lenient mid-run _looks_logged_out, the login script must only save on
    explicit confirmation."""
    from src.automation.tools.linkedin_apply_tool import _AUTHED_SELECTORS
    try:
        return any(page.locator(sel).count() > 0 for sel in _AUTHED_SELECTORS)
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    user, pw = os.getenv("LINKEDIN_USERNAME", ""), os.getenv("LINKEDIN_PASSWORD", "")
    return terminal_login(
        "linkedin",
        fill=lambda page: prefill(page, ("#username, input[name='session_key']",),
                                  "#password, input[name='session_password']", user, pw),
        verify=_looks_logged_in,
        locale="en-US",
        challenge="CAPTCHA / 2FA",
        done_hint="you can see your feed",
    )


if __name__ == "__main__":
    sys.exit(main())
