"""Single source of truth (SSOT) for automation job types.

Every automation ("job type") is declared once here as an :class:`AutomationSpec`.
The rest of the system *derives* its per-job-type tables from :data:`REGISTRY`
instead of hand-maintaining parallel copies:

    executor._FLOW_MAP          ← flow_map()        (dispatch: module/class/log)
    settings_store.ALL_AUTOMATIONS ← job_types()    (the allowlist)
    validator._CHECKS           ← checks()          (pass/fail rule)
    evaluator._RUBRICS          ← rubrics()          (LLM-judge rubric)
    flow_steps.FLOW_STEPS       ← step_map()         (step graph, server + client)

This module is intentionally **pure data**: it imports nothing heavy (no crewai,
no flows, no tools), so it is safe to import from low-level modules like
``settings_store`` without risking circular imports. Flow classes are referenced
lazily by ``(flow_module, flow_class)`` strings and imported on demand by the
executor — exactly as the old ``_FLOW_MAP`` did.

Adding a new automation: add one :func:`register` call below, create the flow +
crew, and (until Phase 2 wires the UI from a manifest) the UI form. See
``doc/automation-extensibility-design.md``.
"""
from __future__ import annotations

import importlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import quote

logger = logging.getLogger(__name__)

# Quality-assurance + terminal steps run centrally in the executor after every
# job, so every flow's step graph ends with these. The UI mirrors these markers in ui/js/catalog.js.
_QA: tuple[tuple[str, str], ...] = (("Verify", "Validating result"), ("Evaluate", "Evaluation complete"))
_DONE: tuple[str, str] = ("Done", "completed successfully")


@dataclass(frozen=True)
class Field:
    """A single user input for an automation's run form.

    Consumed by the manifest-driven UI (Phase 2): the browser renders one input
    per field and collects the payload generically from ``data-field`` inputs.
    Automations with a bespoke form (file upload, pipeline builder, …) set
    ``AutomationSpec.custom_ui=True`` instead and keep their hand-written HTML.
    """

    name: str
    type: str  # text | number | url | select | textarea | checkbox
    label: str
    required: bool = False
    default: object = None
    min: float | None = None
    max: float | None = None
    placeholder: str = ""
    help: str = ""  # small hint rendered under the input
    options: tuple[tuple[str, str], ...] = ()  # (value, label) for select


@dataclass(frozen=True)
class Canary:
    """A cheap, **read-only** drift probe for one automation (see ``canary.py``).

    Pure data on purpose: there is no callable here, so a canary cannot be wired
    to an apply / submit / send code path. The runner only ever loads ``url`` and
    *counts* elements (or, for ``kind="http"``, greps a GET response body).

    ``expect`` — every entry must be satisfied:
      * ``kind="browser"``: CSS selectors; each must match at least one element.
      * ``kind="http"``: substrings; each must appear in the response body.
    """

    kind: str  # "browser" | "http"
    url: str  # https target; may contain "{seed}" when seed_url is set
    expect: tuple[str, ...]
    # Tool module whose selectors `expect` mirrors. A unit test asserts each
    # browser selector still appears in that module, so the canary can't quietly
    # probe something the automation no longer relies on.
    source: str = ""
    session: str = ""  # browser_session name whose saved login is loaded; "" = login-free
    headed: bool = False  # site serves headless browsers an empty/blocked page
    # Optional two-step probe: GET seed_url (JSON), read seed_path (dotted, e.g.
    # "jobs.0.id") and substitute it for "{seed}" in url.
    seed_url: str = ""
    seed_path: str = ""
    wait_ms: int = 15000  # how long to wait for client-side rendering


@dataclass(frozen=True)
class AutomationSpec:
    """Everything the platform needs to know about one job type."""

    job_type: str
    name: str  # UI display name
    icon: str  # emoji shown on the picker tile
    rubric: str  # what a good result looks like (LLM-judge grounding)
    validate: Callable[[dict], tuple[bool, str]]  # (passed, reason) — reason used on failure
    steps: tuple[tuple[str, str], ...] = ()  # (label, log-trigger); () when handled specially
    # Dispatch. flow_module is None for job types the executor handles directly
    # (e.g. "pipeline"), which therefore contribute no _FLOW_MAP entry.
    flow_module: str | None = None
    flow_class: str | None = None
    start_log: str = ""
    temperature: float = 0.7
    browser: bool = False  # needs Playwright / a saved browser session
    # Resumable runs: after a restart, an in-flight run of this type that saved a
    # checkpoint is re-launched instead of being marked failed (resume.py). Only
    # set this when every unit of work the flow can be interrupted in is SAFE TO
    # REPEAT — a crash between "work done" and "checkpoint written" re-does it.
    # Flows with outward side effects (auto-apply, email send) must stay False.
    resumable: bool = False
    # Manifest-driven UI (Phase 2). When custom_ui is False, the browser renders
    # the run form from `fields` and derives the run name from `name_template`
    # (a Python str.format template over the payload, falling back to `name`).
    # custom_ui=True keeps a bespoke hand-written form (file upload, pipeline,
    # multi-field flows) — the escape hatch called for in the extensibility RFC.
    fields: tuple[Field, ...] = field(default=())
    name_template: str = ""
    custom_ui: bool = False
    help_note: str = ""  # optional HTML note rendered under a generic form
    desc: str = ""  # one-line description shown on the picker tile
    # Scraper drift detection (E7). `canary` is the nightly read-only probe;
    # `canary_skip` says why a browser automation deliberately has none.
    canary: Canary | None = None
    canary_skip: str = ""
    # Run summary (GET /api/runs/{id}/summary, run_summary.py): the result lists
    # whose items matter most, in order. Items come from these first; a list named
    # "skipped" is reduced to title + reason. () = the largest list (generic).
    summary_lists: tuple[str, ...] = ()
    # Called after a run of this type is stored, as "module:function" (resolved
    # lazily, like flow_module): fn(job_type, run_id, result). Derived data only —
    # it must not raise and cannot change the run. See run_result_hook().
    result_hook: str | None = None
    # Outward side effects (doc/mcp-server-design.md §4.3). "external" = the run can
    # act on the world (submit an application, place a bid, send an email, submit a
    # form). API-token requests for an external type must carry every
    # `safe_overrides` value explicitly (a dry run); None = no safe mode, so the type
    # is UI-only for tokens. Enforced in src/side_effects.py.
    side_effects: str = "none"  # "none" | "external"
    safe_overrides: dict | None = field(default=None, hash=False, compare=False)
    # Résumé tailoring: what the tailored résumé becomes on this site, in words for
    # Admin → Résumé tailoring; "" = the type has no such step. ``resume_tailor_parts``
    # are switches inside one type (ats_apply: one per platform). The switches are
    # the run's default; see settings_store.resume_tailor_on.
    resume_tailor: str = ""
    resume_tailor_parts: tuple[tuple[str, str], ...] = ()


REGISTRY: dict[str, AutomationSpec] = {}

_TAILOR_HELP = ("Rewrites your résumé toward each job — reordering and rewording only, never adding facts. "
                "Any problem falls back to what the run does without it. Default: Admin → Résumé tailoring.")


def _tailor_field(what: str) -> Field:
    return Field("tailor_resume", "checkbox", "Tailor résumé to each job (LLM)", default=False,
                 help=f"{what} {_TAILOR_HELP}")


_TAILOR_RESUME_PATH = Field(
    "resume_path", "text", "Résumé File or Folder (for tailoring)", placeholder="/path/to/resumes",
    help="On the server. Blank = ATS_RESUME_PATH from .env. A folder of role variants picks the one "
         "matching each job.")

# The apply types fold their results into the applications read model.
_TRACK_APPLICATIONS = "src.jobapply.tracker:record_result"


