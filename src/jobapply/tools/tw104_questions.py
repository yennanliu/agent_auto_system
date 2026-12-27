"""公司提問 — the employer's own questions on a 104 application form.

A form with a required question left blank is refused by 104 when 確認送出 is
clicked: the page stays where it is, and the run used to record a "submitted but
unconfirmed" application that was in fact never sent (187 of them, found by the
reconcile pass of 2026-12-27). So the questions are read before the click and
answered from the candidate's saved answers (``data/default_answers.txt``,
``keyword: answer``) and, when the run has one, by ``answer_fn`` — the grounded
screening answerer the ATS flows use, which declines rather than invent. A
required question still without an answer skips the job — never a guess — and is
reported in ``unanswered`` so it can be answered once.
"""
from collections.abc import Callable

from src.jobapply.core.profile import default_answers

MAX_TEXT = 250  # 104's limit on a short-answer question

_BLOCKS = ".apply-popup__body .question > div"

# One entry per question block. A choice question's options are its <label>s.
_READ_JS = r"""
(sel) => Array.from(document.querySelectorAll(sel)).map((q, index) => {
  const subject = q.querySelector('.subject');
  const required = !!(subject && subject.querySelector('sup'));
  const label = (subject ? subject.innerText : '')
    .replace(/\*\s*$/, '').replace(/^\s*\d+\.\s*/, '').replace(/\s+/g, ' ').trim();
  const options = Array.from(q.querySelectorAll('label'))
    .map(l => (l.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
  const kind = q.querySelector('textarea, input[type=text]') ? 'text'
    : q.querySelector('input[type=checkbox]') ? 'multi'
    : q.querySelector('input[type=radio]') ? 'choice' : 'unknown';
  return {index, label, required, kind, options};
}).filter(q => q.label)
"""


def read_questions(popup) -> list[dict]:
    """The form's 公司提問 as ``{index, label, required, kind, options}``; [] when
    there are none or the form cannot be read (the run then behaves as before)."""
    try:
        found = popup.evaluate(_READ_JS, _BLOCKS)
    except Exception:  # noqa: BLE001 — a fake page / a form that never rendered
        return []
    return [q for q in found if isinstance(q, dict)] if isinstance(found, list) else []


def _saved(label: str, saved: list[tuple[str, str]]) -> str | None:
    low = label.lower()
    return next((ans for kw, ans in saved if kw and kw.lower() in low), None)


def _option(options: list[str], answer: str) -> str | None:
    want = answer.strip().casefold()
    return next((o for o in options if o.strip().casefold() == want), None)


def plan(questions: list[dict], saved: list[tuple[str, str]],
         ask: Callable[[str, str, list[str]], str] | None = None) -> tuple[list[dict], list[str]]:
    """(answers to fill, labels of required questions we cannot answer). A choice
    is answered only by an answer that is one of its options, word for word.
    ``ask(label, kind, options) -> str`` is consulted for a required text or
    choice question the saved answers miss; "" means it declined."""
    answers: list[dict] = []
    unanswered: list[str] = []
    for q in questions:
        ans = _saved(q["label"], saved)
        if ans is None and ask is not None and q["required"] and q["kind"] in ("text", "choice"):
            try:
                ans = ask(q["label"], "select" if q["kind"] == "choice" else "text",
                          q["options"]) or None
            except Exception:  # noqa: BLE001 — a failing answerer is a declined answer
                ans = None
        value = None
        if ans is not None and q["kind"] == "text":
            value = ans.strip()[:MAX_TEXT] or None
        elif ans is not None and q["kind"] == "choice":
            value = _option(q["options"], ans)
        elif ans is not None and q["kind"] == "multi":
            picks = [_option(q["options"], part) for part in ans.split(",") if part.strip()]
            value = picks if picks and all(picks) else None
        if value is not None:
            answers.append({**q, "value": value})
        elif q["required"]:
            unanswered.append(q["label"])
    return answers, unanswered


def fill(popup, answers: list[dict]) -> None:
    for a in answers:
        block = popup.locator(_BLOCKS).nth(a["index"])
        if a["kind"] == "text":
            block.locator("textarea, input[type=text]").first.fill(a["value"])
            continue
        for option in ([a["value"]] if a["kind"] == "choice" else a["value"]):
            block.locator("label").filter(has_text=option).first.click(timeout=4000)


def answer_company_questions(popup, log: Callable[[str], None],
                             saved: list[tuple[str, str]] | None = None,
                             ask: Callable[[str, str, list[str]], str] | None = None) -> list[str]:
    """Answer the form's 公司提問 (see ``plan``). Returns the required questions
    left unanswered: when not empty nothing was filled and the caller must not
    send the application."""
    questions = read_questions(popup)
    if not questions:
        return []
    answers, unanswered = plan(questions, default_answers() if saved is None else saved, ask)
    if unanswered:
        return unanswered
    fill(popup, answers)
    if answers:
        log(f"  · 公司提問: answered {len(answers)} of {len(questions)}")
    return []
