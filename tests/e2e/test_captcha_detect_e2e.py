"""End-to-end: ``captcha_challenge`` tells a parked reCAPTCHA challenge frame
(always in the DOM, off-screen / hidden) from one actually shown — in real
Chromium on a local page (``data:`` frames, nothing leaves this machine).

    uv run pytest tests/e2e/test_captcha_detect_e2e.py -v -m e2e
"""
import pytest

from src.automation.tools.ats_common import captcha_challenge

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

FRAME = "<iframe src='data:text/html,{src}' width='400' height='580'></iframe>"
PARKED = ("<div style='visibility:hidden;position:absolute;top:-10000px'>"
          + FRAME.format(src="recaptcha-enterprise-bframe") + "</div>")
SHOWN = ("<div style='visibility:visible;position:absolute;top:20px'>"
         + FRAME.format(src="recaptcha-enterprise-bframe") + "</div>")


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        yield browser.new_page()
        browser.close()


@pytest.mark.parametrize("html, want", [
    (PARKED, ""),                                                    # every Ashby form
    (SHOWN, "reCAPTCHA"),                                            # challenge after Submit
    ("<div style='display:none'>" + FRAME.format(src="recaptcha-bframe") + "</div>", ""),
    (FRAME.format(src="recaptcha-anchor"), ""),                      # badge, not a challenge
    (FRAME.format(src="hcaptcha-frame=challenge"), "hCaptcha"),
    (FRAME.format(src="challenges.cloudflare.com-turnstile"), "Turnstile"),
    ("<p>no captcha</p>", ""),
])
def test_captcha_challenge(page, html, want):
    page.set_content(f"<html><body>{html}</body></html>")
    assert captcha_challenge(page) == want