def run_result_hook(job_type: str, run_id: int, result: dict) -> None:
    """Call the spec's ``result_hook`` for a stored run. Never raises."""
    hook = getattr(REGISTRY.get(job_type), "result_hook", None)
    if not hook:
        return
    try:
        module, _, fn = hook.partition(":")
        getattr(importlib.import_module(module), fn)(job_type, run_id, result)
    except Exception:  # noqa: BLE001 — a hook is derived data; the run already succeeded
        logger.exception("result hook %s failed for run %s", hook, run_id)


def register(spec: AutomationSpec) -> AutomationSpec:
    """Add a spec to the registry, rejecting duplicate job types (fail loud)."""
    if spec.job_type in REGISTRY:
        raise ValueError(f"duplicate automation registered: {spec.job_type!r}")
    REGISTRY[spec.job_type] = spec
    return spec


PLUGIN_GROUP = "agent_auto_system.automations"


def load_plugins() -> list[str]:
    """Register automations from external packages via importlib entry points.

    A plugin package exposes an entry point in group ``agent_auto_system.automations``
    pointing at a callable ``def setup(register): register(AutomationSpec(...))``.

    OFF unless ``AUTOMATION_PLUGINS_ENABLED=1``: third-party code executes at
    import, so enabling plugins is an explicit trust decision (see Option F in
    doc/automation-extensibility-design.md). Returns the names loaded.
    """
    if os.getenv("AUTOMATION_PLUGINS_ENABLED", "0") != "1":
        return []
    try:
        from importlib.metadata import entry_points
        eps = list(entry_points(group=PLUGIN_GROUP))
    except Exception as exc:  # noqa: BLE001
        logger.warning("automation plugin discovery failed: %s", exc)
        return []
    loaded: list[str] = []
    for ep in eps:
        try:
            ep.load()(register)  # the plugin calls register() for each spec
            loaded.append(ep.name)
            logger.info("loaded automation plugin %r", ep.name)
        except Exception as exc:  # noqa: BLE001 — a bad plugin must not crash boot
            logger.warning("automation plugin %r failed to load: %s", ep.name, exc)
    return loaded


_plugins_loaded = False


def ensure_plugins_loaded() -> None:
    """Load plugins on first use (idempotent), not at import.

    Keeps this module's import a pure, side-effect-free data load (so low-level
    importers like settings_store stay safe), and defers any third-party code to
    the first time a derived table is built. A no-op when plugins are disabled.
    """
    global _plugins_loaded
    if not _plugins_loaded:
        _plugins_loaded = True
        load_plugins()


# ── Derivation helpers ──────────────────────────────────────────────────────
# Each returns a plain dict/list with the exact shape its consumer expects, so
# the consumer keeps its public symbol name and behavior unchanged. Each triggers
# a one-time plugin load first, so plugin-registered specs are always included.

def job_types() -> list[str]:
    """Every registered job type — the allowlist (ALL_AUTOMATIONS)."""
    ensure_plugins_loaded()
    return list(REGISTRY)


def is_resumable(job_type: str) -> bool:
    """Whether a stale run of this job type may be resumed from its checkpoint."""
    ensure_plugins_loaded()
    s = REGISTRY.get(job_type)
    return bool(s and s.resumable)


def has_side_effects(job_type: str) -> bool:
    """Whether a run of this type can act on the outside world (§4.3)."""
    ensure_plugins_loaded()
    s = REGISTRY.get(job_type)
    return bool(s and s.side_effects == "external")


def flow_map() -> dict[str, tuple[str, str, str]]:
    """job_type → (flow_module, flow_class, start_log) for flow-backed types."""
    ensure_plugins_loaded()
    return {
        jt: (s.flow_module, s.flow_class, s.start_log)
        for jt, s in REGISTRY.items()
        if s.flow_module and s.flow_class
    }


def checks() -> dict[str, Callable[[dict], tuple[bool, str]]]:
    """job_type → validation predicate (validator._CHECKS)."""
    ensure_plugins_loaded()
    return {jt: s.validate for jt, s in REGISTRY.items()}


def rubrics() -> dict[str, str]:
    """job_type → LLM-judge rubric (evaluator._RUBRICS)."""
    ensure_plugins_loaded()
    return {jt: s.rubric for jt, s in REGISTRY.items()}


def step_map() -> dict[str, list[tuple[str, str]]]:
    """job_type → ordered [(label, trigger)] for types that define steps."""
    ensure_plugins_loaded()
    return {jt: list(s.steps) for jt, s in REGISTRY.items() if s.steps}


def canaries() -> dict[str, Canary]:
    """job_type → drift canary, for the automations that declare one."""
    ensure_plugins_loaded()
    return {jt: s.canary for jt, s in REGISTRY.items() if s.canary is not None}


def resume_tailor_targets() -> list[dict]:
    """Every résumé-tailoring switch: ``[{key, job_type, part, label, how}]``, a
    type's own switch (``part`` = "") before its parts."""
    out = []
    for jt, s in REGISTRY.items():
        if s.resume_tailor:
            out.append({"key": jt, "job_type": jt, "part": "", "label": s.name, "how": s.resume_tailor})
            out += [{"key": f"{jt}:{part}", "job_type": jt, "part": part, "label": label, "how": ""}
                    for part, label in s.resume_tailor_parts]
    return out


def manifest() -> list[dict]:
    """Serialize the registry for the browser (GET /api/automations/manifest).

    Drives the picker tiles, the generic run form + payload collection, and the
    live step graph — so a new automation with standard fields needs no UI edits.
    ``custom_ui`` types still ship a hand-written form; the UI shows that instead.
    """
    ensure_plugins_loaded()
    out = []
    for jt, s in REGISTRY.items():
        out.append({
            "job_type": jt,
            "name": s.name,
            "icon": s.icon,
            "desc": s.desc,
            "browser": s.browser,
            "custom_ui": s.custom_ui,
            "side_effects": s.side_effects,
            "safe_overrides": s.safe_overrides,
            "name_template": s.name_template,
            "help_note": s.help_note,
            "steps": [[label, trigger] for label, trigger in s.steps],
            "fields": [
                {
                    "name": f.name, "type": f.type, "label": f.label,
                    "required": f.required, "default": f.default,
                    "min": f.min, "max": f.max, "placeholder": f.placeholder,
                    "help": f.help, "options": [list(o) for o in f.options],
                }
                for f in s.fields
            ],
        })
    return out


def _canary_problems(s: AutomationSpec) -> list[str]:
    c = s.canary
    if c is None:
        return []
    out: list[str] = []
    if s.canary_skip:
        out.append("canary and canary_skip are mutually exclusive")
    if c.kind not in ("browser", "http"):
        out.append(f"canary kind {c.kind!r} is not browser/http")
    if not c.url.startswith("https://"):
        out.append("canary url must be https")
    if not c.expect or not all(c.expect):
        out.append("canary expects nothing")
    if bool(c.seed_url) != bool(c.seed_path) or bool(c.seed_url) != ("{seed}" in c.url):
        out.append("canary seed_url, seed_path and a {seed} placeholder go together")
    if c.kind == "http" and (c.session or c.headed):
        out.append("an http canary has no session/headed browser")
    return out


def validate_registry() -> list[str]:
    """Return a list of consistency problems (empty == healthy).

    Used by a startup check / test so a misregistered automation fails loud
    instead of silently vanishing from a dropdown.
    """
    ensure_plugins_loaded()
    problems: list[str] = []
    for jt, s in REGISTRY.items():
        if s.job_type != jt:
            problems.append(f"{jt}: job_type mismatch ({s.job_type!r})")
        if not s.name or not s.icon:
            problems.append(f"{jt}: missing name/icon")
        if not s.rubric:
            problems.append(f"{jt}: missing rubric")
        if not callable(s.validate):
            problems.append(f"{jt}: validate is not callable")
        # A flow-backed type needs both module and class.
        if bool(s.flow_module) != bool(s.flow_class):
            problems.append(f"{jt}: flow_module/flow_class must be set together")
        if s.side_effects not in ("none", "external"):
            problems.append(f"{jt}: side_effects must be 'none' or 'external'")
        if s.side_effects == "external" and s.resumable:
            problems.append(f"{jt}: an external (side-effecting) type cannot be resumable")
        if s.safe_overrides is not None and s.side_effects != "external":
            problems.append(f"{jt}: safe_overrides only make sense for external types")
        problems.extend(f"{jt}: {p}" for p in _canary_problems(s))
    return problems


