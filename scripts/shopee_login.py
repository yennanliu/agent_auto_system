"""
One-time interactive login for the Shopee seller-scraper automation.

Shopee blocks headless password logins with captcha / SMS-OTP / device checks,
so we log in ONCE in a real (headed) browser and persist the session. The
shopee_seller_scraper tool then reuses that session headlessly on every run.

Usage:
    uv run playwright install chromium      # first time only
    uv run python scripts/shopee_login.py

A Chromium window opens at shopee.tw. Log in manually (complete any captcha /
OTP), and once you can see your account, return to the terminal and press Enter.
The session is written to SHOPEE_STORAGE_STATE (default: data/shopee_state.json).
"""
import os
import sys

from dotenv import load_dotenv

from src.automation.terminal_login import prefill, terminal_login

load_dotenv()


def main() -> int:
    user, pw = os.getenv("SHOPEE_USERNAME", ""), os.getenv("SHOPEE_PASSWORD", "")
    return terminal_login(
        "shopee",
        fill=lambda page: prefill(page, ('input[name="loginKey"]',), 'input[name="password"]',
                                  user, pw, timeout=8000),
    )


if __name__ == "__main__":
    sys.exit(main())
