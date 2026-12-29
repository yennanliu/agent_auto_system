"""Create a personal API token (``Authorization: Bearer aas_…``) for a user.

Runs on the server host with direct DB access (same ``DATABASE_URL`` as the app),
so it needs no login. The plain token is printed ONCE; only its hash is stored.

    uv run python scripts/create_api_token.py --user admin --name laptop-claude
    uv run python scripts/create_api_token.py --user alice --name ci --scopes read --expires-days 30

Scopes: ``read`` (GET endpoints) and ``run`` (create/trigger/cancel jobs and runs).
List / revoke tokens from a browser session: ``GET /api/tokens``,
``DELETE /api/tokens/{id}``. See doc/mcp-server-design.md §4.1.
"""

import argparse
import sys

from sqlmodel import Session, select

from src import api_tokens
from src.database import get_engine, init_db
from src.models import User


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--user", required=True, help="username that owns the token")
    ap.add_argument("--name", required=True, help="label, e.g. laptop-claude")
    ap.add_argument("--scopes", default="read,run",
                    help="comma-separated (default: read,run). Add run:external to let "
                         "this token submit for real (apply runs with dry_run=false)")
    ap.add_argument("--expires-days", type=int, default=None, help="optional expiry")
    args = ap.parse_args(argv)

    init_db()
    with Session(get_engine()) as s:
        user = s.exec(select(User).where(User.username == args.user)).first()
        if user is None or not user.is_active:
            print(f"error: no active user {args.user!r}", file=sys.stderr)
            return 1
        try:
            row, plain = api_tokens.create(
                s, user, args.name, args.scopes, expires_days=args.expires_days
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    print(f"Created token #{row.id} '{row.name}' for {args.user} "
          f"(scopes: {', '.join(api_tokens.token_scopes(row))}"
          f"{', expires ' + row.expires_at.isoformat() if row.expires_at else ''}).")
    print("Store it now; it is not shown again:\n")
    print(plain)
    return 0


if __name__ == "__main__":
    sys.exit(main())
