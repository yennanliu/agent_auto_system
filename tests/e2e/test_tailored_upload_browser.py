"""End-to-end: a tailored résumé at LinkedIn's Easy Apply résumé step and at Seek's
documents step — real Chromium on local pages that mimic them (``page.route`` /
``set_content``; nothing leaves this machine).

    uv run pytest tests/e2e/test_tailored_upload_browser.py -v -m e2e
"""
import os

import pytest

from src.jobapply.tools import linkedin_apply_tool as li
from src.jobapply.tools import linkedin_funnel as funnel
from src.jobapply.tools import seek_apply_tool as sk

pytestmark = pytest.mark.e2e


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


if not _chromium_available():
    pytest.skip("Playwright Chromium not installed", allow_module_level=True)

LEFTOVER = "Ada_Lovelace_Resume_ref111.pdf"
JD = "We need Python. " * 20
JOB = {"job_id": "222", "url": "https://www.linkedin.com/jobs/view/222/", "title": "Backend Engineer",
       "company": "Acme"}

# Job page → modal: résumé step (hidden file input, saved cards) → review → sent.
LINKEDIN = """<html><body><main><div><h2>About the job</h2><div><p>%(jd)s</p></div></div></main>
<button aria-label="Easy Apply to this job" onclick="document.querySelector('dialog').show()">Easy Apply</button>
<dialog aria-labelledby="dialog-header"><h2 id="dialog-header">Apply</h2>
 <div id="step1">
  <label>Upload cover letter <input type="file" id="upload-cover-letter" style="display:none"></label>
  <label>Upload resume <input type="file" id="upload-resume" style="display:none" onchange="add(this)"></label>
  <div id="cards">%(cards)s</div>
  <button aria-label="Continue to next step" onclick="next()">Next</button>
 </div>
 <div id="step2" style="display:none"><button aria-label="Submit application" onclick="send()">Submit application</button></div>
</dialog>
<script>
 const card = (f, on) => `<div class="card"><label><input type="radio" name="cv" value="${f}" ${on ? 'checked' : ''}> <span>${f}</span></label></div>`;
 window.picked = null; window.uploads = [];
 function add(i) { uploads.push(i.files[0].name); if (!%(accepts)s) return;
   document.getElementById('cards').insertAdjacentHTML('afterbegin', card(i.files[0].name, true)); }
 function next() { picked = document.querySelector("[name=cv]:checked").value;
   step1.style.display = 'none'; step2.style.display = ''; }
 function send() { document.querySelector('dialog').innerHTML = '<h2>Your application was sent!</h2>'; }
</script></body></html>"""


def _cards(files):
    return "".join(f'<div class="card"><label><input type="radio" name="cv" value="{f}"'
                   f'{" checked" if i == 0 else ""}> <span>{f}</span></label></div>' for i, f in enumerate(files))


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context()
    yield ctx.new_page()
    ctx.close()


class _Resumes:
    def __init__(self, path):
        self.path, self.seen = path, []

    def pdf(self, job, jd, browser_type):
        self.seen.append((job["job_id"], jd))
        return self.path


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "Ada_Lovelace_Resume_ref222.pdf"
    path.write_bytes(b"%PDF-1.4")
    return str(path)


def _apply(page, resumes, *, dry_run=False, files=(LEFTOVER, "swe_template.pdf"), accepts=True,
           monkeypatch=None):
    html = LINKEDIN % {"jd": JD, "cards": _cards(files), "accepts": "true" if accepts else "false"}
    page.route("**/*", lambda r: r.fulfill(body=html, content_type="text/html"))
    monkeypatch.setattr(funnel, "_open", lambda p, url, _log: p.goto(url))
    monkeypatch.setattr(funnel, "_UPLOAD_TIMEOUT_MS", 1500)
    warnings = []
    entry = funnel._apply_to_job(page, JOB, {"years": 3}, dry_run, lambda _m: None, warnings, resumes=resumes)
    return entry, page.evaluate("[picked, uploads]"), warnings


