"""Unit tests for the LinkedIn Easy Apply search helpers (no browser)."""
from urllib.parse import parse_qs, urlparse

from src.automation.tools import linkedin_apply_tool as t


def test_search_url_uses_new_results_path_and_geo_id():
    url = t._search_url("Software Engineer", "Taiwan", 2, geo_id="104187078")
    u = urlparse(url)
    assert u.path == "/jobs/search-results/"
    q = parse_qs(u.query)
    assert q["geoId"] == ["104187078"]
    assert q["f_AL"] == ["true"]
    assert q["start"] == ["25"]


def test_search_url_remote_and_no_geo():
    q = parse_qs(urlparse(t._search_url("x", "", 1, remote=True)).query)
    assert "geoId" not in q
    assert q["f_WT"] == ["2"]


def test_search_url_job_types_sets_f_jt():
    q = parse_qs(urlparse(t._search_url("x", "", 1, job_types="P,C")).query)
    assert q["f_JT"] == ["P,C"]
    assert "f_JT" not in parse_qs(urlparse(t._search_url("x", "", 1)).query)


def test_job_type_codes_maps_aliases_and_dedupes():
    assert t.job_type_codes("part-time, Contract, freelancer") == ("P,C", [])
    assert t.job_type_codes(["full time", "intern", "temp"]) == ("F,I,T", [])
    assert t.job_type_codes("") == ("", [])
    codes, bad = t.job_type_codes("part-time, gardening")
    assert codes == "P" and bad == ["gardening"]


def test_unknown_job_type_refuses_before_any_browser(tmp_path):
    state = tmp_path / "s.json"
    state.write_text("{}")
    r = t.run_linkedin_apply(keywords="x", job_types="part-time, nope",
                             dry_run=False, state_path=str(state))
    assert "nope" in r["error"] and r["applied"] == []


def test_clean_title_strips_verified_suffix():
    assert t._clean_title("Automation Engineer (Verified job)") == "Automation Engineer"
    assert t._clean_title("  Backend Engineer ") == "Backend Engineer"


def test_resolve_geo_numeric_and_remote_need_no_network(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("network must not be called")
    monkeypatch.setattr(t.urllib.request, "urlopen", boom)
    assert t._resolve_geo_id("104187078") == ("104187078", "104187078")
    assert t._resolve_geo_id("Remote") == (None, "")
    assert t._resolve_geo_id("") == (None, "")


def test_resolve_geo_builtin_markets_skip_network(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("built-in markets must not hit the typeahead")
    monkeypatch.setattr(t.urllib.request, "urlopen", boom)
    # "UK" must be aliased (the typeahead maps it to Ukraine) to the built-in id.
    assert t._resolve_geo_id("UK") == ("101165590", "United Kingdom")
    assert t._resolve_geo_id("taiwan")[0] == "104187078"
    # Every alias target resolves offline.
    for alias in t._GEO_ALIASES.values():
        assert t._GEO_FALLBACK.get(alias.lower()), alias


def test_wants_geo():
    assert t._wants_geo("Taiwan")
    assert not t._wants_geo("")
    assert not t._wants_geo(" Remote ")
    assert not t._wants_geo("anywhere")


def test_resolve_geo_unknown_offline_warns(monkeypatch):
    monkeypatch.setattr(t.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    warnings: list = []
    assert t._resolve_geo_id("Atlantis", warnings=warnings) == (None, "")
    assert warnings and "Atlantis" in warnings[0]


def test_resolve_geo_uses_typeahead_first_hit(monkeypatch):
    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'[{"id":"999","displayName":"Taichung, Taiwan"}]'
    monkeypatch.setattr(t.urllib.request, "urlopen", lambda *a, **k: Resp())
    assert t._resolve_geo_id("Taichung") == ("999", "Taichung, Taiwan")


class _FakeLoc:
    def __init__(self, vis): self._vis = vis
    def count(self): return len(self._vis)
    def nth(self, i): return type("E", (), {"is_visible": lambda _s: self._vis[i]})()


class _FakePage:
    """texts: [(text, visible)]"""
    def __init__(self, texts): self._texts = texts

    def get_by_text(self, text, exact=False):
        return _FakeLoc([v for t_, v in self._texts if text in t_])


def test_hit_daily_limit_detects_visible_dialog():
    limit = "You reached today’s Easy Apply limit"
    assert t._hit_daily_limit(_FakePage([(limit, True)]))
    # Visible copy after a hidden template copy still counts.
    assert t._hit_daily_limit(_FakePage([(limit, False), (limit, True)]))
    assert not t._hit_daily_limit(_FakePage([("Contact info", True)]))


def test_hit_daily_limit_ignores_hidden_text():
    assert not t._hit_daily_limit(_FakePage([("Easy Apply limit", False)]))


def test_easy_apply_selectors_cover_link_variant():
    # New job-view UI renders Easy Apply as <a aria-label="Easy Apply to this job">.
    assert any(s.startswith("a[aria-label*='Easy Apply']") for s in t._EASY_APPLY_SELECTORS)



class _Btn:
    def __init__(self, name):
        self.name = name

    def count(self):
        return 1

    def is_visible(self):
        return True  # like Playwright: visible even when occluded by the dialog


class _Scope:
    """Fake locator scope: ``buttons`` maps selector → button found inside it."""

    def __init__(self, buttons):
        self.buttons = buttons

    def locator(self, sel):
        scope = self

        class _Loc:
            @property
            def first(self):
                return scope.buttons.get(sel) or _Missing()
        return _Loc()


class _Missing:
    def count(self):
        return 0

    def is_visible(self):
        return False


class _ModalPage:
    """Page with a "Review" button behind the dialog and another inside it."""

    def __init__(self):
        self.modal = _Scope({"button:has-text('Review')": _Btn("inside")})
        self.page_wide = _Scope({"button:has-text('Review')": _Btn("behind")})

    def locator(self, sel):
        return self.modal if sel == t._MODAL_SELECTOR else self.page_wide.locator(sel)


def test_modal_buttons_are_scoped_to_the_dialog():
    """A "Review" button on the job page behind the <dialog> must not be picked
    (it can't be clicked — the dialog intercepts pointer events)."""
    page = _ModalPage()
    # Page-wide, the background button wins (the old bug) …
    assert t._first_visible(page, ["button:has-text('Review')"]).name == "behind"
    # … the modal-scoped lookup picks the dialog's own footer button.
    assert t._modal_first_visible(page, ["button:has-text('Review')"]).name == "inside"
    assert t._modal_first_visible(page, ["button:has-text('Submit application')"]) is None
