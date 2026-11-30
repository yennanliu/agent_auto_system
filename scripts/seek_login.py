"""
One-time interactive login for the Seek / JobStreet Quick Apply automation
(seek_apply).

Seek AU / NZ and JobStreet SG / MY / PH / ID run on one platform but are
separate logins, so there are two saved sessions:

    --site au | nz             → SEEK_STORAGE_STATE      (default data/seek_state.json)
    --site sg | my | ph | id   → JOBSTREET_STORAGE_STATE (default data/jobstreet_state.json)

Usage:
    uv run playwright install chromium        # first time only
    uv run python scripts/seek_login.py --site au

A Chrome window opens on the market's sign-in page (a persistent profile under
data/, so Cloudflare's check is remembered between logins). Sign in by hand —
e-mail code / password / Google, whatever your account uses — and once you see
your name in the header, come back here and press Enter. The session is saved
under data/ (git-ignored); seek_apply reuses it on every run. Nothing is ever
applied to from this script.
"""
import argparse
import sys

from dotenv import load_dotenv

from src.automation.browser_session import _seek_logged_in
from src.automation.terminal_login import terminal_login
from src.automation.tools.seek_apply_tool import SITES, resolve_site, site_info

load_dotenv()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--site", default="au", help=f"market: {', '.join(SITES)} (default au)")
    args = ap.parse_args(argv)
    code = resolve_site(args.site)
    if code is None:
        print(f"Unknown site '{args.site}' — use one of: {', '.join(SITES)}")
        return 2
    info = site_info(code)
    # The sign-in check is not verified against a live account yet, so when it
    # can't confirm the login the operator decides whether to save.
    return terminal_login(
        info["session"],
        login_url=f"{info['base']}/oauth/login?returnUrl=%2F",
        verify=_seek_logged_in,
        confirm_unverified=True,
        locale="en-US",
        challenge="'verify you are human' check",
        done_hint="the header shows your name",
    )


if __name__ == "__main__":
    sys.exit(main())