def test_linkedin_sends_this_jobs_resume(page, pdf, monkeypatch):
    resumes = _Resumes(pdf)
    entry, (picked, uploads), warnings = _apply(page, resumes, monkeypatch=monkeypatch)
    assert entry["status"] == "submitted" and entry["resume_tailored"] is True
    assert picked == os.path.basename(pdf) and uploads == [picked] and warnings == []
    (jid, jd), = resumes.seen                       # asked once, with the page's own text
    assert jid == "222" and "We need Python." in jd


def test_linkedin_dry_run_makes_the_file_but_uploads_nothing(page, pdf, monkeypatch):
    entry, (_picked, uploads), _w = _apply(page, _Resumes(pdf), dry_run=True, monkeypatch=monkeypatch)
    assert entry["status"] == "prepared" and entry["resume_file"] == pdf and uploads == []


@pytest.mark.parametrize("made, accepts", [("", True), ("pdf", False)])
def test_linkedin_falls_back_to_the_candidates_own(page, pdf, monkeypatch, made, accepts):
    entry, (picked, _u), warnings = _apply(page, _Resumes(made and pdf), accepts=accepts,
                                           monkeypatch=monkeypatch)
    assert entry["status"] == "submitted" and entry["resume_tailored"] is False
    assert picked == "swe_template.pdf"             # never the other job's file
    assert bool(warnings) is bool(made)


def test_linkedin_without_tailoring_touches_no_upload(page, monkeypatch):
    entry, (picked, uploads), _w = _apply(page, None, monkeypatch=monkeypatch)
    assert "resume_tailored" not in entry and uploads == [] and picked == "swe_template.pdf"


@pytest.mark.parametrize("title, files, want", [
    ("Account Executive", [LEFTOVER, "ai_eng.pdf", "swe.pdf"], "swe.pdf"),  # no role → general
    ("Account Executive", [LEFTOVER, "cv.pdf"], "cv.pdf"),
    ("", [LEFTOVER, "cv.pdf"], "cv.pdf"),
    ("Backend Engineer", [LEFTOVER, "cv.pdf"], "cv.pdf"),
    ("Account Executive", ["cv.pdf", LEFTOVER], "cv.pdf"),                  # default stands
    ("Backend Engineer", [LEFTOVER], LEFTOVER),                             # nothing else to pick
])
def test_linkedin_never_sends_another_jobs_resume(page, title, files, want):
    page.set_content(f"<dialog open aria-labelledby='dialog-header'>{_cards(files)}</dialog>")
    page.evaluate(li._FILL_JS, {"job_title": title})
    assert page.evaluate("document.querySelector('[name=cv]:checked').value") == want


# ── Seek ─────────────────────────────────────────────────────────────────────

SEEK = """<h1>Choose documents</h1>
<label><input type="radio" name="r" id="sel" checked onchange="ui()"> Select a résumé</label>
<label><input type="radio" name="r" id="up" onchange="ui()"> Upload a résumé</label>
<select id="saved">%s</select>
<div id="box" style="display:none"><input type="file" id="resume-file" onchange="if (%s) out.textContent = this.files[0].name"></div>
<p id="out"></p>
<script>function ui() { box.style.display = up.checked ? '' : 'none'; }</script>"""


def _seek(page, options, accepts="true"):
    page.set_content(SEEK % ("".join(f"<option value='{i}'>{o}</option>" for i, o in enumerate(options)), accepts))
    return sk.PlaywrightWizard(page, "https://au.seek.com")


def test_seek_uploads_the_tailored_resume(page, pdf):
    wizard = _seek(page, ["cv.pdf"])
    assert wizard.upload_resume(pdf) is True
    assert page.locator("#up").is_checked() and page.locator("#out").inner_text() == os.path.basename(pdf)


def test_seek_goes_back_to_the_saved_resume_when_the_upload_fails(page, tmp_path):
    wizard = _seek(page, ["cv.pdf"])
    assert wizard.upload_resume(str(tmp_path / "missing.pdf")) is False
    assert page.locator("#sel").is_checked()


def test_seek_swaps_a_preselected_resume_of_another_job(page):
    wizard = _seek(page, [LEFTOVER, "cv.pdf"])
    wizard.choose_documents(resume_name="", cover_letter="")
    assert page.locator("#saved").input_value() == "1"
    wizard = _seek(page, ["cv.pdf", LEFTOVER])
    wizard.choose_documents(resume_name="", cover_letter="")
    assert page.locator("#saved").input_value() == "0"