# ══════════════════════════════════════════════════════════════════════════════
# Registrations. One entry per automation — the single place these facts live.
# ══════════════════════════════════════════════════════════════════════════════

register(AutomationSpec(
    job_type="google_form_fill", side_effects="external", desc='Auto-fill any Google Form', custom_ui=True, name="Form Fill", icon="📋",
    flow_module="src.automation.flows.form_fill_flow", flow_class="FormFillFlow",
    start_log="Launching form fill agent...", temperature=0.0, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Inspect Form", "Inspecting Google Form"), ("Submit", "Form submission attempted"),
           *_QA, _DONE),
    validate=lambda r: (r.get("submitted") is True, "form not submitted"),
    rubric="The form was actually submitted (submitted=true) with sensible field values.",
    # The inspector parses FB_PUBLIC_LOAD_DATA_ out of the public viewform HTML.
    # Probed with a plain GET of the demo form — nothing is ever submitted.
    canary=Canary(
        kind="http",
        url="https://docs.google.com/forms/d/e/1FAIpQLSc0E2-jTMy8WNFLlHc5rG4zw3U1QaCykBra3mdqFv0DNb8i9Q/viewform",
        expect=("FB_PUBLIC_LOAD_DATA_",),
        source="src.automation.tools.google_form_tools",
    ),
))

register(AutomationSpec(
    job_type="web_scraper", desc='Scrape full page content & summary', name="Web Scraper", icon="🌐",
    flow_module="src.automation.flows.web_scraper_flow", flow_class="WebScraperFlow",
    start_log="Launching web scraper agent...", temperature=0.1,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Scrape", "scraper agent reading"), ("Analyze", "generated summary"),
           *_QA, _DONE),
    validate=lambda r: (
        bool(r.get("content") or r.get("title") or r.get("summary") or r.get("data")),
        "no content scraped",
    ),
    rubric="Substantive page content/title/summary was extracted for the target URL.",
    name_template="Scrape: {url}",
    fields=(
        Field("url", "url", "URL to Scrape", required=True, placeholder="https://example.com"),
    ),
))

register(AutomationSpec(
    job_type="hacker_news_digest", desc='Top HN stories with AI summary', name="HN Digest", icon="🔶",
    flow_module="src.automation.flows.hn_digest_flow", flow_class="HNDigestFlow",
    start_log="Contacting Hacker News API...", temperature=0.4,
    steps=(("Start", "Starting"), ("Validate", "Fetching top"),
           ("Digest", "Digest generated"), *_QA, _DONE),
    validate=lambda r: (
        bool(r.get("stories") or r.get("digest") or r.get("items") or r.get("answer")),
        "no stories in result",
    ),
    rubric="Several real HN stories are present with titles and a useful digest.",
    name_template="HN Digest (top {limit})",
    fields=(
        Field("limit", "number", "Number of Stories (1–10)", default=5, min=1, max=10),
    ),
))

register(AutomationSpec(
    job_type="x_scraper", desc='Recent posts from any X profile', custom_ui=True, name="X Scraper", icon="✕",
    flow_module="src.automation.flows.x_scraper_flow", flow_class="XScraperFlow",
    start_log="Connecting to X profile scraper...", temperature=0.3, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Validated payload"),
           ("Fetch", "Fetching posts"), ("Analyze", "Analysis complete"), *_QA, _DONE),
    validate=lambda r: (
        bool(r.get("posts") or r.get("profile") or r.get("summary") or r.get("data")),
        "no profile data found",
    ),
    rubric="Real profile/post data was captured, not empty or an error page.",
    canary_skip=(
        "Logged-out x.com needs a POST guest-token handshake, which the canary's "
        "read-only network guard blocks; the nitter mirrors the tool tries first "
        "come and go too often to page on."
    ),
))

register(AutomationSpec(
    job_type="email_sender", side_effects="external", desc='Send email to multiple recipients', custom_ui=True, name="Email Sender", icon="✉️",
    flow_module="src.automation.flows.email_sender_flow", flow_class="EmailSenderFlow",
    start_log="Preparing email delivery...", temperature=0.7,
    steps=(("Start", "Starting"), ("Validate", "Sending to"),
           ("Send", "Connecting to Gmail"), *_QA, _DONE),
    validate=lambda r: (r.get("sent") is True, "email not sent"),
    rubric="The email was sent (sent=true) with a coherent subject and body.",
))

register(AutomationSpec(
    job_type="google_sheet_reader", desc='Fetch & analyze Google Sheets', name="Sheet Reader", icon="📊",
    flow_module="src.automation.flows.google_sheet_flow", flow_class="GoogleSheetFlow",
    start_log="Connecting to Google Sheets...", temperature=0.1,
    steps=(("Start", "Starting"), ("Validate", "Validated sheet URL"),
           ("Fetch", "Fetching Google Sheet"), ("Analyze", "Analyzing sheet data"), *_QA, _DONE),
    validate=lambda r: (
        bool(r.get("columns") or r.get("data") or r.get("summary")),
        "no sheet data returned",
    ),
    rubric="Real sheet data was returned (columns/rows/summary), not empty or placeholder.",
    name_template="Sheet Reader",
    fields=(
        Field("url", "text", "Google Sheet URL", required=True,
              placeholder="https://docs.google.com/spreadsheets/d/…",
              help="Paste any Google Sheets URL — share link, edit link, or CSV export URL"),
        Field("limit", "number", "Max Rows (1–500)", default=200, min=1, max=500),
    ),
))

register(AutomationSpec(
    job_type="shopee_seller_scraper", desc='Collect sellers from top products', name="Shopee Sellers", icon="🛒",
    flow_module="src.automation.flows.shopee_seller_flow", flow_class="ShopeeSellerFlow",
    start_log="Loading Shopee session...", temperature=0.2, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Validated payload for keyword"),
           ("Search", "Loading Shopee session"), ("Collect", "Seller collection complete"),
           *_QA, _DONE),
    validate=lambda r: (bool(r.get("sellers")), "no sellers found"),
    rubric="A non-empty list of sellers with plausible fields was returned.",
    canary=Canary(
        kind="browser", session="shopee",
        url="https://shopee.tw/search?keyword=%E8%80%B3%E6%A9%9F&page=0",
        expect=('a[href*="-i."]',),
        source="src.automation.tools.shopee_scraper_tool",
    ),
    name_template="Shopee: {keyword}",
    fields=(
        Field("keyword", "text", "Search Keyword", required=True,
              placeholder="e.g. 無線耳機 / wireless earbuds"),
        Field("limit", "number", "Number of Products (1–100)", default=5, min=1, max=100),
    ),
    help_note=(
        "Requires a saved Shopee login session. Run "
        "<code>uv run python scripts/shopee_login.py</code> once, then set "
        "<code>SHOPEE_STORAGE_STATE</code> in <code>.env</code>."
    ),
))

register(AutomationSpec(
    job_type="profit_health_check", desc='Upload Shopee CSVs → profit report', custom_ui=True, name="利潤健檢", icon="🧾",
    flow_module="src.automation.flows.profit_health_flow", flow_class="ProfitHealthFlow",
    start_log="解析 CSV，計算利潤健檢...", temperature=0.2,
    steps=(("Start", "Starting"), ("Load CSV", "Loaded CSVs"),
           ("驗證", "蝦皮資料驗證員"), ("修正", "蝦皮資料修正員"),
           ("分析", "蝦皮利潤分析師"), ("建議", "蝦皮營運行動建議員"),
           ("PDF", "PDF 報告"), *_QA, _DONE),
    validate=lambda r: (
        bool(r.get("skus") or r.get("action_items") or r.get("recommendations")),
        "no profit analysis in result",
    ),
    rubric="Concrete SKU-level analysis with actionable recommendations is present.",
))

