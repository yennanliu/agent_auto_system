"""104.com.tw session plumbing: site URLs and the logged-out check.
"""



_BASE = "https://www.104.com.tw"


_SEARCH = _BASE + "/jobs/search/"


# ── session / auth ───────────────────────────────────────────────────────────

def _looks_logged_out(page) -> bool:
    """Positive login signals beat the ever-present login link in 104's header.
    We only declare "logged out" when a login prompt is actually visible."""
    try:
        if "/login" in page.url or "/vip/login" in page.url:
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        for sel in (':text("登出")', ':text("我的104")', 'img[alt*="頭像"]',
                    'a[href*="/mylife"]'):
            if page.locator(sel).count() > 0:
                return False
    except Exception:  # noqa: BLE001
        pass
    try:
        loc = page.locator('a:has-text("會員登入"), a:has-text("登入")')
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:  # noqa: BLE001
        return False
