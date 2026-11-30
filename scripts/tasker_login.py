"""
One-time interactive login for the tasker.com.tw auto-apply automation.

tasker.com.tw is a JS-rendered SPA whose login is phone-based and frequently
guarded by captcha / SMS-OTP, so we log in ONCE in a real (headed) browser and
persist the session. The tasker_apply automation then reuses that session
headlessly on every run.

Usage:
    uv run playwright install chromium      # first time only
    uv run python scripts/tasker_login.py

A Chromium window opens at tasker.com.tw/auth/login (/auth/legacy when
TASKER_USERNAME is an e-mail). Log in manually (complete any captcha / OTP).
Once you can see your account, return to the terminal and press Enter. The
session is written to TASKER_STORAGE_STATE (default: data/tasker_state.json).
"""
import os
import sys

from dotenv import load_dotenv

from src.automation.terminal_login import prefill, terminal_login

load_dotenv()

_LEGACY_LOGIN_URL = "https://www.tasker.com.tw/auth/legacy"  # e-mail (not phone) accounts
_USER_SELECTORS = (
    'input[type="email"]', 'input[name*="account" i]', 'input[name*="email" i]',
    'input[name*="phone" i]', 'input[name*="mobile" i]',
    'input[placeholder*="帳號"]', 'input[placeholder*="信箱"]',
    'input[placeholder*="手機"]', 'input[placeholder*="電話"]',
)


def main() -> int:
    user, pw = os.getenv("TASKER_USERNAME", ""), os.getenv("TASKER_PASSWORD", "")
    return terminal_login(
        "tasker",
        fill=lambda page: prefill(page, _USER_SELECTORS, 'input[type="password"]', user, pw),
        login_url=_LEGACY_LOGIN_URL if "@" in user else None,
    )


if __name__ == "__main__":
    sys.exit(main())
