# CLAUDE.md

## Commands

```bash
uv sync                                              # install deps
uv run playwright install chromium                   # browser jobs: form_fill, shopee, x, tasker, email_collect, seek_apply

uv run uvicorn src.main:app --reload --port 8000     # dev server
kill -9 $(lsof -ti:8000)                             # kill port 8000

uv run pytest tests/unit tests/integration -v        # all tests
uv run pytest tests/unit/test_flow.py::test_name -v  # single test
uv run pytest tests/unit tests/integration -v -m "not e2e"  # skip e2e

cd tests/ui && npm ci && npm test                    # UI unit tests (ui/js/**, Node test runner + jsdom)
cd tests/ui && node --test runs.test.js              # single UI test file

uv run python scripts/smoke_test.py                  # e2e smoke test vs a running server
uv run python scripts/smoke_test.py --no-run         # skip real LLM runs (offline/CI)

uv run python scripts/run_canaries.py                # read-only scraper drift probes (cron/CI; exit 1 on drift)
uv run python scripts/ats_live_smoke.py              # live DRY-RUN of the ATS apply adapters (never submits; exit 1 on drift)

uv run python scripts/shopee_login.py                # persist a Shopee session (once)
uv run python scripts/tasker_login.py                # persist a tasker.com.tw session (once)
uv run python scripts/seek_login.py --site au        # persist a Seek (au/nz) or JobStreet (sg/my/ph/id) session for seek_apply
uv run python scripts/create_api_token.py --user <name> --name <label>  # personal API token (Bearer aas_…), printed once; scopes read,run
uv run python -m src.mcp_server                      # aas-mcp (stdio MCP server) — needs AAS_API_TOKEN; usually spawned by `claude mcp add`
AAS_API_TOKEN=aas_… uv run python scripts/mcp_smoke.py [--no-run]  # live MCP smoke vs a running server (dry runs only)

uv run python scripts/greenhouse_country_boards.py scan            # cache live Greenhouse boards (~25 min, throttled)
uv run python scripts/greenhouse_country_boards.py report spain    # per-country board list for greenhouse_apply
uv run python scripts/greenhouse_retry.py retry uk germany --since 2026-12-04  # free security-code jobs, re-apply in self-stopping batches
uv run python scripts/ats_country_boards.py scan                   # same for Lever / Ashby / Workable / Workday (ats_apply)
uv run python scripts/ats_country_boards.py report taiwan           # per-country `platform:token` board list for ats_apply
uv run python scripts/unanswered_questions.py report                # required questions past apply runs couldn't answer; template / save → data/default_answers.txt
uv run python scripts/ats_region_report.py europe                   # region-wide SWE board report from that cache (europe / asia; --role ai; --create-issue)
uv run python scripts/weekly_board_report.py [--create-issue]       # weekly cron: rescan Greenhouse + Workday, one issue per list with only the roles not in report/weekly_boards/seen.json (doc/weekly-board-report.md)
uv run python scripts/tw104_reconcile.py [--write]                  # read 104 for ledger entries left "pending" (submitted, never confirmed); read-only on 104
uv run python -m src.jobapply.tracker                               # rebuild the applications read model from stored runs + ledger files (idempotent)
```

## Architecture

```
POST /api/jobs           → create Job row (stores payload JSON, optional cron `schedule`)
POST /api/jobs/{id}/run  → launcher.launch_run() → Run (pending), asyncio.create_task → 202
Background task          → executor.execute_run() → Flow → Crew → Tool(s)
GET /api/runs/{id}/stream → SSE, polls DB every 0.5 s until terminal status
Cron scheduler           → ticks every SCHEDULER_INTERVAL s, fires due schedules via launch_run
GET /api/schedules        → scheduled jobs + next_run_at + last-run summary
GET /api/jobs/{id}/overview → Airflow-style grid: recent runs × per-step status
```

