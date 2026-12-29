"""Every apply site keeps the one shape declared in src/jobapply/core/sites.py."""

import importlib
import inspect

import pytest

from src.automation import browser_session, spec
from src.jobapply import tracker
from src.jobapply.core import sites

SITE_IDS = [s.job_type for s in sites.SITES]


def _params(ref: str) -> list[str]:
    return list(inspect.signature(sites.resolve(ref)).parameters)


def test_registry_covers_the_apply_job_types():
    """A new apply type is added to the registry, not found by accident."""
    tracked = tracker.tracked_job_types()
    assert set(SITE_IDS) <= tracked
    # proposal_drafts drafts text for sites it never signs in to or submits on.
    assert tracked - set(SITE_IDS) == {"proposal_drafts"}
    assert len(set(SITE_IDS)) == len(SITE_IDS)


@pytest.mark.parametrize("site", sites.SITES, ids=SITE_IDS)
def test_every_reference_resolves_to_a_callable(site):
    for ref in (site.run, site.logged_out, site.collect, site.apply):
        if ref:
            assert callable(sites.resolve(ref)), ref


@pytest.mark.parametrize("site", sites.SITES, ids=SITE_IDS)
def test_run_loop_lives_in_the_module_the_spec_dispatches_through(site):
    """The flow a spec names is the one that calls this site's run function."""
    run_module, _, run_name = site.run.partition(":")
    flow = importlib.import_module(spec.REGISTRY[site.job_type].flow_module)
    source = inspect.getsource(flow)
    assert run_module.rsplit(".", 1)[-1] in source or run_name in source


@pytest.mark.parametrize("site", [s for s in sites.SITES if s.kind == "session"],
                         ids=[s.job_type for s in sites.SITES if s.kind == "session"])
def test_session_site_contract(site):
    assert site.session in browser_session._SPECS, site.session
    assert site.logged_out, "a session site must say how to tell it is signed out"
    assert _params(site.logged_out) == ["page"]
    assert spec.REGISTRY[site.job_type].browser
    for seam in (site.collect, site.apply):
        if seam:
            assert "page" in _params(seam), seam


@pytest.mark.parametrize("site", [s for s in sites.SITES if s.kind == "board"],
                         ids=[s.job_type for s in sites.SITES if s.kind == "board"])
def test_board_site_needs_no_session(site):
    assert not (site.session or site.logged_out)


@pytest.mark.parametrize("site", [s for s in sites.SITES if s.ledger_default],
                         ids=[s.job_type for s in sites.SITES if s.ledger_default])
def test_ledger_path_matches_the_tool_and_follows_its_env_var(site, monkeypatch):
    tool = importlib.import_module(site.run.partition(":")[0])
    assert tool.DEFAULT_LEDGER_PATH == site.ledger_default
    assert site.ledger_env in inspect.getsource(tool)
    monkeypatch.delenv(site.ledger_env, raising=False)
    assert sites.ledger_path(site.job_type) == site.ledger_default
    monkeypatch.setenv(site.ledger_env, "/tmp/other.json")
    assert sites.ledger_path(site.job_type) == "/tmp/other.json"


def test_site_without_a_ledger_has_no_path():
    assert sites.ledger_path("linkedin_apply") == ""
    assert "linkedin_apply" not in dict(sites.ledgers())


def test_looks_logged_out_uses_the_seam_as_patched_on_the_tool(monkeypatch):
    from src.jobapply.tools import linkedin_apply_tool
    monkeypatch.setattr(linkedin_apply_tool, "_looks_logged_out", lambda page: page == "signed-out")
    assert sites.looks_logged_out("linkedin_apply", "signed-out") is True
    assert sites.looks_logged_out("linkedin_apply", "home") is False


def test_tracker_reads_ledgers_from_the_registry_ats_before_greenhouse():
    channels = [channel for channel, _env, _default in tracker.LEDGERS]
    assert channels == [job_type for job_type, _path in sites.ledgers()]
    assert channels.index("ats_apply") < channels.index("greenhouse_apply")


def test_importing_the_registry_loads_no_tool():
    import subprocess
    import sys
    code = ("import sys; import src.jobapply.core.sites; "
            "print([m for m in sys.modules if m.startswith(('src.jobapply.tools', 'playwright', 'crewai'))])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"