register(AutomationSpec(
    resume_tailor="Tasker takes no résumé: the tailored résumé gives the proposal writer its facts",
    job_type="tasker_apply", side_effects="external", safe_overrides={"dry_run": True}, result_hook=_TRACK_APPLICATIONS, summary_lists=("applied", "skipped"), desc='Auto-apply to tasker.com.tw cases', custom_ui=True, name="Tasker 自動提案", icon="🧰",
    flow_module="src.jobapply.flows.tasker_apply_flow", flow_class="TaskerApplyFlow",
    start_log="Loading tasker.com.tw session...", temperature=0.5, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Login", "Loading tasker.com.tw session"), ("Apply", "run complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("applied"), list) and r.get("cases_found") is not None,
        "no cases processed",
    ),
    rubric=("Cases were found and an accurate applied[] list reflects real submissions; "
            "when a task_filter was used, cases skipped as 'filtered out' with a reason are "
            "correct behavior, not failures."),
    canary=Canary(
        kind="browser", session="tasker",
        url="https://www.tasker.com.tw/cases",
        expect=('a[href*="/cases/"]',),
        source="src.jobapply.tools.tasker_apply_tool",
    ),
))

register(AutomationSpec(
    resume_tailor="104 only takes a résumé saved on the site: the most relevant tailored bullets are added to the 自我推薦信",
    job_type="tw104_apply", side_effects="external", safe_overrides={"dry_run": True}, result_hook=_TRACK_APPLICATIONS, summary_lists=("applied", "skipped"), desc='Auto-apply to 104.com.tw job openings', custom_ui=True, name="104 自動應徵", icon="💼",
    flow_module="src.jobapply.flows.tw104_apply_flow", flow_class="TW104ApplyFlow",
    start_log="Loading 104.com.tw session...", temperature=0.2, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Login", "Loading 104.com.tw session"), ("Apply", "run complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("applied"), list) and r.get("jobs_found") is not None,
        "no jobs processed",
    ),
    rubric=("Jobs were found and an accurate applied[] list reflects real applications "
            "(a submission counts only when the site confirmed /job/apply/done/); jobs "
            "skipped as already-applied or 'filtered out' with a reason are correct "
            "behavior, not failures."),
    # The job search is public, so this probe is login-free: an expired 104
    # session can never masquerade as listing drift. Headed because 104 serves
    # headless browsers an empty result list (same reason the tool is headed).
    canary=Canary(
        kind="browser", headed=True,
        url="https://www.104.com.tw/jobs/search/?keyword=python&order=1&page=1",
        expect=("a[href*='/job/']",),
        source="src.jobapply.tools.tw104_listing",
    ),
))

register(AutomationSpec(
    resume_tailor="Uploads a tailored PDF at the résumé step (LinkedIn keeps it in your saved résumés)",
    job_type="linkedin_apply", side_effects="external", safe_overrides={"dry_run": True}, result_hook=_TRACK_APPLICATIONS, summary_lists=("applied", "external", "skipped"), desc='Auto-apply to LinkedIn Easy Apply jobs', custom_ui=True, name="LinkedIn Easy Apply", icon="🔗",
    flow_module="src.jobapply.flows.linkedin_apply_flow", flow_class="LinkedInApplyFlow",
    start_log="Loading LinkedIn session...", temperature=0.2, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Login", "Loading LinkedIn session"), ("Apply", "run complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("applied"), list) and r.get("jobs_found") is not None,
        "no jobs processed",
    ),
    rubric=("Jobs were found and an accurate applied[] list reflects real applications "
            "(a submission counts only when LinkedIn confirmed the 'application was sent' "
            "banner); jobs skipped as already-applied, 'filtered out', or for a job type "
            "not requested, with a reason, are correct behavior, not failures. With "
            "include_external, external-apply jobs are listed in external[] (not applied "
            "to here) — that is correct behavior too. With external_only, no Easy Apply "
            "job is opened: applied[] is empty and Easy Apply jobs are skipped by design."),
    # TODO(verify live): the /jobs/search-results/ "AI search" UI may hydrate
    # its card list over POST (server-driven UI / RSC actions), which the
    # read-only guard aborts — the probe would then report `failed` every night.
    # Nothing in the tool's code shows which requests carry the cards (it just
    # waits on the rendered DOM), so the guard is NOT loosened on a guess. Check
    # with `uv run python scripts/run_canaries.py --only linkedin_apply`: a
    # failure detail listing "read-only guard blocked … POST www.linkedin.com"
    # means an allowlist for those read endpoints (this probe only) is needed.
    canary=Canary(
        kind="browser", session="linkedin", headed=True,
        url="https://www.linkedin.com/jobs/search-results/?keywords=software+engineer&f_AL=true",
        expect=("[componentkey^='job-card-component-ref-'], [data-job-id]",),
        source="src.jobapply.tools.linkedin_listing",
    ),
))