| Layer | File(s) | Role |
|---|---|---|
| Launcher | `src/automation/launcher.py` | `launch_run()` — the single create-Run → task → register path shared by the HTTP trigger and the scheduler |
| Concurrency | `src/automation/concurrency.py`, `src/config/concurrency.yaml` | Two gates enforced in `launcher._run_in_background` (`concurrency.gates_for`): first the run's **own per-automation queue** (one semaphore per job type, so a LinkedIn backlog never blocks 104/Greenhouse), then the **global class ceiling** (browser automations — `AutomationSpec.browser` — vs everything else). Limits live **only** in `src/config/concurrency.yaml` (`global`, `per_type_default`, `per_type`; path override `CONCURRENCY_CONFIG`) — no numbers in code; a value missing from the file falls back to 1 with a warning. Env vars beat the file (`MAX_CONCURRENT_BROWSER_RUNS`/`_LLM_RUNS`, `…_PER_TYPE`, `MAX_CONCURRENT_RUNS_<TYPE>`); read at semaphore creation → restart to apply. Effective values + live usage: `GET /api/admin/concurrency` / Admin → Concurrency. A run waiting for a slot has status `queued`; `ACTIVE_STATUSES` = pending/queued/running. The scheduler skips a fire while the job's previous run is still active |
| Scheduler | `src/automation/scheduler.py` | `CronScheduler` (started in `main.lifespan`); `_sync_and_collect()` is the pure, unit-tested due-detection core. `cron_utils.py` wraps croniter (macros, validation, next-fire). Disable with `SCHEDULER_ENABLED=0` |
| Overview | `src/automation/flow_steps.py` | Canonical flow-step definitions + `infer_step_states()`; source of truth for the `/jobs/{id}/overview` grid (mirrors `ui/js/catalog.js` `FLOW_STEPS`) |
| Executor | `src/automation/executor.py` | `_FLOW_MAP` dispatch, retry loop + cross-model fallback, validate → evaluate → Langfuse trace, `_update_run()` |
| Harness | `src/automation/harness/` | `provider.py` (LLM + `fallback_sequence`), `validator.py` (quality gate), `evaluator.py` (independent LLM-as-judge), `costs.py` (pricing), `langfuse_tracer.py` (per-run trace, no-op unless keyed) |
| Flows | `src/automation/flows/*_flow.py`, `src/jobapply/flows/*_flow.py` | `crewai.Flow[StateModel]`; each calls `harness.provider.resolve()` at a job-specific `temperature` |
| Crews | `src/automation/crews/*/crew.py`, `src/jobapply/crews/*/crew.py` | Plain Python classes — **no `@CrewBase`** (see below) |
| Job application | `src/jobapply/{tools,flows,crews}/` | Everything about applying for work: the apply tools and ATS adapters (104, LinkedIn, Greenhouse, `ats_*`, Seek, Tasker, Freelancer), résumé tailoring, their flows and crews. Same registry/executor path as every other automation (`AutomationSpec.flow_module` strings point here) — the package is a boundary, not a second app |
| Pipeline | `src/automation/pipeline.py` | Chains steps; later steps read earlier output via `{{steps.N.result}}` |
| Registry | `src/automation/registry.py`, `src/automation/cancellation.py` | asyncio task dict for run cancellation; `cancel()` also marks the run so its worker thread raises `RunCancelled` (a `BaseException`) at its next `append_log` — unwinding the tool and closing its browser |
| Auth / RBAC | `src/auth.py`, `src/settings_store.py`, `src/api_tokens.py` | login, personal API tokens (`Bearer aas_…`, checked before the session cookie; scopes `read`/`run`, writes limited to `TOKEN_WRITE_ROUTES`; kill switch `API_TOKENS_ENABLED=0`), per-user `allowed_automations`, global `ALL_AUTOMATIONS`/enabled set, Fernet-encrypted API keys, eval-judge choice |
| SSO / OAuth | `src/oauth.py`, `src/routers/oauth.py` | Google/GitHub sign-in (Authlib); env-gated provider registration, find-link-provision. Setup: [doc/sso-setup.md](doc/sso-setup.md) |
| Routers | `src/routers/` | `auth` · `admin` · `jobs` · `runs` (trigger/cancel/SSE/stats/`report.pdf`/`leads.csv`) · `system` · `sessions` · `uploads` · `tokens` (list/revoke, session only) · `applications` (the applications read model; `sync` is admin-only) · `resume_reports` (the Résumés page: `resume_tailor` run results with the diff, and the TXT/PDF made on request) |
| Browser sessions | `src/automation/browser_session.py`, `src/routers/sessions.py` | On-demand headed-browser login refresh for the storage-state automations (tasker/104/Shopee/LinkedIn/Seek/JobStreet), decoupled from runs. `GET /api/sessions` (freshness), `POST /api/sessions/{name}/login` (background headed login; `?switch=true` logs in to a different account in a blank profile and swaps it in only on success, keeping the old one as `*.prev`). **Local server only** — gate with `BROWSER_LOGIN_ENABLED=0` on remote hosts. UI: Admin → Sessions |
| Canaries | `src/automation/canary.py`, `scripts/run_canaries.py` | Read-only scraper drift probes, declared per automation as `AutomationSpec.canary` (or `canary_skip` + reason). Outcomes `ok`/`failed`/`session_expired`/`skipped_no_session`/`error` land in `CanaryResult`; `decide_alert()` pages on the flip to failing → log + `CANARY_ALERT_WEBHOOK`. Nightly via the scheduler only with `CANARY_ENABLED=1` (no effect when `SCHEDULER_ENABLED=0` — cron `scripts/run_canaries.py` instead). Throttle/bot-wall statuses (403/408/425/429/999) are `error`, not drift. `GET /api/admin/canaries`. **Must stay read-only**: no tool/flow imports, non-GET requests aborted, probes see only `ReadOnlyPage` |
| API tokens / MCP | `src/api_tokens.py`, `src/side_effects.py`, `src/run_summary.py`, `src/mcp_server/` | Personal `Bearer aas_…` tokens (scopes `read`/`run`, created by `scripts/create_api_token.py`) and the `aas-mcp` stdio server, a **REST client only** (no app imports — `test_mcp_isolation.py`). Token requests are strictly payload-validated (`automation/payload_validation.py`) and **dry-run only** for `AutomationSpec.side_effects="external"` types (`safe_overrides`). Guide: [doc/mcp-server.md](doc/mcp-server.md) |
| UI | `ui/index.html`, `ui/js/*.js` | Native ES modules, **no build step**; `main.js` is the entry point (see *UI modules* below). `catalog.js` `LLM_MODELS` drives the provider→model dropdown |

