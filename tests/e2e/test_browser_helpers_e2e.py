"""End-to-end: the shared stealth-browser helpers drive real Chromium.

The LinkedIn and 104 tools now reuse ``ats_common.launch_browser`` and
``ats_common.first_visible`` instead of private copies. This launches the real
browser through those helpers and checks the visibility-first selector pick on a
local page (``page.set_content`` — nothing leaves this machine).

    uv run pytest tests/e2e/test_browser_helpers_e2e.py -v -m e2e
"""
import pytest

from src.jobapply.tools import ats_common
from src.jobapply.tools import linkedin_funnel as li_funnel
from src.jobapply.tools import tw104_apply_tool as tw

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


PAGE = """
<html><body>
  <button id="hidden-btn" style="display:none">Hidden</button>
  <button id="zero-btn" style="visibility:hidden">Invisible</button>
  <button id="visible-btn">Apply</button>
  <button id="second-visible">Later</button>
</body></html>
"""


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = ats_common.launch_browser(pw, headless=True)
        try:
            pg = browser.new_page()
            pg.set_content(PAGE)
            yield pg
        finally:
            browser.close()


def test_launch_browser_is_usable(page):
    assert page.locator("#visible-btn").inner_text() == "Apply"
    # The stealth flag hides the automation marker the anti-bot checks look for.
    assert page.evaluate("navigator.webdriver") in (False, None)


@pytest.mark.parametrize("finder", [li_funnel._first_visible, tw._first_visible, ats_common.first_visible],
                         ids=["linkedin", "tw104", "ats_common"])
def test_first_visible_skips_hidden_candidates(page, finder):
    loc = finder(page, ["#hidden-btn", "#zero-btn", "#missing", "#visible-btn", "#second-visible"])
    assert loc is not None
    assert loc.get_attribute("id") == "visible-btn"


@pytest.mark.parametrize("finder", [li_funnel._first_visible, tw._first_visible],
                         ids=["linkedin", "tw104"])
def test_first_visible_none_when_nothing_visible(page, finder):
    assert finder(page, ["#hidden-btn", "#zero-btn", "#missing"]) is None


def test_first_visible_tolerates_bad_selector(page):
    # An invalid selector is skipped rather than raising.
    loc = li_funnel._first_visible(page, ["::::not-a-selector", "#visible-btn"])
    assert loc is not None and loc.get_attribute("id") == "visible-btn"


def test_tools_share_the_ats_common_helpers():
    assert li_funnel._first_visible is ats_common.first_visible
    assert tw._first_visible is ats_common.first_visible