register(AutomationSpec(
    resume_tailor="Pastes the tailored résumé as text",
    job_type="greenhouse_apply", side_effects="external", safe_overrides={"dry_run": True}, result_hook=_TRACK_APPLICATIONS, summary_lists=("applied", "skipped"), desc='Auto-apply to jobs on Greenhouse boards', name="Greenhouse Apply", icon="🌱",
    flow_module="src.jobapply.flows.greenhouse_apply_flow", flow_class="GreenhouseApplyFlow",
    start_log="Discovering Greenhouse jobs...", temperature=0.2, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Discover", "Discovering Greenhouse jobs"), ("Apply", "run complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("applied"), list) and r.get("jobs_found") is not None,
        "no jobs processed",
    ),
    rubric=("Matching jobs were found and an accurate applied[] list reflects real "
            "applications (a submission counts only when Greenhouse showed its "
            "confirmation page); jobs skipped as already-applied, 'filtered out', or "
            "for an unanswerable required question are correct behavior, not failures."),
    # Two-step, login-free: take a live job id from the public Job Board API,
    # open its application form and check the fields + Submit button the filler
    # targets are still there (counted, never touched).
    canary=Canary(
        kind="browser",
        seed_url="https://boards-api.greenhouse.io/v1/boards/figma/jobs", seed_path="jobs.0.id",
        url="https://job-boards.greenhouse.io/embed/job_app?for=figma&token={seed}",
        expect=("[id='first_name']",
                "button[type='submit']:has-text('Submit'), "
                "button:has-text('Submit application'), input[type='submit']"),
        source="src.jobapply.tools.greenhouse_apply_tool",
    ),
    name_template="Greenhouse: {boards}",
    fields=(
        Field("boards", "text", "Job Boards", required=True,
              placeholder="appier, figma, discord",
              help="Greenhouse board tokens or URLs, comma-separated. A job URL applies to that one job."),
        Field("keywords", "text", "Role / Title Keywords", placeholder="SWE, backend, SRE",
              help="Comma-separated; a job matches if its title contains every word of any phrase. "
                   "Shorthand like SWE / SDE / BE / SRE / ML is expanded. Blank = all."),
        Field("location", "text", "Job Location Filter", placeholder="Remote, Taipei",
              help="Comma-separated substrings of the job's location. Blank = any."),
        Field("first_name", "text", "First Name", required=True),
        Field("last_name", "text", "Last Name", required=True),
        Field("email", "text", "Email", required=True),
        Field("phone", "text", "Phone", placeholder="+886 912 345 678"),
        Field("resume_path", "text", "Resume Path (on server)", placeholder="/path/to/resume.pdf",
              help="Blank = GREENHOUSE_RESUME_PATH from .env. A folder (or comma-separated "
                   "files) of role variants — e.g. swe / ai / infra — picks the one matching "
                   "each job title."),
        Field("current_location", "text", "Where You Are Based", placeholder="Taipei, Taiwan"),
        Field("linkedin_url", "url", "LinkedIn URL"),
        Field("github_url", "url", "GitHub URL"),
        Field("website_url", "url", "Website / Portfolio"),
        Field("years_experience", "number", "Years of Experience", default=3, min=0, max=50),
        Field("salary_expectation", "text", "Salary Expectation", default="70000 SGD / year",
              placeholder="e.g. 120000 USD",
              help="Answers expected-salary / compensation questions."),
        Field("current_salary", "text", "Current / Last Drawn Salary",
              help="Answers 'last drawn salary' questions. Blank leaves them unanswered (job skipped if required)."),
        Field("notice_period", "text", "Notice Period", default="1 month",
              help="Answers notice-period / 'how soon can you start' questions; mapped onto the closest option."),
        Field("languages", "text", "Spoken Languages", default="English, Chinese",
              help="Comma-separated. Picks every matching option in a language list "
                   "(Chinese matches Mandarin), and answers 'Can you speak X fluently?' Yes/No."),
        Field("programming_languages", "text", "Programming Languages", default="Python, Java, JavaScript",
              help="Comma-separated. When options pair a language with a level (Java Beginner / Advanced), "
                   "only entries written with one count, e.g. 'Python: Advanced, Java: Advanced'."),
        Field("ai_experience", "text", "AI / LLM Experience", default="5 years",
              help="Answers 'describe your experience with AI / LLMs' questions."),
        Field("reason_for_leaving", "text", "Reason For Leaving", default="Looking for more challenging opportunities."),
        Field("has_criminal_record", "checkbox", "Has a criminal conviction", default=False,
              help="Answers 'have you ever been convicted of a criminal offence?'."),
        Field("work_authorized", "checkbox", "Authorized to work where the job is", default=True),
        Field("needs_sponsorship", "checkbox", "Needs visa sponsorship", default=False),
        Field("authorized_countries", "text", "Authorized To Work In", placeholder="Taiwan",
              help="Countries you may work in. A question naming another country "
                   "(e.g. 'authorized to work in the US?') is answered No / needs sponsorship."),
        Field("citizen_countries", "text", "Citizen / Permanent Resident Of", placeholder="Taiwan",
              help="Countries where you never need visa sponsorship. A sponsorship question for a job "
                   "there, or for a worldwide-remote job you would do from there, is answered No even "
                   "with 'Needs visa sponsorship' on. Leave blank if you are there on a temporary visa."),
        Field("school", "text", "School (highest degree)", placeholder="National Taiwan University",
              help="Used by boards that require an Education section."),
        Field("degree", "text", "Degree", placeholder="Master's Degree"),
        Field("discipline", "text", "Discipline", placeholder="Physics"),
        Field("school_years", "text", "Studied (YYYY-YYYY)", placeholder="2011-2013",
              help="Start and end year of that degree, for boards whose Education block "
                   "requires a start / end date year. One year = the graduation year."),
        Field("current_company", "text", "Current / Last Employer",
              help="Used by boards that require an Employment section."),
        Field("current_title", "text", "Current / Last Title"),
        Field("current_start", "text", "Started (YYYY-MM)", placeholder="2025-06"),
        Field("extra_answers", "textarea", "Extra Answers",
              placeholder="notice period: 2 weeks\nstart date: Immediately",
              help="One 'keyword: answer' per line; matched against question labels before any other rule."),
        Field("cover_letter", "textarea", "Cover Letter",
              help="Uploaded as a .txt where the form has a cover-letter field."),
        Field("candidate_background", "textarea", "Candidate Background (for LLM answers)",
              help="Your own summary. When set, the LLM answers required screening questions "
                   "from it — and abstains (job skipped) when it can't answer truthfully. "
                   "Every answer must quote its evidence from your own text (checked). The run "
                   "lists what it wrote in llm_answered, and what it couldn't answer in "
                   "llm_declined."),
        Field("answer_from_resume", "checkbox", "LLM answers may also use your résumé text",
              default=False,
              help="Lets the screening answerer read the résumé at Resume Path (and your saved "
                   "default answers), and turns it on even without a Candidate Background."),
        Field("llm_answer_scope", "select", "LLM May Answer", default="all",
              options=(("all", "Choice and free-text questions"),
                       ("select", "Choice questions only (never writes text)"))),
        Field("llm_sensitive", "select", "Sensitive Questions (authorization, pay, dates, licences…)",
              default="answer",
              options=(("answer", "LLM answers from your facts, flagged for review"),
                       ("skip", "Never ask the LLM (job skipped, question reported)")),
              help="Either way the answer must quote evidence found in your own text. Check "
                   "llm_answered on a dry run before submitting."),
        Field("task_filter", "textarea", "Relevance Filter (LLM)",
              placeholder="Only backend / platform roles; no management"),
        Field("tailor_resume", "checkbox", "Tailor résumé to each job (LLM)",
              default=False,
              help="The LLM rewrites your résumé toward each job's description — reordering and "
                   "rewording only, never adding facts — and it is pasted where the form takes text "
                   "(Greenhouse's 'Enter manually'), else uploaded as a PDF. Reads the résumé file's "
                   "text (.pdf / .txt / .md; a scanned PDF is read by the LLM). With a folder of role "
                   "variants, the picked one is the base and the others may lend it a bullet. Any "
                   "problem falls back to the original file. Default: Admin → Résumé tailoring."),
        Field("max_applications", "number", "Max Applications (1–200)", default=5, min=1, max=200),
        Field("max_per_board", "number", "Max Applications Per Company (0 = no cap)", default=0, min=0, max=50),
        Field("max_scans_per_board", "number", "Max Jobs Examined Per Company (0 = no cap)", default=0, min=0, max=500,
              help="Stops a big board whose forms keep getting skipped from eating the run's time."),
        Field("create_workday_accounts", "checkbox", "Create Workday accounts (one per employer)",
              default=False,
              help="Workday needs an account at each employer. When on, a missing one is created "
                   "with your e-mail and a generated password, saved to data/workday_accounts.json "
                   "on this server (git-ignored). Happens even in a dry run."),
        Field("dry_run", "checkbox", "Dry run — fill forms but don't Submit", default=True),
    ),
    help_note=(
        "No login needed — jobs come from Greenhouse's public Job Board API. Opens a "
        "visible Chrome window to fill forms (reCAPTCHA rejects headless). Jobs with a "
        "required question we can't answer are skipped and listed so you can add them "
        "to <b>Extra Answers</b>."
    ),
))

