"""
One-time interactive login for the 104.com.tw auto-apply automation.

104 guards password login with captcha / SMS-OTP / device checks, so we log in
ONCE in a real (headed) browser and persist the session (cookies). The
tw104_apply automation then reuses that session headlessly on every run — the
same pattern as the Shopee / tasker.com.tw scripts.

Usage:
    uv run playwright install chromium      # first time only
    uv run python scripts/104_login.py

A Chromium window opens at 104.com.tw. Log in manually (complete any captcha /
OTP), and once you can see your account (我的104), return to the terminal and
press Enter. The session is written to TW104_STORAGE_STATE
(default: data/tw104_state.json).
"""
import os
import sys

from dotenv import load_dotenv

from src.automation.terminal_login import prefill, terminal_login

load_dotenv()

_USER_SELECTORS = (
    'input[name="identity"]', 'input[name*="account" i]', 'input[name*="email" i]',
    'input[type="email"]', 'input[name*="username" i]',
    'input[placeholder*="身分證"]', 'input[placeholder*="帳號"]',
    'input[placeholder*="Email" i]',
)


def main() -> int:
    user, pw = os.getenv("TW104_USERNAME", ""), os.getenv("TW104_PASSWORD", "")
    return terminal_login(
        "tw104",
        fill=lambda page: prefill(page, _USER_SELECTORS, 'input[type="password"]', user, pw),
        done_hint="you can see your account (我的104)",
    )


if __name__ == "__main__":
    sys.exit(main())
