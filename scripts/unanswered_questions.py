"""Required questions your past apply runs couldn't answer, and a way to answer
them once for every later run. Reads the local database; contacts nobody.

    uv run python scripts/unanswered_questions.py report [--limit 30]
    uv run python scripts/unanswered_questions.py template   # writes data/unanswered_questions.txt
    uv run python scripts/unanswered_questions.py save       # filled-in lines → data/default_answers.txt

``--user <name>`` counts only that user's runs. Saved answers go to the server's
one default-answers file (``ATS_DEFAULT_ANSWERS_FILE``), used by every user's runs.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlmodel import Session, select  # noqa: E402

from src.automation.tools import unanswered as un  # noqa: E402
from src.automation.tools.ats_common import DEFAULT_ANSWERS_PATH, default_answers  # noqa: E402
from src.models import Run, User  # noqa: E402

FORM_PATH = "data/unanswered_questions.txt"


def load_results(user: str = ""):
    from src.database import engine
    with Session(engine) as db:
        query = select(Run.result).where(Run.result.contains('"unanswered"')
                                         | Run.result.contains('"applied"')).order_by(Run.id)
        if user:
            uid = db.exec(select(User.id).where(User.username == user)).first()
            if uid is None:
                raise SystemExit(f"No user '{user}'")
            query = query.where(Run.user_id == uid)
        for text in db.exec(query):
            try:
                yield json.loads(text)
            except ValueError:
                continue


def private_write(path: str, text: str, mode: str) -> None:
    """Personal data: readable by the owner only."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode == "a" else os.O_EXCL)
    with os.fdopen(os.open(path, flags, 0o600), mode, encoding="utf-8") as fh:
        fh.write(text)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=("report", "template", "save"))
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--user", default="")
    ap.add_argument("--file", default=FORM_PATH, help="the form to write / read")
    args = ap.parse_args()

    if args.action == "save":
        answers_path = os.getenv("ATS_DEFAULT_ANSWERS_FILE", DEFAULT_ANSWERS_PATH)
        try:
            filled = Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            raise SystemExit(f"Can't read {args.file} ({exc}); run 'template' first") from exc
        old = Path(answers_path).read_text(encoding="utf-8") if os.path.exists(answers_path) else ""
        new = un.new_answers(filled, old)
        if new:
            lead = "\n" if old and not old.endswith("\n") else ""
            private_write(answers_path, lead + "".join(f"{k}: {v}\n" for k, v in new), "a")
        print(f"Saved {len(new)} new answer(s) to {answers_path}")
        return 0

    rows = un.rank(load_results(args.user), default_answers())
    if args.action == "template":
        if os.path.exists(args.file):
            raise SystemExit(f"{args.file} already exists; save or move it first")
        private_write(args.file, un.template([r for r in rows if r["keyword"]][:args.limit]), "w")
        print(f"Wrote {args.file}: fill in the answers, then run 'save'")
        return 0
    print(f"{len(rows)} unanswered question(s) in past runs. 'Only' = jobs missing nothing else.\n")
    print("Only  Jobs  Question")
    for r in rows[:args.limit]:
        note = "" if r["keyword"] else "  [too short to save safely: use the run form's own field]"
        print(f"{r['unlocks']:>4}  {r['jobs']:>4}  {r['question'][:110]}{note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