register(AutomationSpec(
    resume_tailor="No résumé on the site: the tailored résumé gives the proposal writer its facts",
    job_type="freelancer_bids", side_effects="external", safe_overrides={"submit_bids": False}, result_hook=_TRACK_APPLICATIONS, summary_lists=("drafted", "skipped"), desc="Find Freelancer.com projects and draft bid proposals",
    name="Freelancer Bids", icon="🪙",
    flow_module="src.jobapply.flows.freelancer_bids_flow", flow_class="FreelancerBidsFlow",
    start_log="Searching Freelancer.com projects", temperature=0.5,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Search", "Searching Freelancer.com projects"), ("Draft", "drafting complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("drafted"), list) and r.get("projects_found") is not None,
        "no projects processed",
    ),
    rubric=("Matching Freelancer.com projects were found and each drafted proposal is specific to "
            "its project, uses only facts from the candidate background (no invented experience, "
            "clients or links), contains no price or placeholders, and ends with a question. "
            "Projects the background doesn't fit are declined (skipped with a reason), not "
            "drafted. Bids are placed only when submit_bids is on and only for drafted projects; "
            "each drafted[].bid reports placed / not_placed / failed with a reason."),
    # Read-only probe of the official public search endpoint the tool uses.
    canary=Canary(
        kind="http",
        url="https://www.freelancer.com/api/projects/0.1/projects/active/?query=python&limit=1&compact=true",
        expect=('"success"', '"projects"'),
        source="src.jobapply.tools.freelancer_tool",
    ),
    name_template="Freelancer: {keywords}",
    fields=(
        Field("keywords", "text", "Search Keywords", required=True, placeholder="python, django, web scraping",
              help="Comma-separated; one Freelancer.com search per keyword (max 5). A project matches when "
                   "its title or skills contain a keyword."),
        Field("candidate_background", "textarea", "Your Background", required=True,
              help="Skills, experience and links the proposals may use — the only facts about you the LLM "
                   "is allowed to state. Projects your background doesn't fit are declined, not drafted."),
        Field("min_budget_usd", "number", "Min Budget (USD)", default=0, min=0,
              help="Skip projects whose budget can't reach this (converted to USD). 0 = any."),
        Field("max_budget_usd", "number", "Max Budget (USD)", default=0, min=0,
              help="Skip projects whose budget starts above this. 0 = any."),
        Field("project_type", "select", "Project Type", default="any",
              options=(("any", "Fixed or hourly"), ("fixed", "Fixed price"), ("hourly", "Hourly"))),
        Field("max_bids", "number", "Max Existing Bids", default=50, min=0,
              help="Skip crowded projects with more bids than this. 0 = any."),
        Field("max_drafts", "number", "Proposals To Draft (1–25)", default=5, min=1, max=25),
        Field("proposal_template", "textarea", "Proposal Template (optional)",
              help="Reusable text (portfolio links, sign-off) kept verbatim; the rest is tailored."),
        _tailor_field("The proposal may also use facts from your résumé, rewritten toward the post."),
        _TAILOR_RESUME_PATH,
        Field("task_filter", "textarea", "Relevance Filter (LLM, optional)",
              placeholder="Only backend / data work; no WordPress"),
        Field("submit_bids", "checkbox", "Place the bids (uses FREELANCER_OAUTH_TOKEN)", default=False,
              help="Off = draft only. On = each drafted proposal is placed as a real bid at the suggested "
                   "amount (capped by Proposals To Draft). Bids may use your account's bid credits."),
        Field("bid_period_days", "number", "Delivery Time On Bids (days)", default=7, min=1, max=365),
        Field("milestone_percentage", "number", "Milestone Request (% of bid)", default=100, min=0, max=100),
    ),
    help_note=(
        "Searches Freelancer.com's official public API (no login) and drafts a proposal and a suggested "
        "bid per matching project. By default nothing is sent; tick <b>Place the bids</b> (with "
        "FREELANCER_OAUTH_TOKEN set on the server) to place them. Projects already drafted or bid on "
        "in an earlier run are skipped."
    ),
))

register(AutomationSpec(
    resume_tailor="The tailored résumé gives the proposal writer its facts",
    job_type="proposal_drafts", result_hook=_TRACK_APPLICATIONS, summary_lists=("drafted", "skipped"),
    desc="Paste freelance job posts (Contra, Lancers, Wishket…) and get a tailored proposal for each",
    name="Proposal Drafts", icon="✍️",
    flow_module="src.jobapply.flows.proposal_drafts_flow", flow_class="ProposalDraftsFlow",
    start_log="Reading pasted job posts", temperature=0.5,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Draft", "drafting complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("drafted"), list) and r.get("posts_found"),
        "no job posts parsed",
    ),
    rubric=("Each drafted proposal is specific to its pasted job post, is written in the requested "
            "language, uses only facts from the candidate background (no invented experience, clients "
            "or links), contains no price or placeholders, and ends with a question. Posts the "
            "background doesn't fit are declined (skipped with a reason), not drafted."),
    name_template="Proposals: {platform}",
    fields=(
        Field("platform", "text", "Platform", default="Contra", placeholder="Contra",
              help="Where the posts come from; used only in the wording. Nothing is sent to the site."),
        Field("jobs_text", "textarea", "Job Posts", required=True,
              placeholder="Senior Python engineer for an AI agent MVP\nhttps://contra.com/opportunity/…\n"
                          "We need…\n---\nNext post title\n…",
              help="Paste up to 25 posts, separated by a line of three dashes (---). The first line of "
                   "each post is its title; a link anywhere in it is kept with the draft."),
        Field("candidate_background", "textarea", "Your Background",
              placeholder="Leave empty to use data/candidate_background.txt",
              help="Skills, experience and links the proposals may use — the only facts about you the "
                   "LLM is allowed to state. Posts your background doesn't fit are declined, not drafted. "
                   "Empty = the saved data/candidate_background.txt on the server (git-ignored)."),
        Field("language", "select", "Proposal Language", default="English",
              options=(("English", "English"), ("Japanese", "日本語"), ("Korean", "한국어"),
                       ("Traditional Chinese", "繁體中文"))),
        Field("max_drafts", "number", "Proposals To Draft (1–25)", default=10, min=1, max=25),
        Field("proposal_template", "textarea", "Proposal Template (optional)",
              help="Reusable text (portfolio links, sign-off) kept verbatim; the rest is tailored."),
        _tailor_field("The proposal may also use facts from your résumé, rewritten toward the post."),
        _TAILOR_RESUME_PATH,
        Field("task_filter", "textarea", "Relevance Filter (LLM, optional)",
              placeholder="Only backend / AI / full-stack work; no design-only jobs"),
    ),
    help_note=(
        "For sites whose terms forbid bots (e.g. Contra): copy the posts yourself and paste them here. "
        "This never opens or logs in to the site — review each draft and submit it there yourself."
    ),
))

register(AutomationSpec(
    job_type="resume_tailor", result_hook="src.jobapply.resume_space:save_run", summary_lists=("jobs",), browser=True,
    desc="Tailor your résumé to a list of jobs, with a diff, a score and suggestions",
    name="Resume Tailor", icon="📝",
    flow_module="src.jobapply.flows.resume_tailor_flow", flow_class="ResumeTailorFlow",
    start_log="Reading job descriptions and résumés", temperature=0.2,
    canary_skip="Reads whatever job link the user gives; there is no one page to watch.",
    steps=(("Start", "Starting"), ("Validate", "Payload validated"), ("Résumés", "Résumé versions"),
           ("Tailor", "Résumé report ready"), *_QA, _DONE),
    validate=lambda r: (
        any(j.get("tailored") for j in r.get("jobs") or [] if isinstance(j, dict)),
        "no résumé was tailored" + "".join(
            f"; {j.get('reason')}" for j in (r.get("jobs") or [])[:3] if isinstance(j, dict) and j.get("reason")),
    ),
    rubric=("Each readable job has a complete tailored résumé written for that job, using only facts from "
            "the candidate's own résumé versions; a fit score that agrees with its requirement list (missing "
            "must-haves are listed, not hidden); and specific suggestions that never advise claiming untrue "
            "experience. A closed or unreadable posting reported as failed with its reason is correct behaviour."),
    name_template="Resume Tailor",
    fields=(
        Field("jobs", "textarea", "Jobs", required=True,
              placeholder="https://company.example/careers/123\nhttps://boards.example/jobs/456\n---\n"
                          "Senior Engineer\nPasted job description…",
              help="Up to 10. Links one per line; to paste a description instead, put it between lines of "
                   "three dashes (---). Paste it when a page needs a login."),
        Field("resume_path", "text", "Résumé File or Folder",
              placeholder="~/Desktop/job_cv_new",
              help="On this server: one .pdf / .txt / .md, or a folder of versions for different roles "
                   "(ai / infra / swe in the file name). The best match is picked per job, and the others may "
                   "lend it facts. Empty = ATS_RESUME_PATH."),
        Field("report_language", "select", "Report Language", default="Traditional Chinese",
              options=(("Traditional Chinese", "繁體中文"), ("English", "English")),
              help="For the evaluation and suggestions. The résumé keeps its own language."),
    ),
    help_note=("Nothing is submitted. When the run finishes, open it on the <strong>Résumés</strong> page to "
               "see the job, both résumés, the diff, the score and the suggestions."),
))

