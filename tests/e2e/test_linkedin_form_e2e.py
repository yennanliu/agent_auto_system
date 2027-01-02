"""End-to-end: the whole Easy Apply funnel over a local imitation of LinkedIn's
dialog, in real Chromium (``page.set_content``; nothing leaves this machine).

    uv run pytest tests/e2e/test_linkedin_form_e2e.py -v -m e2e
"""
import json

import pytest

from src.jobapply.tools import linkedin_answers as forms
from src.jobapply.tools import linkedin_funnel as li
from tests.e2e.test_linkedin_resume_pick_e2e import page  # noqa: F401 — the browser fixture

pytestmark = pytest.mark.e2e

# Obfuscated classes, no data-test hooks: the dialog as LinkedIn serves it now.
# A step moves on only when every [data-need] field holds an accepted value.
_PAGE = """<html><body><button aria-label="Easy Apply to this job" onclick="start()">Easy Apply</button>
<div id=root></div><script>
const STEPS = %s; let at = 0; window.nextClicks = 0; window.sent = null;
const given = {};
function start() { render(); }
function render() {
  const last = at === STEPS.length;
  root.innerHTML = `<dialog open aria-labelledby="dialog-header"><h2 id="dialog-header">Apply to Acme</h2>
    <progress max="100" value="${at * 20}"></progress><div id=body>${last ? '<h3>Review</h3>' : STEPS[at]}</div>
    <button onclick="${last ? 'send()' : 'next()'}">${last ? 'Submit application' : 'Next'}</button></dialog>`;
}
function next() {
  window.nextClicks++;
  let bad = false;
  document.querySelectorAll('[data-need]').forEach(e => {
    const radios = e.querySelectorAll('input[type=radio]');
    const v = radios.length ? ([...radios].find(r => r.checked) || {}).value || '' : e.value;
    const ok = new RegExp(e.dataset.need).test(v);
    given[e.dataset.q] = v;
    const err = e.parentElement.querySelector('.x9');
    if (!ok) { bad = true; e.setAttribute('aria-invalid', 'true'); if (err) err.textContent = e.dataset.err || ''; }
  });
  if (!bad) { at++; setTimeout(render, 300); }
}
function send() { window.sent = given; root.innerHTML = '<p>Your application was sent to Acme!</p>'; }
</script></body></html>"""


def _text(q, need=".+", err="", attrs="required"):
    return (f'<div><label for="{abs(hash(q))}">{q}</label><input id="{abs(hash(q))}" type="text" {attrs} '
            f'data-q="{q}" data-need="{need}" data-err="{err}"><span class="x9" role="alert"></span></div>')


def _radios(q, *options):
    opts = "".join(f'<label><input type="radio" name="urn:li:({q})" value="{o}" required>{o}</label>' for o in options)
    return f'<div><fieldset data-q="{q}" data-need=".+"><legend><span>{q}</span></legend>{opts}</fieldset></div>'


def _apply(page, monkeypatch, steps, dry_run=False, **kw):  # noqa: F811
    def open_page(*_a):
        page.goto("about:blank")  # a fresh realm: the page's script declares globals
        page.set_content(_PAGE % json.dumps(steps))
    monkeypatch.setattr(li, "_open", open_page)
    profile = forms.candidate_profile(
        nationality="Taiwanese", years_experience=8, languages="English, Chinese",
        current_location="Taipei, Taiwan", job_location="Japan", phone="0900", **kw)
    logs: list[str] = []
    job = {"job_id": "1", "url": "x", "title": "AI Engineer", "company": "Acme"}
    entry = li._apply_to_job(page, job, profile, dry_run, logs.append, [])
    return entry, page.evaluate("[window.sent, window.nextClicks]"), logs


SPONSOR = "Will you require visa sponsorship to work in Japan?"
JAPANESE = "Do you speak Japanese at a business level?"


def test_truthful_answers_reach_submit(page, monkeypatch):  # noqa: F811
    entry, (sent, _), _ = _apply(page, monkeypatch, [
        "<h3>Contact</h3>" + _text("Mobile phone number"),
        "<h3>Questions</h3>" + _radios(SPONSOR, "Yes", "No") + _radios(JAPANESE, "Yes", "No")
        + _text("How many years of work experience do you have?", r"^\d+$")])
    assert entry["status"] == "submitted"
    assert sent[SPONSOR] == "Yes" and sent[JAPANESE] == "No"
    assert sent["How many years of work experience do you have?"] == "8"
    assert {"label": JAPANESE, "value": "No"} in entry["answers"]


def test_an_unknown_required_question_stops_before_next_and_is_remembered(page, monkeypatch):  # noqa: F811
    ask = "How many years of experience do you have with COBOL?"
    entry, (sent, clicks), _ = _apply(page, monkeypatch, [_text(ask)])
    assert entry["status"] == "skipped" and entry["unanswered"] == [ask]
    assert sent is None and clicks == 0
    assert forms.still_blocked("1", forms.candidate_profile(nationality="Taiwanese"))


def test_a_page_that_will_not_move_on_is_left_after_two_clicks(page, monkeypatch):  # noqa: F811
    """Not marked required, no aria error: only the page not moving gives it away."""
    ask = "Notes for the team"
    entry, (sent, clicks), _ = _apply(page, monkeypatch, [
        _text(ask, "^never$", "Please enter a valid answer", attrs="")])
    assert sent is None and clicks == 1
    assert entry["unanswered"] == [ask] and entry["form_errors"] == ["Please enter a valid answer"]


def test_a_silent_refusal_is_reported_as_stuck(page, monkeypatch):  # noqa: F811
    step = '<h3>Odd page</h3><div><span data-q="x" data-need="never"></span></div>'
    entry, (sent, clicks), _ = _apply(page, monkeypatch, [step])
    assert sent is None and clicks == 2
    assert entry["status"] == "failed" and "Odd page" in entry["reason"]
    assert forms.still_blocked("1", {})


def test_dry_run_fills_but_never_submits(page, monkeypatch):  # noqa: F811
    entry, (sent, _), _ = _apply(page, monkeypatch, [_radios(SPONSOR, "Yes", "No")], dry_run=True)
    assert entry["status"] == "prepared" and sent is None


def test_city_typeahead_takes_a_suggestion(page, monkeypatch):  # noqa: F811
    city = ('<div><label for="c">City</label><input id="c" role="combobox" required data-q="City" data-need="^Taipei City"'
            ' oninput="if (this.value && !this.value.includes(\'City\')) document.getElementById(\'o\').innerHTML ='
            ' \'<div role=option onclick=&quot;c.value=this.innerText&quot;>Taipei City, Taiwan</div>\'"><div id="o"></div></div>')
    entry, (sent, _), _ = _apply(page, monkeypatch, [city])
    assert entry["status"] == "submitted", entry
    assert sent["City"] == "Taipei City, Taiwan"