## Key Invariants

**No `@CrewBase` decorators.** `@CrewBase`, `@agent`, `@task`, `@crew` use a module-level memoize cache keyed by `id(self)`. CPython reuses addresses after GC → stale LLM instances on subsequent runs. Each crew is a plain class:

```python
class MyCrew:
    def __init__(self, llm=None): self._llm = llm
    def crew(self) -> Crew: ...  # build Agent/Task/Crew fresh each call
```

**LLM injection** — pass via constructor `MyCrew(llm=llm)`, never post-init.

**Flow state** — `llm_provider` and `llm_model` must be declared as Pydantic fields in the state model to survive `kickoff(inputs=...)`.

**DB migrations** — Alembic. `database.init_db()` runs `alembic upgrade head` on every startup (idempotent; configured in code by `src/migrations/__init__.py`, no `alembic.ini`/CWD dependency). To add a column/table/index: change `src/models.py` **and** add a revision under `src/migrations/versions/` (`uv run alembic revision --autogenerate -m "…" --rev-id 000N_slug`). Never edit `src/migrations/baseline.py` (frozen baseline + the last-run legacy `ALTER`s) and never add `ALTER TABLE` to `init_db()`. `test_migrations.py::test_models_match_migration_head` fails if models and revisions disagree. See [doc/dev-notes.md](doc/dev-notes.md#database-migrations-alembic).

**`APP_SECRET`** — read it only through `src/app_secret.py`. With the public dev default, `LocalOnlyGuard` (outermost middleware) answers 503 to every request that isn't from this machine (peer, `Host`, no proxy headers); don't add bypasses, set a secret instead. Tests set their own in `conftest.py`.

**Stats** — `get_stats()` does a single SQL pass; keep it that way.

**UI modules** — the browser UI is plain ES modules under `ui/js/`, loaded by
`<script type="module" src="/ui/js/main.js">`; there is no bundler. Rules that follow from that:

- Module scope is **not global**. To use a name from another module, `export` it there and
  `import` it (relative path, with the `.js` extension). A missing import is a `ReferenceError`
  only when that line runs — `tests/unit/test_ui_modules.py` catches the common cases statically.
- Every module has unit tests in `tests/ui/<module>.test.js` (CI job `ui-test`). They load the
  real `ui/index.html` into jsdom via `tests/ui/harness.js` (fetch mock, `FakeEventSource`), so a
  new module needs a test file and a new element id it binds at import time must exist in
  `index.html`. `tests/ui/coverage.test.js` fails if a module has no test that imports it.
- Imported bindings are **read-only**: a `let` that gets reassigned must live in the module that
  reassigns it (e.g. `CURRENT_USER` in `auth.js`, `cachedRuns` in `runs.js`).
- Inline `on*="fn()"` attributes can only see `window`. Prefer `addEventListener` / `data-*`
  delegation; if you must use one, publish the function in the `Object.assign(window, {…})`
  bridge in `main.js` (the only place that touches `window`).
- Module top-level code may read `const`/`let` only from the cycle-free leaves (`net.js`,
  `dom.js`, `catalog.js`, `helpers.js`); the page modules import each other in cycles, which is
  fine as long as cross-module names are dereferenced inside functions/handlers.

| Module | Area |
|---|---|
| `main.js` | entry: loads every module, `window` bridge, boot (`/api/auth/me`) |
| `net.js` · `dom.js` · `catalog.js` · `helpers.js` · `highlight.js` · `confirm.js` | leaves: raw `fetch`, shared DOM refs, job-type catalog + `LLM_MODELS` + manifest, `escHtml`/`showToast`, code highlighting, confirm dialog |
| `navigation.js` · `auth.js` · `admin.js` | routing + landing, login/SSO/401 handling, Admin page |
| `run-modal.js` · `forms/*.js` · `jobs.js` | New Run modal + job-type cards + generic fields, bespoke per-type forms, submit / schedule / trigger / re-run |
| `runs.js` · `progress.js` · `steps.js` | history table + pagination + filters + delete/abort, progress panel + SSE, step graph |
| `resumes.js` | the Résumés page (`#resumes/<run>/<job>`): evaluation, diff, tailored résumé, JD, versions |
| `overview.js` · `schedules.js` · `applications.js` · `system.js` · `performance.js` | the Overview, Schedules, Applications (`GET /api/applications`), System/Automations and Analytics pages |

**Automation registry (SSOT)** — every job type is declared once as an `AutomationSpec` in `src/automation/spec.py`. The allowlist (`settings_store.ALL_AUTOMATIONS`), dispatch (`executor._FLOW_MAP`), validator (`_CHECKS`), rubrics (`_RUBRICS`), and step graph (`flow_steps.FLOW_STEPS`) are all **derived** from it — do not hand-edit those tables. `test_spec_registry.py` fails loud if a spec is inconsistent or its flow can't import. The allowlist still gates both UI visibility (`enabled_automations`) and server-side running (`assert_can_run` → `is_automation_enabled`).

**Job-application boundary** — a job type about applying for work lives in `src/jobapply/` (`tools/`, `flows/`, `crews/`), everything else stays in `src/automation/`. `src/jobapply` may import the platform only through the modules in `ALLOWED_OUTBOUND`, and the platform may import `src.jobapply` only from `ALLOWED_INBOUND` (`tests/unit/test_jobapply_boundary.py`); widen either list on purpose, in that file. See issue #208.

**Apply sites share one description** — `src/jobapply/core/sites.py` lists every apply site as an `ApplySite` (`run` loop, and for signed-in sites the `logged_out` check plus the `collect` listing and `apply` funnel seams; ledger env var + default path). Code outside a tool (`browser_session` login checks, the applications tracker) asks the registry rather than importing a tool's internals. Each large tool is split by the same parts — `<site>_session` / `_listing` / `_postings` / `_funnel` / `_answers` — while the tool module keeps the run loop and re-exports the rest; **tests patch seams on the tool module**, so code that reads a patched name must stay there. A new apply type adds an `ApplySite`; `tests/unit/test_apply_sites.py` holds each entry to its contract. The signed-in sites keep their own run loop (paging, pacing and submitting are where they differ) but record every posting through one `core/funnel.Tally` — skip / fail / relevance gate / counts / summary wording — so don't re-grow that bookkeeping in a tool (`tests/unit/test_apply_funnel.py`). The per-platform `Adapter` classes behind `ats_apply` remain the finer interface for public boards.

**Applications are a read model** — the `application` table (`src/jobapply/tracker.py`, `GET /api/applications`) is derived from run results (`AutomationSpec.result_hook`, called by the executor after the run is stored) and the ledger files. It must stay derived: an apply tool decides whether to submit from its **ledger file only**, never from this table, and the hook must never raise into a run. A row only moves forward (`applied` is never overwritten); ordinary skips are not stored. A new apply type sets `result_hook=_TRACK_APPLICATIONS` in its spec.

**Eval judge independence** — `evaluator.py` must never score with the same model that produced the output (self-grading inflates scores). Preserve the fallback order: configured/independent judge → a sibling model in the run's provider → the run's own model only as a last resort.

**MCP / API tokens: safety lives in REST.** The MCP server never imports flows, crews, tools, the DB or models. A token request for a `side_effects="external"` type must carry every `safe_overrides` value explicitly (`side_effects.decide`, checked on job create *and* run trigger); a real submit is a UI action, or a token the owner created with the `run:external` scope (`scripts/create_api_token.py --scopes read,run,run:external`; never a default scope, `api_tokens.may_submit`). A new automation with a `dry_run`/`submit_*` switch must be declared `external` — `test_spec_registry.py` fails otherwise.

**Run reflections go to a private repo only.** `src/automation/reflection.py` (called by the executor after a run is stored; off unless `REFLECT_REPO` is set) writes one comment per run to a daily GitHub issue. Keep it program-written (counts, cost, errors, unanswered questions; no LLM prose, no answers or personal data), keep the private-repo and secret checks in `post`, and keep `record_run` from ever raising. See [doc/run-reflections.md](doc/run-reflections.md).

**Tracing/eval never break a run** — `evaluator.evaluate()` and `langfuse_tracer.record_run()` must degrade gracefully (heuristic score / no-op) and never raise into the executor.

## Rules and what enforces them

Mistakes agents have made here more than once. When the operator corrects you, fix the mistake and
add a row; a repeat of a row means its enforcement is too weak, so strengthen that in the same change.
All of these run in `uv run pytest tests/unit`, locally and in CI.

| Rule | Enforced by |
|---|---|
| Answer what a form question asks, never its fine print: rules read `core/asked.asked_text(label)`, saved `keyword: answer` lines are looked up with `saved_answer` / `saved_answers` | `rule_answer` strips the note before any rule runs; `tests/unit/test_asked.py` (notes never change an answer; no private `kw in label` lookup) |
| "No such board" is raised only when the platform said so: `core/board.board_response(resp, name)` → `BoardMissing`. A throttle, 5xx or timeout is raised as itself and never remembered, reported or cached as missing, empty, closed or drift; "refused for now" statuses are `src/http_status.TRANSIENT_STATUSES` | callers catch the `BoardMissing` type; `tests/unit/test_board_answers.py` (every registered adapter × 429/500/503/timeout; no hand-raised "no such …", no message matching, no second status list) |
| Tests never see the developer's `.env` (crewai loads it on import, in a worktree too): a unit run once posted 15 made-up reflections to the real repo | `tests/conftest.py` sets `PYTHON_DOTENV_DISABLED`; `test_reflection.py::test_the_test_suite_never_sees_the_developers_env_file` |
| Session cookies and tokens never reach a run's log, result or trace (a Playwright error carries its request headers; one sent the LinkedIn cookie to Langfuse) | `src/automation/redact.py`, called by `append_log` and by the executor before anything reads the result; `tests/unit/test_redact.py` |

## Adding a New Job Type

Since Phase 1 of the [extensibility RFC](doc/automation-extensibility-design.md), the
per-job-type tables (`_FLOW_MAP`, `ALL_AUTOMATIONS`, `_CHECKS`, `_RUBRICS`, `FLOW_STEPS`)
are **derived from one declaration**. To add a job type:

1. `src/automation/spec.py` — add one `register(AutomationSpec(...))` (name, icon, flow
   module/class, `start_log`, `temperature`, `steps`, `validate`, `rubric`). This single
   entry drives dispatch, the allowlist, the validator, the rubric, and the step graph.
2. `src/automation/flows/<name>_flow.py` (`src/jobapply/flows/` for a job-application type; same for the crew and tools) — `Flow[StateModel]` subclass. For a single-crew
   flow, `execute_crew` is one call to `self._run_crew(Crew, temperature=…, inputs=…,
   working_log=…, done_log=…)` (see `hn_digest_flow.py`).
3. `src/automation/crews/<name>_crew/` — YAML configs + `crew.py`.
4. `src/routers/system.py` — add a row to `_AGENT_DEFS` (structural facts only; role/goal/
   backstory are read from your `agents.yaml` automatically).
5. `ui/js/` (+ `ui/index.html` fields) — add to the UI form: bespoke fields in `forms/<name>.js`,
   payload building in the `runForm` submit handler in `jobs.js`. *(Phase 2 of the RFC will
   derive this from a manifest; until then the form is still hand-written.)*

`_CHECKS`/`_RUBRICS`/`FLOW_STEPS` are no longer edited directly — they come from the spec.
Run `pytest tests/unit/test_spec_registry.py` to confirm the new spec is consistent and its
flow imports.

A new spec also needs eval coverage: golden cases under `evals/<job_type>/` or a justified entry in `evals/skip.yaml` — `tests/unit/test_evalset.py` fails otherwise. See [doc/evals.md](doc/evals.md).

**Manifest-driven UI (Phase 2).** `GET /api/automations/manifest` (`spec.manifest()`) drives
the browser's picker, run form, and step graph. A spec with `custom_ui=False` + declared
`fields` renders its form generically — **no UI edits needed**. Set `custom_ui=True` to keep a
bespoke hand-written `#fields-<type>` form (file upload, pipeline, multi-field flows).

**Custom & plugin automations (Phase 3).** Admins author no-code automations (`custom:<slug>`)
in Admin → Custom; they are DB-backed (`src/custom_automations.py`), run as a single **no-tools**
LLM agent (`DynamicCrew`) through the harness, and appear in the picker via the manifest.
External packages can register specs via entry points — `spec.load_plugins()`, opt-in with
`AUTOMATION_PLUGINS_ENABLED=1`. See [doc/automation-extensibility-design.md](doc/automation-extensibility-design.md).

**Deterministic-funnel flows** (e.g. `email_collect`, `tasker_apply`) — drive the tools directly in the flow (fast/cheap/reliable) and use the crew only for the LLM-judgement step; don't make the agent orchestrate many tool calls. Return partial results + a `warnings` list from scraper tools instead of raising.

**ATS apply adapters share `src/jobapply/core/`** (`asked`, `board`, `matching`, `options`, `geo`, `rules`, `planning`, `profile`, `ledger`, `browser`, `funnel`, `gate`, `sites`; they import each other one way only — keep it acyclic). `tools/ats_common.py` is a facade re-exporting all of it: add new shared code to the right `core` module, and to the facade only if an existing import needs it. Paths below are relative to `src/jobapply/`. The platform-neutral answer rules (`Question` → `answer_question` / `plan_questions`), title matching, the keyed "already applied" ledger and the stealth browser helpers live there. `ats_apply` routes boards by URL (`tools/ats_router.py`) to one `Adapter` per platform (`tools/ats_<platform>.py`: discover → read the form without a browser → plan → fill/submit); `greenhouse_apply` stays its own job type and shares the core. Discovery `sources` (`tools/ats_sources.py`: `hn`, `remoteok`, `remotive`, `weworkremotely`) feed ATS links into the same funnel (still keyword-filtered) and return everything else as `manual[]` leads. LinkedIn's `external[]` rows are resolved by `tools/apply_target.py` (link → employer page → board with the same title and country; verdict `auto` / `needs_account` / `manual`): rules only, one job only, never a LinkedIn request. Keep the "skip the job rather than guess a required answer" policy. The optional LLM answerer (`candidate_background` / `answer_from_resume`) works inside it: every answer must quote evidence found in the candidate's own facts (`_evidence_found`), and be approved by a second reader on a different model (`AnswerCheckCrew`; fails closed), self-identification questions are never put to a model, sensitive ones (`planning.SENSITIVE_RE`: authorization, pay, criminal record, dates, licences, identity) are flagged, and the run reports what it wrote (`llm_answered[]`) and what it couldn't answer (`llm_declined[]`). Don't loosen the evidence check or the second reader, or drop the reporting. See [doc/ats_apply.md](doc/ats_apply.md).

**Résumé tailoring is a switch per apply type.** `AutomationSpec.resume_tailor` (+ `resume_tailor_parts` for `ats_apply` platforms) declares what the site gets; the admin switches (`settings_store.resume_tailor_on`, off by default) are the default and a run's `tailor_resume` wins (`None` = the switch). Flows build a `JobResumes` (`tools/job_resumes.py`) and pass it to the tool, or None. Keep: every failure falls back to the untailored application; LinkedIn / Seek keep uploads, so the file name carries `ref<job id>`, the pickers skip other jobs' files, and a dry run never uploads. A new apply type declares `resume_tailor` and a state with `tailor_resume` / `tailor_job_type` (`tests/unit/test_job_resumes.py`).

**`resume_tailor` reports, it never applies.** Job links or pasted JDs + a résumé path → per job: picked variant, rewrite, fact check, review, diff on the Résumés page. Keep: the LLM only names the JD's line numbers (`slice_posting`), the text is the page's own; the fact check gets every variant in full; `tailor` also refuses JD wording, a role or duties claimed from the JD, and tools moved to other work (`copied_from_jd`, `claimed_from_jd`, `misplaced_tools`); role / contact lines are put back from the template (`exact_headers`); reviewer evidence is looked up in the résumé (`parse_review`); a draft that failed the fact check is shown as "needs review" and has no TXT/PDF download; page fetches go to public addresses only; a non-admin's `resume_path` must be under `RESUME_TAILOR_ROOTS`. See [doc/resume_tailor.md](doc/resume_tailor.md).

**Relevance gates share one failure policy** — `src/jobapply/core/gate.py` `RelevanceGate`: one failed or unreadable verdict keeps the posting (fail-open); from `MAX_FAILURES` (3) in a row it skips postings unjudged until the model answers again, and `report_gate` puts that in the result's `warnings`. With `task_filter` set and no LLM loadable at all, the flow raises `NoJudge` before opening a site, so the run fails instead of applying unfiltered. A new apply flow with a `task_filter` uses it rather than its own `try/except` (`tests/unit/test_relevance_gate.py`).

**LinkedIn requests go through `src/jobapply/tools/linkedin_pacing.py`.** LinkedIn restricted the account on 2026-12-23 for reading too much (~300 listing pages / ~3,800 cards in a day). Every listing page, job page and posting lookup must call `pacing.spend()` (one rolling-24h budget and rate shared by all runs, state in `data/linkedin_pacing.json`); a restriction notice or HTTP 429/999 blocks *all* runs until it ends plus a margin. Let `LinkedInStop` through fail-open `except Exception` handlers. Reduce volume rather than disguise it. Tune with `LINKEDIN_DAILY_BUDGET` / `LINKEDIN_MIN_INTERVAL_SECS` / `LINKEDIN_BLOCK_MARGIN_HOURS`.

**LinkedIn's Easy Apply questions are answered, never filled in.** `tools/linkedin_answers.py` reads the open page's fields, answers them with the shared `core` rules (run inputs + saved answers) and skips the job when a required one has no answer (`unanswered[]`). A language missing from `languages` is answered "no"; sponsorship is judged against the job's country. A page that doesn't change after Next is stuck: one more try, then stop. Both kinds are kept in `data/linkedin_blocked_forms.json`, so the job isn't opened again until its question has an answer. See `tests/e2e/test_linkedin_form_e2e.py`.

**`email_collect` discovery is multi-source.** The `sources` payload field picks any of `maps` (Google Maps), `association` (TW 公會/工會 member directories — `tw_association_tool.py`) and `govbiz` (經濟部 商工登記 open-data API — `moea_gcis_tool.py`). Each source returns the funnel's business shape and is merged/deduped on registrable domain — falling back to the normalized company name (alias/spacing/台-臺 folded) when the source knows no website, as the registry never does — then interleaved so one source can't eat the whole `limit`. A new source is one function returning `{"businesses", "warnings"}` plus a branch in `EmailCollectFlow._run_source`. Registry rows have no website; `maps_search_tool.resolve_websites()` bridges that and **must keep its name-corroboration check** — Maps answers an unlisted company with whatever was nearest, so an unchecked hit files a stranger's email under a real company. See [doc/email_collect/README.md](doc/email_collect/README.md).

**File-upload job types** (e.g. `profit_health_check`) — the UI POSTs files to `POST /api/uploads` (multipart, saved under `uploads/<uuid>/`), then creates the job with a small `{upload_id}` payload; the flow reads the files from disk. Keeps the payload JSON-only and re-runnable. See [doc/profit-health-check-design.md](doc/profit-health-check-design.md).

---

See [doc/dev-notes.md](doc/dev-notes.md) for PostgreSQL deployment, scalability roadmap, and deeper harness internals.