register(AutomationSpec(
    resume_tailor="Uploads a tailored PDF (Greenhouse: pasted as text), per platform below",
    resume_tailor_parts=(("greenhouse", "Greenhouse"), ("ashby", "Ashby"), ("workable", "Workable"),
                         ("workday", "Workday"), ("smartrecruiters", "SmartRecruiters"),
                         ("recruitee", "Recruitee"), ("teamtailor", "Teamtailor"), ("lever", "Lever")),
    job_type="ats_apply", side_effects="external",
    # Even a dry run registers a candidate account at each Workday employer when
    # create_workday_accounts is on, so the safe mode pins that off too.
    safe_overrides={"dry_run": True, "create_workday_accounts": False}, result_hook=_TRACK_APPLICATIONS, summary_lists=("applied", "manual", "skipped"), desc="Auto-apply on Greenhouse, Ashby, Workable, Recruitee, Teamtailor, SmartRecruiters and Workday boards",
    name="ATS Apply", icon="🧭",
    flow_module="src.jobapply.flows.ats_apply_flow", flow_class="ATSApplyFlow",
    start_log="Discovering jobs via each ATS", temperature=0.2, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Discover", "Discovering jobs via each ATS"), ("Apply", "run complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("applied"), list) and r.get("jobs_found") is not None,
        "no jobs processed",
    ),
    rubric=("Matching jobs were found and an accurate applied[] list reflects real "
            "applications (a submission counts only when the platform showed its "
            "confirmation); jobs skipped as already-applied, 'filtered out', or for an "
            "unanswerable required question, and Workday jobs without a stored account listed under manual[], "
            "are correct behavior, not failures."),
    # Login-free, like Greenhouse: take a live posting id from Lever's public
    # Postings API and check the apply form's name field and Submit button.
    canary=Canary(
        kind="browser",
        seed_url="https://api.lever.co/v0/postings/palantir?mode=json&limit=1", seed_path="0.id",
        url="https://jobs.lever.co/palantir/{seed}/apply",
        expect=("input[name='name']", "#btn-submit"),
        source="src.jobapply.tools.ats_lever",
    ),
    name_template="ATS: {boards} {sources}",
    fields=tuple(
        g
        for f in REGISTRY["greenhouse_apply"].fields
        for g in (
            (Field("boards", "textarea", "Job Boards / Job Links",
                   placeholder="lever:palantir, https://jobs.ashbyhq.com/openai, workable:huggingface",
                   help="One per line or comma-separated. Browsing Indeed yourself? Click through to the "
                        "employer's site and paste that link: a careers page is checked for the one ATS "
                        "job behind it, else listed for manual apply. Indeed links are never opened. "
                        "Takes board or job URLs on Greenhouse, Ashby, Workable, Recruitee, Teamtailor, SmartRecruiters, "
                        "Lever / Personio / BambooHR (listed for manual apply: CAPTCHA-protected forms) or "
                        "Workday, or platform:token (greenhouse:figma). A job URL applies to that one job. "
                        "SmartRecruiters' apply page needs headed Chrome (its bot wall blocks headless). Optional when "
                        "Discovery Sources are set."),
             Field("sources", "text", "Discovery Sources", placeholder="hn, remoteok, jobstreet_sg, seek_au",
                   help="Also find jobs here: hn (this month's HN 'Who is hiring?'), remoteok, "
                        "remotive, weworkremotely, himalayas, jobicy, arbeitnow, workingnomads, seek_au, seek_nz, jobstreet_sg, jobstreet_my, "
                        "jobstreet_ph, jobstreet_id. Links to a supported ATS are applied to (still "
                        "filtered by keywords / location); everything else — careers pages, e-mails, "
                        "board listings — is returned as manual leads."),
             Field("exclude_keywords", "text", "Exclude Titles", placeholder="manager, director, intern",
                   help="Comma-separated; a job whose title contains every word of a phrase (whole "
                        "words) is left out, whatever Role / Title Keywords says. A job link you "
                        "paste is never excluded."),
             Field("employment_types", "text", "Job Types (discovery sources)",
                   placeholder="contract, part_time, freelance",
                   help="Keep only source listings of these types: full_time, part_time, contract, "
                        "freelance, internship, temporary. Read from the board's own label and the "
                        "title ('… (Contract)'). Blank = any. Boards you paste are not filtered."),
             Field("remote_scope", "text", "Remote: Can Hire In (discovery sources)",
                   placeholder="worldwide, asia, taiwan",
                   help="Keep only remote listings that may hire where you are. A listing marked "
                        "worldwide / anywhere, or that doesn't say, always matches; asia also "
                        "matches APAC, europe matches EU / EMEA. Onsite listings are dropped. "
                        "Blank = don't check."),
             Field("include_unknown_type", "checkbox", "Keep listings whose job type is unknown",
                   default=True,
                   help="Some boards (Remote OK, We Work Remotely) don't label the type. Off = "
                        "drop them when Job Types is set."),
             Field("resolve_employers", "checkbox", "Find board leads on the employer's own ATS",
                   default=True,
                   help="Remote boards rarely link the employer's form. When on, a lead is looked "
                        "up on the employer's Greenhouse / Lever / Ashby / Workable / Recruitee / "
                        "Teamtailor board (read-only) and applied to only if that board lists the "
                        "same job title; otherwise it stays a manual lead."),
             Field("expand_career_pages", "checkbox", "Apply across a careers page's whole board",
                   default=False,
                   help="A pasted careers page that lists several jobs (or links the employer's "
                        "whole ATS board) normally stays a manual lead. When on, and Role / Title "
                        "Keywords are set, that one board is searched with your keyword and "
                        "location filters, capped at 3 applications per company unless Max "
                        "Applications Per Company says otherwise. A page naming more than one "
                        "company's board stays manual."))
            if f.name == "boards" else
            (Field("resume_path", "text", "Resume Path (on server)", placeholder="/path/to/resume.pdf",
                   help="Blank = ATS_RESUME_PATH (or GREENHOUSE_RESUME_PATH) from .env. A folder "
                        "(or comma-separated files) of role variants — e.g. swe / ai / infra — "
                        "picks the one matching each job title."),)
            if f.name == "resume_path" else
            (f, Field("tailor_platforms", "text", "Tailor Only On These Platforms",
                      placeholder="ashby, workday",
                      help="With résumé tailoring on: comma-separated platforms to tailor for; the others "
                           "get the original file. Blank = the switches in Admin → Résumé tailoring."))
            if f.name == "tailor_resume" else (f,)
        )
    ),
    help_note=(
        "No login needed — jobs come from each ATS's public API, and every form's "
        "questions are read before a browser opens. Opens a visible Chrome window to fill "
        "forms (captchas reject headless). Jobs with a required question we can't answer "
        "are skipped and listed so you can add them to <b>Extra Answers</b>."
    ),
))

# Seek's GraphQL answers a plain GET without login or Cloudflare; the canary asks
# it about a live job taken from the public search API (both read-only).
_SEEK_CANARY_QUERY = quote(
    '{ jobDetails(id: "SEED") { job { id isLinkOut isExpired products { questionnaire { questions } } } } }',
    safe="").replace("SEED", "{seed}")

