"""Tools that now reuse shared helpers instead of private copies.

Covers the /simplify refactor: ats_common's browser/ledger helpers, the single
storage-state path in browser_session, the ATS ``job_ref`` / ``configure``
hook, and the dead-code removals (contact BaseTools, profit schema constants).
"""
import json

import pytest

from src.automation import browser_session as bs
from src.automation import profit_health_schema as phs
from src.automation.flows import email_collect_flow as ecf
from src.automation.tools import facebook_contact_tool as fb
from src.automation.tools import instagram_contact_tool as ig
from src.automation.tools import shopee_scraper_tool as shopee
from src.automation.tools import x_profile_contact_tool as xp
from src.jobapply.tools import ats_apply_tool as ats
from src.jobapply.tools import ats_common, ats_router, tw104_area
from src.jobapply.tools import freelancer_tool as fl
from src.jobapply.tools import linkedin_apply_tool as li
from src.jobapply.tools import linkedin_funnel as li_funnel
from src.jobapply.tools import tasker_apply_tool as tasker
from src.jobapply.tools import tw104_apply_tool as tw104
from src.jobapply.tools.ats_workday import WorkdayAdapter

# ── ats_common helpers are the single implementation ─────────────────────────


@pytest.mark.parametrize("mod", [li_funnel, tw104])
def test_first_visible_is_shared(mod):
    assert mod._first_visible is ats_common.first_visible


@pytest.mark.parametrize("mod", [li, tw104, tasker, fl, tw104_area])
def test_noop_is_shared_and_silent(mod):
    assert mod._noop is ats_common.noop
    assert mod._noop("anything") is None


class _Loc:
    def __init__(self, count, visible, boom=False):
        self._count, self._visible, self._boom = count, visible, boom

    @property
    def first(self):
        return self

    def count(self):
        if self._boom:
            raise RuntimeError("detached")
        return self._count

    def is_visible(self):
        return self._visible


class _Page:
    def __init__(self, by_selector):
        self._by = by_selector
        self.asked: list[str] = []

    def locator(self, sel):
        self.asked.append(sel)
        return self._by[sel]


@pytest.mark.parametrize("mod", [li_funnel, tw104])
def test_first_visible_returns_first_visible_match(mod):
    page = _Page({
        "#boom": _Loc(1, True, boom=True),   # raising selector is skipped
        "#none": _Loc(0, True),              # no match
        "#hidden": _Loc(1, False),           # present but hidden
        "#ok": _Loc(1, True),
        "#later": _Loc(1, True),
    })
    found = mod._first_visible(page, ["#boom", "#none", "#hidden", "#ok", "#later"])
    assert found is page._by["#ok"]
    assert "#later" not in page.asked  # stops at the first hit


def test_first_visible_none_when_nothing_matches():
    page = _Page({"#a": _Loc(0, False)})
    assert li_funnel._first_visible(page, ["#a"]) is None
    assert tw104._first_visible(page, []) is None


def test_linkedin_launch_browser_delegates_headed(monkeypatch):
    calls = []
    monkeypatch.setattr(li, "launch_browser", lambda pw, headless: calls.append((pw, headless)) or "B")
    assert li._launch_browser("PW") == "B"
    assert calls == [("PW", False)]


def test_linkedin_no_longer_defines_its_own_stealth_flags():
    assert not hasattr(li, "_STEALTH_ARGS")
    assert not hasattr(li, "_STEALTH_IGNORE")


def test_freelancer_load_ledger_is_shared(tmp_path):
    assert fl.load_ledger is ats_common.load_ledger
    p = tmp_path / "ledger.json"
    p.write_text(json.dumps({"k": {"status": "applied"}}), encoding="utf-8")
    assert fl.load_ledger(str(p)) == {"k": {"status": "applied"}}
    p.write_text("[1, 2]", encoding="utf-8")
    assert fl.load_ledger(str(p)) == {}          # non-dict → empty
    assert fl.load_ledger(str(tmp_path / "missing.json")) == {}


# ── storage-state path: one source of truth in browser_session ───────────────

_SESSIONS = {
    "tasker": ("TASKER_STORAGE_STATE", "data/tasker_state.json"),
    "tw104": ("TW104_STORAGE_STATE", "data/tw104_state.json"),
    "linkedin": ("LINKEDIN_STORAGE_STATE", "data/linkedin_state.json"),
    "shopee": ("SHOPEE_STORAGE_STATE", "data/shopee_state.json"),
}


@pytest.mark.parametrize("name", sorted(_SESSIONS))
def test_session_state_path_default_and_override(name, monkeypatch):
    env, default = _SESSIONS[name]
    monkeypatch.delenv(env, raising=False)
    assert bs.session_state_path(name) == default       # same defaults as before
    monkeypatch.setenv(env, "/tmp/custom.json")
    assert bs.session_state_path(name) == "/tmp/custom.json"
    monkeypatch.setenv(env, "")
    assert bs.session_state_path(name) == default       # empty env → default


def test_session_state_path_unknown_name_raises():
    with pytest.raises(KeyError):
        bs.session_state_path("nope")


def test_tools_no_longer_keep_their_own_default_paths():
    for mod in (tasker, tw104, li, shopee):
        assert not hasattr(mod, "DEFAULT_STATE_PATH"), mod.__name__


