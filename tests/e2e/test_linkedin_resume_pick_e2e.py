"""End-to-end: LinkedIn Easy Apply's résumé step picks the saved résumé whose
file name matches the job title — run in real Chromium on a local page that
mimics the step (``page.set_content``; nothing leaves this machine).

    uv run pytest tests/e2e/test_linkedin_resume_pick_e2e.py -v -m e2e
"""
import pytest

from src.automation.tools import linkedin_apply_tool as li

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


def _step(files: list[str]) -> str:
    cards = "".join(
        f'<div class="card"><label><input type="radio" name="cv" value="{i}"'
        f'{" checked" if i == 0 else ""}> <span>{f}</span></label>'
        f"<div>Uploaded 12/14/2026</div></div>"
        for i, f in enumerate(files))
    return f"<html><body><dialog open aria-labelledby='dialog-header'>" \
           f"<h2 id='dialog-header'>Apply</h2>{cards}</dialog></body></html>"


TEMPLATES = ["ai_eng_template.pdf", "infra_eng_template.pdf", "swe_template.pdf"]


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        yield browser.new_page()
        browser.close()


def _picked(page, title: str, files=TEMPLATES) -> str:
    page.set_content(_step(files))
    page.evaluate(li._FILL_JS, {"job_title": title})
    return files[int(page.evaluate(
        "document.querySelector(\"input[name='cv']:checked\").value"))]


@pytest.mark.parametrize("title, want", [
    ("Senior Backend Engineer", "swe_template.pdf"),       # backend → swe (new)
    ("Software Engineer", "swe_template.pdf"),             # generic → general (new)
    ("Staff Engineer", "swe_template.pdf"),                # generic → general (new)
    ("Frontend Engineer", "swe_template.pdf"),             # no FE résumé → general (new)
    ("Machine Learning Engineer", "ai_eng_template.pdf"),
    ("Forward Deployed Engineer", "ai_eng_template.pdf"),
    ("Site Reliability Engineer (SRE)", "infra_eng_template.pdf"),
    ("Platform Engineer", "infra_eng_template.pdf"),
])
def test_picks_role_resume(page, title, want):
    assert _picked(page, title) == want


def test_existing_names_still_work(page):
    files = ["resume_ai_fde.pdf", "resume_BE_V17.pdf"]
    assert _picked(page, "Backend Engineer", files) == "resume_BE_V17.pdf"
    assert _picked(page, "AI Engineer", files) == "resume_ai_fde.pdf"


def test_non_engineering_title_keeps_linkedin_default(page):
    assert _picked(page, "Account Executive") == "ai_eng_template.pdf"  # pre-checked one