register(AutomationSpec(
    resume_tailor="Uploads a tailored PDF at the documents step (Seek keeps it in your saved résumés)",
    job_type="seek_apply", side_effects="external", safe_overrides={"dry_run": True}, result_hook=_TRACK_APPLICATIONS, summary_lists=("applied", "skipped"), desc="Quick Apply to Seek (AU/NZ) and JobStreet (SG/MY/PH/ID) jobs",
    name="Seek Quick Apply", icon="🦘",
    flow_module="src.jobapply.flows.seek_apply_flow", flow_class="SeekApplyFlow",
    start_log="Loading Seek session", temperature=0.2, browser=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Search", "Loading Seek session"), ("Apply", "run complete"), *_QA, _DONE),
    validate=lambda r: (
        isinstance(r.get("applied"), list) and r.get("jobs_found") is not None,
        "no jobs processed",
    ),
    rubric=("Matching Seek / JobStreet jobs were found and an accurate applied[] list reflects real "
            "Quick Apply submissions (a submission counts only when Seek showed its success page; "
            "in a dry run, prepared entries stopped at the review step). Jobs skipped as "
            "already-applied, expired, 'filtered out', for an employer question that couldn't be "
            "answered truthfully, or for an unrecognised wizard page, and link-out jobs listed "
            "under manual[] or routed to ATS Apply, are correct behavior, not failures."),
    canary=Canary(
        kind="http",
        seed_url="https://au.seek.com/api/jobsearch/v5/search?siteKey=AU-Main&keywords=software%20engineer"
                 "&page=1&pageSize=1",
        seed_path="data.0.id",
        url=f"https://au.seek.com/graphql?query={_SEEK_CANARY_QUERY}",
        expect=('"isLinkOut"', '"questionnaire"'),
        source="src.jobapply.tools.seek_answers",
    ),
    name_template="Seek ({site}): {keywords}",
    fields=(
        Field("keywords", "text", "Search Keywords", required=True, placeholder="software engineer, python developer",
              help="Comma-separated; one Seek search per phrase (max 5). A job is kept when its title contains "
                   "every word of a phrase (SWE / BE / SRE … shorthand is expanded)."),
        Field("site", "select", "Market", default="au",
              options=(("au", "Seek Australia"), ("nz", "Seek New Zealand"), ("sg", "JobStreet Singapore"),
                       ("my", "JobStreet Malaysia"), ("ph", "JobStreet Philippines"),
                       ("id", "JobStreet Indonesia"))),
        Field("location", "text", "Where", placeholder="Sydney NSW",
              help="Seek's own location search ('where'). Blank = the whole market."),
        Field("max_applications", "number", "Max Applications (1–200)", default=5, min=1, max=200),
        Field("max_pages", "number", "Search Pages Per Keyword (1–10, 50 jobs each)", default=3, min=1, max=10),
        Field("cover_letter", "textarea", "Cover Letter",
              help="Written into Seek's 'Write a cover letter' box; {company} and {title} are filled in. "
                   "Blank = no cover letter."),
        Field("resume_name", "text", "Résumé To Use", placeholder="resume_backend",
              help="Part of the name of a résumé saved in your Seek profile. Blank = Seek's pre-selected one."),
        Field("years_experience", "number", "Years of Experience", default=3, min=0, max=50),
        Field("salary_expectation", "text", "Expected Annual Salary", placeholder="120000",
              help="Picks the nearest salary band in Seek's salary question (in the job's currency). "
                   "Blank leaves it to Extra Answers / the LLM, or the job is skipped."),
        Field("notice_period", "text", "Notice Period", default="1 month"),
        Field("authorized_countries", "text", "Authorized To Work In", placeholder="Taiwan",
              help="Countries you may work in. Seek's 'right to work in <country>' question is answered "
                   "only with the sponsorship statement when the job's country isn't listed; otherwise "
                   "add your exact status to Extra Answers (e.g. 'right to work: Australian citizen')."),
        Field("work_authorized", "checkbox", "Authorized to work where the job is", default=True),
        Field("needs_sponsorship", "checkbox", "Needs visa sponsorship", default=False),
        Field("languages", "text", "Spoken Languages", default="English, Chinese"),
        Field("programming_languages", "text", "Programming Languages", default="Python, Java, JavaScript"),
        Field("current_location", "text", "Where You Are Based", placeholder="Taipei, Taiwan"),
        Field("extra_answers", "textarea", "Extra Answers",
              placeholder="driver's licence: No\npolice check: Yes",
              help="One 'keyword: answer' per line; matched against employer questions before any other rule."),
        Field("candidate_background", "textarea", "Candidate Background (for LLM answers)",
              help="When set, the LLM answers required employer questions the rules miss from it — and "
                   "abstains (job skipped) when it can't answer truthfully."),
        Field("task_filter", "textarea", "Relevance Filter (LLM)", placeholder="Only backend roles; no management"),
        Field("route_offsite", "checkbox", "Apply to link-out jobs on Greenhouse / Lever / … via ATS Apply",
              default=True,
              help="Jobs whose Apply button leaves Seek. Needs the name / e-mail / résumé below; "
                   "without them they are listed for manual apply."),
        Field("first_name", "text", "First Name (link-out jobs)"),
        Field("last_name", "text", "Last Name (link-out jobs)"),
        Field("email", "text", "Email (link-out jobs)"),
        Field("phone", "text", "Phone (link-out jobs)"),
        Field("resume_path", "text", "Resume Path On Server (link-out jobs, tailoring)",
              placeholder="/path/to/resume.pdf",
              help="Blank = ATS_RESUME_PATH from .env. A folder of role variants picks one per job."),
        _tailor_field("Uploads the tailored PDF instead of using a résumé saved on Seek; Seek keeps the "
                      "upload in your profile. A dry run writes the PDF but doesn't upload it."),
        Field("dry_run", "checkbox", "Dry run — stop at Seek's review step, don't Submit", default=True),
    ),
    help_note=(
        "Needs your own Seek / JobStreet login: run <code>uv run python scripts/seek_login.py --site au</code> "
        "once (or Admin → Sessions). Opens a visible Chrome window (Seek sits behind a Cloudflare check). "
        "Jobs with an employer question we can't answer truthfully are skipped and listed — add the answer "
        "to <b>Extra Answers</b>. Starts as a dry run."
    ),
))

register(AutomationSpec(
    job_type="email_collect", desc='Find businesses & collect their emails', custom_ui=True, name="Email Collector", icon="📧",
    flow_module="src.automation.flows.email_collect_flow", flow_class="EmailCollectFlow",
    start_log="Starting lead-collection funnel...", temperature=0.4, browser=True,
    # Read-only funnel (search → fetch → verify): repeating a unit after a crash
    # sends nothing and changes nothing outside this run, so resuming is safe.
    resumable=True,
    steps=(("Start", "Starting"), ("Validate", "Payload validated"),
           ("Discover", "Discovering businesses"), ("Extract", "Extracting email"),
           ("Collect", "Collected"), ("Enrich", "Enriching"),
           ("Qualify", "Qualifying"), *_QA, _DONE),
    validate=lambda r: (r.get("discovered_count", 0) > 0, "no businesses discovered"),
    rubric="Real businesses were discovered with verified contact emails and useful personalization hooks.",
    # Google Maps is the default discovery source and the only browser-driven one.
    canary=Canary(
        kind="browser",
        url="https://www.google.com/maps/search/coffee%20Taipei?hl=en",
        expect=('a[href*="/maps/place/"]',),
        source="src.automation.tools.maps_search_tool",
    ),
))

# Pipeline is dispatched directly by the executor (no flow class) and defines no
# step graph of its own (the UI renders per-step sub-graphs), so it contributes
# to the allowlist / checks / rubrics but not to _FLOW_MAP or FLOW_STEPS.
register(AutomationSpec(
    job_type="pipeline", desc='Chain automations in sequence', custom_ui=True, name="Pipeline", icon="🔗",
    rubric="Each declared step ran and produced non-empty, on-topic output.",
    # Completed steps are replayed from their checkpoint. The step that was in
    # flight is only re-run if its own job type is resumable — otherwise the run
    # is failed as before (see resume._refusal), so a send/apply step can never
    # be repeated by a resume.
    resumable=True,
    validate=lambda r: (bool(r.get("steps")), "pipeline completed no steps"),
))


# Third-party automations (opt-in via AUTOMATION_PLUGINS_ENABLED=1) are loaded
# lazily by ensure_plugins_loaded() on first table derivation — NOT at import —
# so importing this module stays a pure, side-effect-free data load.
