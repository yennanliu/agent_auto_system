"""Check 104 for the applications the ledger holds as "pending" (submitted, never
confirmed). Read-only on 104: opens each job page and reads its apply button.

    uv run python scripts/tw104_reconcile.py                  # report only
    uv run python scripts/tw104_reconcile.py --write          # confirm the ones 104 shows as 已應徵
    uv run python scripts/tw104_reconcile.py --write --release  # also free the ones 104 never got
    uv run python scripts/tw104_reconcile.py --limit 20

Then `uv run python -m src.jobapply.tracker` to refresh the Applications page.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.jobapply.tools.tw104_reconcile import reconcile  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--write", action="store_true", help="mark the confirmed ones applied in the ledger")
    ap.add_argument("--release", action="store_true",
                    help="with --write: drop the ones 104 never received, so a later run may apply again")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if args.release and not args.write:
        ap.error("--release needs --write")
    result = reconcile(write=args.write, release=args.release, limit=args.limit, log=print)
    if result.get("error"):
        print(f"Error: {result['error']}")
        return 1
    print(f"\n{result['pending']} pending: " + (", ".join(
        f"{n} {state}" for state, n in sorted(result["counts"].items())) or "none read"))
    if args.write:
        print(f"Ledger: {result.get('confirmed', 0)} confirmed, {result.get('released', 0)} released")
    for job_id, state in result["states"].items():
        if state == "not_applied":
            print(f"  never received: https://www.104.com.tw/job/{job_id}")
    if result["stopped"]:
        print(result["stopped"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
