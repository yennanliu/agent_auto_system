"""One description of every site the apply automations work on.

The apply tools grew one at a time, each with its own names for the same parts.
``ApplySite`` states those parts once, in one shape, so code outside a tool —
the login check in ``browser_session``, the applications tracker, tests — asks
the registry instead of knowing each tool's module layout:

* ``run``         the tool's entry point (the run loop)
* ``logged_out``  ``(page) -> bool``, for sites that need a signed-in browser
* ``collect``     the listing seam: read one page of jobs
* ``apply``       the funnel seam: apply to one job
* ``ledger_*``    where the site's "already applied" ledger lives

Two kinds of site:

* ``session`` — a signed-in browser session does everything (104, LinkedIn,
  Seek, Tasker). Listing and form reading happen inside that paced session.
* ``board``   — public job boards read over HTTP, with a browser only to fill
  the form (Greenhouse, and the per-platform ``Adapter`` classes behind
  ``ats_apply``; those adapters are their own, finer-grained interface).

References are ``"module:name"`` strings resolved on use, so importing this
module loads no tool (and no Playwright), and a test that patches a seam on the
tool module is seen here too. ``tests/unit/test_apply_sites.py`` holds every
entry to its contract.
"""
import importlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from src.jobapply.core.ledger import load_ledger

_TOOLS = "src.jobapply.tools."


@dataclass(frozen=True)
class ApplySite:
    job_type: str
    kind: Literal["session", "board"]
    run: str                  # "module:function" — the run loop
    session: str = ""         # browser_session name ("" = no saved session)
    logged_out: str = ""      # "module:function" (page) -> bool
    collect: str = ""         # "module:function" — one listing page → jobs
    apply: str = ""           # "module:function" — apply to one job
    ledger_env: str = ""      # env var that overrides the ledger path
    ledger_default: str = ""  # default ledger path ("" = the site keeps no ledger)


SITES: tuple[ApplySite, ...] = (
    ApplySite("tw104_apply", "session", _TOOLS + "tw104_apply_tool:run_tw104_apply",
              session="tw104", logged_out=_TOOLS + "tw104_apply_tool:_looks_logged_out",
              collect=_TOOLS + "tw104_apply_tool:_collect_page_jobs",
              apply=_TOOLS + "tw104_apply_tool:_apply_to_job",
              ledger_env="TW104_LEDGER", ledger_default="data/tw104_applied.json"),
    ApplySite("linkedin_apply", "session", _TOOLS + "linkedin_apply_tool:run_linkedin_apply",
              session="linkedin", logged_out=_TOOLS + "linkedin_apply_tool:_looks_logged_out",
              collect=_TOOLS + "linkedin_apply_tool:_collect_page_jobs",
              apply=_TOOLS + "linkedin_apply_tool:_apply_to_job"),  # LinkedIn itself marks applied jobs
    ApplySite("seek_apply", "session", _TOOLS + "seek_apply_tool:run_seek_apply",
              session="seek", logged_out=_TOOLS + "seek_apply_tool:looks_logged_out",
              ledger_env="SEEK_LEDGER", ledger_default="data/seek_applied.json"),
    ApplySite("tasker_apply", "session", _TOOLS + "tasker_apply_tool:run_tasker_apply",
              session="tasker", logged_out=_TOOLS + "tasker_apply_tool:_looks_logged_out",
              collect=_TOOLS + "tasker_apply_tool:_collect_page_case_ids"),
    # ats_apply before greenhouse_apply: the tracker reads ledgers in this order, and
    # ats_apply also writes the Greenhouse ledger (tracker.SHARED_LEDGERS).
    ApplySite("ats_apply", "board", _TOOLS + "ats_apply_tool:run_ats_apply",
              ledger_env="ATS_LEDGER", ledger_default="data/ats_applied.json"),
    ApplySite("greenhouse_apply", "board", _TOOLS + "greenhouse_apply_tool:run_greenhouse_apply",
              ledger_env="GREENHOUSE_LEDGER", ledger_default="data/greenhouse_applied.json"),
    ApplySite("freelancer_bids", "board", _TOOLS + "freelancer_tool:find_projects",
              ledger_env="FREELANCER_LEDGER", ledger_default="data/freelancer_drafted.json"),
)
_BY_TYPE = {s.job_type: s for s in SITES}


def site(job_type: str) -> ApplySite:
    return _BY_TYPE[job_type]


def resolve(ref: str) -> Callable:
    """The callable a ``"module:name"`` reference names, looked up now — so a
    name patched on that module is the one returned."""
    module, _, name = ref.partition(":")
    return getattr(importlib.import_module(module), name)


def looks_logged_out(job_type: str, page) -> bool:
    """The site's own "signed out?" check for a live page."""
    return resolve(site(job_type).logged_out)(page)


def ledger_path(job_type: str) -> str:
    """Where the site's ledger is right now ("" when it keeps none)."""
    s = site(job_type)
    return os.getenv(s.ledger_env, s.ledger_default) if s.ledger_default else ""


def other_ledgers(job_type: str) -> list[dict]:
    """The ledgers of the other sites applications go to. "Have you applied to
    us before?" is asked about all of them: ats_apply read only its own and told
    Point72 "No" after two greenhouse_apply submissions (live 2027-01-02)."""
    return [load_ledger(path) for jt, path in ledgers() if jt not in (job_type, "freelancer_bids")]


def ledgers() -> list[tuple[str, str]]:
    """(job_type, ledger path) for every site that keeps a ledger."""
    return [(s.job_type, ledger_path(s.job_type)) for s in SITES if s.ledger_default]