def test_tasker_reads_state_path_from_session_env(monkeypatch, tmp_path):
    missing = str(tmp_path / "tasker_missing.json")
    monkeypatch.setenv("TASKER_STORAGE_STATE", missing)
    out = tasker.run_tasker_apply(category_ids="110", min_charge=0, max_charge=1)
    assert missing in out["error"]


def test_tw104_reads_state_path_from_session_env(monkeypatch, tmp_path):
    missing = str(tmp_path / "tw104_missing.json")
    monkeypatch.setenv("TW104_STORAGE_STATE", missing)
    out = tw104.run_tw104_apply(keyword="python")
    assert missing in out["error"]


def test_linkedin_reads_state_path_from_session_env(monkeypatch, tmp_path):
    missing = str(tmp_path / "li_missing.json")
    monkeypatch.setenv("LINKEDIN_STORAGE_STATE", missing)
    out = li.run_linkedin_apply(keywords="python")
    assert missing in out["error"]


def test_shopee_reads_state_path_from_session_env(monkeypatch, tmp_path):
    missing = str(tmp_path / "shopee_missing.json")
    monkeypatch.setenv("SHOPEE_STORAGE_STATE", missing)
    monkeypatch.delenv("SHOPEE_USERNAME", raising=False)
    monkeypatch.delenv("SHOPEE_PASSWORD", raising=False)
    out = shopee.ShopeeSellerScraperTool()._run(keyword="tea")
    assert missing in out["error"]


def test_explicit_state_path_argument_still_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("TASKER_STORAGE_STATE", str(tmp_path / "from_env.json"))
    explicit = str(tmp_path / "explicit.json")
    out = tasker.run_tasker_apply(category_ids="110", min_charge=0, max_charge=1,
                                  state_path=explicit)
    assert explicit in out["error"] and "from_env" not in out["error"]


# ── ATS: job_ref + configure hook ────────────────────────────────────────────

_JOB = {"platform": "lever", "token": "acme", "job_id": "123"}


def test_job_ref_format_and_ledger_key_agree():
    assert ats.job_ref(_JOB) == "lever:acme/123"
    assert ats.Adapter().ledger_key(_JOB) == ats.job_ref(_JOB)
    assert WorkdayAdapter().ledger_key(_JOB) == ats.job_ref(_JOB)


def test_ledger_status_uses_job_ref_key():
    ledger = {ats.job_ref(_JOB): {"status": "applied"}}
    assert ats.Adapter().ledger_status(_JOB, ledger) == "applied"


def test_base_configure_is_noop_for_any_options():
    a = ats.Adapter()
    before = dict(vars(a))
    assert a.configure() is None
    assert a.configure(create_accounts=True, anything="else") is None
    assert vars(a) == before


@pytest.mark.parametrize("flag", [True, False])
def test_workday_configure_sets_create_accounts(flag):
    wd = WorkdayAdapter()
    wd.configure(create_accounts=flag, unrelated=1)
    assert wd.create_accounts is flag


def test_workday_configure_defaults_off():
    wd = WorkdayAdapter()
    wd.configure(create_accounts=True)
    wd.configure()
    assert wd.create_accounts is False


class _RecordingAdapter(ats.Adapter):
    def __init__(self, platform):
        self.platform = self.label = platform
        self.options: list[dict] = []

    def configure(self, **options):
        self.options.append(options)

    def discover(self, client, ref):
        return []


@pytest.mark.parametrize("flag", [True, False])
def test_run_ats_apply_configures_every_adapter(flag, tmp_path):
    adapters = {"lever": _RecordingAdapter("lever"), "workday": _RecordingAdapter("workday")}
    ats.run_ats_apply(first_name="A", last_name="L", email="a@b.c",
                      boards="lever:acme", ledger_path=str(tmp_path / "l.json"),
                      adapters=adapters, create_workday_accounts=flag, client=object())
    for a in adapters.values():
        assert a.options == [{"create_accounts": flag}]


# ── ATS router: one platform list ────────────────────────────────────────────


def test_router_supported_matches_adapter_registry():
    assert set(ats_router.SUPPORTED) == set(ats._adapters())


def test_router_known_alias_removed():
    assert not hasattr(ats_router, "KNOWN")


# ── dead-code removals ───────────────────────────────────────────────────────


def test_contact_modules_expose_only_fetch_functions():
    for mod, gone in ((xp, "XProfileContactTool"), (fb, "FacebookContactTool"),
                      (ig, "InstagramContactTool")):
        assert not hasattr(mod, gone)
        assert not hasattr(mod, gone.replace("Tool", "Input"))
    assert callable(xp.fetch_x_profile_contact)
    assert callable(fb.fetch_facebook_contact)
    assert callable(ig.fetch_instagram_contact)


def test_email_collect_social_table():
    assert ecf._SOCIAL_LABELS == {"x": "X profile", "facebook": "Facebook Page",
                                  "instagram": "Instagram profile"}


def test_profit_schema_keeps_what_profit_calc_imports():
    for name in ("ADS_COMMENT_PREFIX", "FLAG_AD_EATS_PROFIT", "FLAG_FAKE_HIT",
                 "FLAG_HIGH_RETURN", "FLAG_MOST_PROFITABLE", "ProfitCalcResult",
                 "ProfitFlags", "SkuMetrics"):
        assert hasattr(phs, name), name
    for gone in ("JOB_TYPE", "SALES_COLUMNS", "COST_COLUMNS", "ADS_COLUMNS",
                 "RETURNS_COLUMNS", "ProfitCalcInput"):
        assert not hasattr(phs, gone), gone
