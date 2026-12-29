# MCP Server — Implementation Plan (Option A, reduced MVP)

> **Status:** Plan for review · **Date:** 2026-11-28 · **Revised:** 2026-12-04
> **Revision 2026-12-04:** scope cut to a **read + safe-mode-only MVP** (4 PRs, ~5–6 days,
> previously 5 PRs / ~10–12.5 days). Real submits over the API, the confirmation flow, the
> token UI and the `custom_ui` schemas move to [Phase 2](#phase-2-backlog). DB changes now go
> through Alembic.
> **中文版:** [mcp-server-implementation.zh-TW.md](mcp-server-implementation.zh-TW.md)
> **Design:** [mcp-server-design.md](mcp-server-design.md) · **Why:** [feasibility study](mcp-server-feasibility.md)

This plan turns the [system design](mcp-server-design.md) into **4 reviewable PRs**. Each PR
is independently mergeable, keeps the UI working, and ships with tests. Section numbers
like "§4.4" refer to the design doc.

---

## 0. Overview

**MVP promise:** from Claude Code / Claude Desktop you can list and describe automations,
start any run that has no outward side effect, start **dry runs** of the apply / bid types,
wait for and read validated results, list and cancel runs. **A real submit stays a UI
action** (one click on the dry-run job).

| PR | Title | Depends on | Est. (days) | User-visible result |
|---|---|---|---|---|
| 1 | API tokens (CLI) + audit fields + `Job.source` | — | 1.5 | `create_api_token.py` prints a token; REST works with `Authorization: Bearer` |
| 2 | Payload schema, validation, run summary | — | 1.5–2 | `/api/automations/{type}/schema`, `/api/runs/{id}/summary`; bad payloads → 422 |
| 3 | Side-effect declaration + safe-mode guard + rate limit | 1 | 0.5–1 | Token requests for apply / bid types are dry-run only; `email_sender` / `google_form_fill` refused |
| 4 | `aas-mcp` server package (8 tools) | 1, 2, 3 | 1.5 | `claude mcp add …` works end-to-end |
| | **MVP total** | | **~5–6** | |

PRs 1 and 2 can be built in parallel. Work goes in a sibling git worktree per PR
(`../agent_auto_system-mcp-<pr>`).

What was cut from the original plan, and why, is in [Phase 2 backlog](#phase-2-backlog).

---

## PR 1 — API tokens, audit fields, `Job.source`

### Files

| File | Change |
|---|---|
| `src/models.py` | `ApiToken` table (§5); `Run.trigger: str = "manual"`, `Run.api_token_id: int \| None`; `Job.source: str = "ui"` |
| `src/migrations/versions/0002_api_tokens.py` *(new)* | `uv run alembic revision --autogenerate -m "api tokens" --rev-id 0002_api_tokens`, then review: create `apitoken`, add the three columns (batch mode for SQLite). **No** change to `init_db()` or `baseline.py` |
| `src/api_tokens.py` *(new)* | `generate() -> (plain, hash, prefix)`, `hash_token()`, `lookup(session, plain) -> ApiToken \| None`, `has_scope(token, scope)`, `SCOPES = ("read", "run")` (`run:external` is reserved for Phase 2 and rejected) |
| `scripts/create_api_token.py` *(new)* | `--user`, `--name`, `--scopes read,run`, `--expires-days`; writes the hashed row, prints the plain token **once** |
| `src/auth.py` | `current_user`: Bearer first (invalid ⇒ 401, no cookie or `DESKTOP_MODE` fallback); set `request.state.api_token`; new `require_scope(scope)` dependency + `token_scopes(request)` helper (session ⇒ all scopes) |
| `src/routers/tokens.py` *(new)* | `GET /api/tokens`, `DELETE /api/tokens/{id}`; admin may list/revoke anyone's; **requires a session** (reject when `request.state.api_token` is set) |
| `src/main.py` | `include_router(tokens.router, prefix="/api", dependencies=_gated)` |
| `src/automation/launcher.py` | `launch_run(..., trigger, api_token_id=None)` now **writes** both onto the `Run` row (today `trigger` is only logged) |
| `src/routers/runs.py` | `trigger_run`: `trigger="api" if token else "manual"`, pass `api_token_id`; `cancel_run`/`delete` need scope `run` for token requests |
| `src/routers/jobs.py` | `create_job`/`update_job`/`delete_job` need scope `run` for token requests; token-created jobs get `source="api"`, and a token `POST /jobs` whose `(user, job_type, canonical payload hash)` matches an existing API job returns that job (200) instead of a duplicate (§4.7); `GET /jobs` and the overview endpoints hide `source="api"` unless `include_api=1` |
| `src/logging_setup.py` | Filter that masks `Authorization` / `aas_…` in any log record; bind `token_prefix` in log context |
| `ui/js/runs.js` (+ `jobs.js` / `overview.js` where they list jobs) | "API" badge on runs with `trigger="api"`; "Show API jobs" toggle (passes `include_api=1`) |

### Key code

```python
# src/api_tokens.py
PREFIX = "aas_"
SCOPES = ("read", "run")          # "run:external" is Phase 2

def generate() -> tuple[str, str, str]:
    plain = PREFIX + secrets.token_urlsafe(32)
    return plain, hash_token(plain), plain[:8]

def hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode()).hexdigest()

def lookup(session: Session, plain: str) -> ApiToken | None:
    if not plain.startswith(PREFIX):
        return None
    tok = session.exec(select(ApiToken).where(ApiToken.token_hash == hash_token(plain))).first()
    now = datetime.now(UTC)
    if tok is None or tok.revoked_at or (tok.expires_at and tok.expires_at < now):
        return None
    return tok
```

```python
# src/auth.py — current_user (sketch); the Bearer branch runs before the cookie and
# DESKTOP_MODE branches, so a bad token is never "rescued" by desktop auto-admin.
auth = request.headers.get("authorization", "")
if auth.lower().startswith("bearer "):
    if os.getenv("API_TOKENS_ENABLED", "1") != "1":
        raise HTTPException(401, "API tokens are disabled")
    tok = api_tokens.lookup(session, auth[7:].strip())
    user = session.get(User, tok.user_id) if tok else None
    if not user or not user.is_active:
        raise HTTPException(401, "Invalid or revoked API token")
    request.state.api_token = tok
    api_tokens.touch(session, tok)          # last_used_at, at most once a minute
    return user
# … existing session-cookie / DESKTOP_MODE path unchanged
```

`require_user`/`require_admin` keep working unchanged, since they build on `current_user`.

### Tests

- `tests/unit/test_api_tokens.py`: generate/hash/prefix; lookup rejects revoked, expired,
  wrong prefix; `has_scope`; `run:external` rejected by the script.
- `tests/unit/test_migrations.py` (existing): `test_models_match_migration_head` stays green
  with `0002_api_tokens`; upgrade from a `0001` DB keeps existing rows (`trigger="manual"`,
  `source="ui"`).
- `tests/integration/test_api_token_auth.py`: Bearer on `GET /api/runs` ✓; invalid Bearer
  ⇒ 401 even with a valid cookie **and** with `DESKTOP_MODE=1`; inactive user ⇒ 401;
  `read`-only token ⇒ 403 on `POST /api/jobs`; token cannot call `/api/tokens`; triggered run
  has `trigger="api"` + `api_token_id`; token-created job has `source="api"` and is hidden from
  `GET /api/jobs` unless `include_api=1`.
- `tests/integration/test_authz_consistency.py`: extend so every gated route is also checked
  with a token (same allow/deny as the session).
- `tests/ui/runs.test.js` (and the job-list module's test): API badge; toggle adds
  `include_api=1`.
- Logging test: a request with `Authorization: Bearer aas_x…` never appears unmasked.

---

## PR 2 — Payload schema, validation, run summary

### Files

| File | Change |
|---|---|
| `src/automation/spec.py` | `payload_schema(job_type) -> dict \| None` (Field → JSON Schema table, §4.2) that always adds the reserved keys (`payload_validation.RESERVED_PAYLOAD_KEYS`: `llm_provider`, `llm_model`, `max_retries`) as optional; `AutomationSpec.payload_model: type[BaseModel] \| None = None` (hook for Phase 2); `AutomationSpec.summarize: Callable \| None = None` |
| `src/automation/payload_validation.py` *(new)* | `validate_payload(job_type, payload, *, strict) -> list[{path, message}]` using `jsonschema` (Draft 2020-12); strict ⇒ `additionalProperties: false`; schema `None` ⇒ no validation (as today) |
| `src/custom_automations.py` | `payload_schema_for(slug)` from the declared inputs |
| `src/routers/jobs.py` | `create_job` / `update_job`: validate; `strict = request.state.api_token is not None`; errors ⇒ `422 {"detail": {"code": "invalid_payload", "errors": [...]}}`; lenient unknown keys ⇒ `logger.warning` |
| `src/routers/system.py` | `GET /api/automations/{job_type}/schema` (404 when unknown / disabled / not allowed) |
| `src/run_summary.py` *(new)* | `summarize(run, job, *, log_tail, items) -> dict` with the generic trimming rules (§4.6), byte budget `SUMMARY_MAX_BYTES = 8000`; uses `spec.summarize` when set |
| `src/automation/tools/ats_common.py` (or a new `apply_summary.py`) | `summarize_apply(result)`: counts per outcome; `items` ordered `applied`/`would_apply` → `failed` → `skipped` (title + reason). Set as `summarize=` on the six apply specs; a small one for `freelancer_bids` |
| `src/routers/runs.py` | `GET /api/runs/{run_id}/summary` |
| `pyproject.toml` | pin `jsonschema>=4` (4.26 is already installed transitively) |

### Trimming rules (`run_summary.summarize`, generic path)

1. `result = _parse_result(run.result)`; if it has `error`, keep it verbatim (cut to 1000 chars).
2. `counts` = `{key: len(v)}` for every top-level list + every top-level int.
3. `items` = first `items` elements of the **largest** top-level list; each string value
   cut to 300 chars; nested lists replaced by their length.
4. `log_tail` = last `log_tail` entries of `run.log`.
5. If the JSON is still over budget, halve `items`, then drop `log_tail`, until it fits;
   set `truncated: true`.

### Tests

- `tests/unit/test_payload_schema.py`: each `Field.type`; required/default/min/max/enum;
  every registered non-`custom_ui` spec yields a valid Draft 2020-12 schema
  (`jsonschema.Draft202012Validator.check_schema`); each spec's **default** values pass
  its own schema; `llm_provider`/`llm_model` pass strict validation for every spec.
- `tests/unit/test_payload_validation.py`: strict rejects unknown keys; lenient accepts
  them; error paths are readable; schema `None` ⇒ no errors.
- `tests/integration/test_jobs_api.py`: token + bad payload ⇒ 422 with errors; session +
  extra key ⇒ 201 (lenient); the existing UI payload fixtures still pass.
- `tests/unit/test_run_summary.py`: large result (5 000 leads) stays < 8 KB; counts are
  correct; error runs keep `error`; failed validation surfaces `validation_reason`; an apply
  result with 200 skipped + 3 applied shows the 3 applied first.
- `tests/ui/*`: no change expected. Run the full UI suite to confirm.

---

## PR 3 — Side-effect declaration, safe-mode guard, rate limit

### Files

| File | Change |
|---|---|
| `src/automation/spec.py` | `side_effects: Literal["none","external"] = "none"`, `safe_overrides: dict \| None = None`; set per the §4.3 table (**incl. `seek_apply`**); include both in `manifest()` and the schema endpoint; `effective_side_effects(job_type, payload)` resolves `pipeline` from its steps |
| `src/side_effects.py` *(new)* | `is_safe(spec, payload)` (explicit values only), `decide(request, job_type, payload) -> Decision(allowed, code, reason)` (the §4.4.1 table, recursing into `pipeline` steps) |
| `src/routers/jobs.py`, `src/routers/runs.py` | `create_job` / `update_job` / `trigger_run`: when the request carries a token, call `side_effects.decide`; on deny ⇒ `403 {"code": "safe_mode_required" \| "not_available_over_api"}` |
| `src/automation/pipeline.py` | `repeat_safe()` also requires `side_effects == "none"` (§4.3) |
| `src/rate_limit.py` *(new)* | In-memory sliding window per `api_token_id` for `POST /jobs/{id}/run` (`API_RUN_RATE_LIMIT`, default `30/h`) ⇒ 429 + `Retry-After`. Single-process is fine for now; note the Postgres/multi-worker caveat |
| `tests/unit/test_spec_registry.py` | `external ⇒ not resumable`; `safe_overrides` keys ⊆ flow state fields or spec `fields`; heuristic: a state/fields with `dry_run`/`submit_*` ⇒ spec is `external` |

No confirmation table, no `/confirm` endpoint, no `run:external`: those are Phase 2.

### Guard decision table (parametrized test)

| auth | side_effects | payload | ⇒ |
|---|---|---|---|
| session (incl. `DESKTOP_MODE`) | any | any | allow (unchanged UI) |
| token | none | any | allow (scope `run`) |
| token | external | safe values explicit | allow (scope `run`) |
| token | external | safe key missing | 403 `safe_mode_required` |
| token | external | `dry_run: false` / `submit_bids: true` | 403 `safe_mode_required` |
| token | external, no safe mode (`email_sender`, `google_form_fill`) | any | 403 `not_available_over_api` |
| token | `pipeline` with one unsafe external step | — | 403 `safe_mode_required` |

### Tests

- `tests/unit/test_side_effects.py`: the table above, plus `pipeline` resolution and
  `repeat_safe` for each external type.
- `tests/integration/test_side_effect_guard.py`: the guard on create, update **and**
  trigger (a session-created real job triggered with a token ⇒ 403); session requests
  unaffected.
- Rate limit: the 31st trigger in an hour ⇒ 429.

---

## PR 4 — The `aas-mcp` server

### Layout

```
src/mcp_server/
  __init__.py
  __main__.py     # `python -m src.mcp_server` → server.main()
  server.py       # FastMCP("agent-auto-system"), registers tools, stdio transport
  client.py       # AasClient: httpx.AsyncClient(base_url, Bearer, timeouts); typed methods per endpoint
  tools.py        # the 8 tools (design §6); pure logic over AasClient — easy to unit-test
  errors.py       # HTTP status / body → MCP tool error text (design §6.1)
```

The package **must not import** `src.automation.flows`, `crews`, `tools`, `database` or
`models`. It may import pure helpers (nothing today). A unit test enforces this by importing
`src.mcp_server` in a fresh interpreter and checking `sys.modules`.

### Key code

```python
# src/mcp_server/server.py
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

mcp = FastMCP("agent-auto-system")
client = AasClient.from_env()          # AAS_BASE_URL, AAS_API_TOKEN (required), AAS_TIMEOUT_S

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def list_automations() -> list[dict]:
    """Automations you may run. side_effects='external' ones always run as dry runs over
    MCP; a real submit is done by the user in the web UI."""
    return await tools.list_automations(client)

@mcp.tool()
async def run_automation(job_type: str, payload: dict, name: str | None = None) -> dict:
    """Start a run. Always SAFE: for external automations the safe values (e.g. dry_run=true)
    are forced. Returns run_id. A run only counts as good when quality.validation_passed is
    true. For browser/apply automations do not loop on wait_for_run: report the run_id and
    check back with get_run later."""
    return await tools.run_automation(client, job_type, payload, name)

# … describe_automation, run_job, get_run, wait_for_run, cancel_run, list_runs

def main() -> None:
    mcp.run()          # stdio
```

```python
# src/mcp_server/tools.py — safe-mode merge on the client side (convenience;
# the REST guard is the real control)
async def run_automation(c, job_type, payload, name):
    meta = await c.schema(job_type)                       # 404 ⇒ "unknown or not permitted"
    if meta["side_effects"] == "external":
        if meta["safe_overrides"] is None:
            raise ToolError(f"{job_type} has no dry-run mode; run it from the web UI.")
        payload = {**payload, **meta["safe_overrides"]}
    job = await c.create_job(name or f"mcp: {job_type}", job_type, payload)   # server reuses
    run = await c.trigger(job["id"])                                            # a matching API job
    out = {"run_id": run["run_id"], "job_id": job["id"], "status": run["status"],
           "safe_mode": meta["side_effects"] == "external"}
    if out["safe_mode"]:
        out["next_step"] = (f"Dry run only. To submit for real, open job #{job['id']} "
                            "in the web UI, untick Dry run and run it.")
    return out

async def wait_for_run(c, run_id, timeout_s=120):
    deadline = time.monotonic() + min(timeout_s, WAIT_MAX_S)
    started, delay = time.monotonic(), 2.0
    while True:
        s = await c.summary(run_id)
        if s["status"] not in ACTIVE or time.monotonic() >= deadline:
            return {**s, "timed_out": s["status"] in ACTIVE}
        await asyncio.sleep(delay)
        delay = 15.0 if time.monotonic() - started > 120 else min(delay * 1.5, 5.0)
```

Notes:

- **stdout belongs to the MCP protocol.** Configure `logging` to stderr before anything
  prints, and never use `print()` in the package.
- Tool names, descriptions and the JSON returned are the "prompt" the LLM sees. Keep them
  short and precise, and cover them with snapshot tests so edits are deliberate.
- `ACTIVE = {"pending", "queued", "running"}` is duplicated from `concurrency.ACTIVE_STATUSES`
  as a literal to avoid importing the app. A test asserts the two are equal.

### Dependencies and entry point

```toml
# pyproject.toml
dependencies = [ …, "mcp>=1.26,<2" ]        # currently only transitive via crewai

[project.scripts]
aas-mcp = "src.mcp_server.__main__:main"
```

`uv run` from the repo syncs the full project environment (crewai, playwright, …) even
though the MCP process never imports it. That is acceptable for v1 (same machine, env already
present). If a lighter install is wanted later, split `src/mcp_server` into a uv workspace
member that depends only on `mcp` + `httpx`.

### Client configuration

Claude Code:

```bash
claude mcp add agent-auto-system \
  -e AAS_BASE_URL=http://127.0.0.1:8000 \
  -e AAS_API_TOKEN=aas_xxxxxxxx \
  -- uv --directory /path/to/agent_auto_system run python -m src.mcp_server
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "agent-auto-system": {
      "command": "uv",
      "args": ["--directory", "/path/to/agent_auto_system", "run", "python", "-m", "src.mcp_server"],
      "env": { "AAS_BASE_URL": "http://127.0.0.1:8000", "AAS_API_TOKEN": "aas_xxxxxxxx" }
    }
  }
}
```

### Tests

- `tests/unit/test_mcp_tools.py`: `tools.*` against a fake `AasClient` (safe overrides merged;
  no-safe-mode type refused; `next_step` present for dry runs; `wait_for_run` timeout returns
  `timed_out: true`; every §6.1 error mapping).
- `tests/unit/test_mcp_isolation.py`: importing `src.mcp_server` pulls in no
  `src.automation.*` / `src.database` / `crewai`.
- `tests/integration/test_mcp_e2e.py`: in-memory MCP client session ↔ the server, with
  `AasClient` using `httpx.ASGITransport(app=src.main.app)` and `launch_run` patched to a
  fake flow that writes a canned result. Covers list → describe → run (safe) → wait →
  get_run, plus 401/403/422 paths.
- `scripts/mcp_smoke.py`: live smoke against a running server (one `hacker_news_digest`,
  one `greenhouse_apply` dry run). Has a `--no-run` flag like `smoke_test.py`.
- Snapshot of the `tools/list` response (names, descriptions, input schemas).

### Docs

- `doc/mcp-server.md` (user guide): create a token with `scripts/create_api_token.py`,
  `claude mcp add`, example prompts, the safety model in 5 lines, and the §8.1 caveat:
  *run the app with `DESKTOP_MODE=0` when the MCP host has shell access.*
- `CLAUDE.md`: add an `MCP` row to the layer table, the commands
  (`uv run python -m src.mcp_server`, `scripts/create_api_token.py`, `scripts/mcp_smoke.py`),
  and an invariant: *"MCP server is a REST client only — safety and permissions live in the
  REST server; token requests for `external` types are dry-run only."*
- `README.md`: one-line pointer.

---

## Rollout

1. Merge PR 1–3 with `API_TOKENS_ENABLED=1`. Nothing changes for UI users. Watch logs for
   lenient-mode "unknown payload key" warnings.
2. Merge PR 4. Create a `read,run` token for yourself, connect Claude Code, run
   `scripts/mcp_smoke.py`.
3. Use it for 2–4 weeks. Review `trigger="api"` runs in History and Analytics, and note how
   often a dry run is followed by a real submit in the UI. That number decides whether the
   Phase 2 confirmation flow is worth building.

**Kill switch:** `API_TOKENS_ENABLED=0` disables every token request (401), which makes the MCP
server inert, without a deploy. Revoking a single token takes effect on the next request.

## Acceptance checklist (MVP = PR 1–4)

- [ ] From Claude Code: "list my automations" → only enabled ∩ allowed types.
- [ ] "Dry-run Greenhouse apply for …" → run created with `dry_run: true`, `trigger="api"`,
      visible in the UI history with an API badge; the job is hidden from the Jobs list until
      "Show API jobs" is on; the result tells the user how to submit from the UI.
- [ ] Running the same request twice reuses the same API job.
- [ ] `wait_for_run` returns quality fields; result summary < 8 KB for a 1 000-lead run; an
      apply summary lists applied / would-apply items before skipped ones.
- [ ] A raw `curl` with the token and `dry_run:false` ⇒ 403 `safe_mode_required` (on create
      and on trigger); the same for `seek_apply`.
- [ ] `email_sender` via token ⇒ 403 `not_available_over_api`.
- [ ] A payload with `llm_provider` / `llm_model` passes strict validation.
- [ ] Disabled automation / not-allowed user ⇒ "unknown or not permitted".
- [ ] `API_TOKENS_ENABLED=0` ⇒ every MCP tool reports the auth error.
- [ ] `alembic upgrade head` on a copy of the live DB succeeds; `test_migrations.py` green.
- [ ] `uv run pytest tests/unit tests/integration -v` and `cd tests/ui && npm test` green.

---

## Phase 2 backlog

Not scheduled. Each item is picked up only if v1 use shows the need.

| Item | Est. (days) | Notes |
|---|---|---|
| Confirmed real submits: `run:external`, `ConfirmationToken` table + revision, `POST /api/runs/{id}/confirm`, `confirm_and_submit` tool | 2–3 | **Plus** target binding in each apply flow (`only_targets`, design §4.4.2), so the real run only touches what the dry run showed |
| Strict schemas for the 9 `custom_ui` types (`payload_model`, `XInput` base model per flow), incl. template-aware `pipeline` validation | 3–5 | Then flip session requests to strict |
| Token UI panel + `POST /api/tokens` | 0.5–1 | |
| `DESKTOP_SECRET` hardening for `DESKTOP_MODE` (design §8.1) | 0.5 | |
| MCP progress notifications from the run log; MCP resources | 1–2 | |
| Option B: remote MCP (Streamable HTTP + OAuth) | 3–4 | Only for hosted multi-user use |
