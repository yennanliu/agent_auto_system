# MCP Server — System Design (Option A: thin server over the REST API)

> **Status:** Approved direction, design for review · **Date:** 2026-11-28 · **Revised:** 2026-12-04
> **Revision 2026-12-04:** v1 scope reduced to **read + safe mode only**. Real (non-dry-run)
> submits over the API move to Phase 2 (§4.4.2, §12). Also: Alembic migrations (§4.5, §5),
> `seek_apply` added to the side-effect table (§4.3), `llm_*` keys allowed by strict
> validation (§4.2), `DESKTOP_MODE` caveat (§8.1), `Job.source` (§4.7), per-spec summaries for
> apply types (§4.6), long-run guidance for `wait_for_run` (§6).
> **Revision 2026-12-07 (post-review):** `ats_apply` safe mode also pins
> `create_workday_accounts: false` (§4.3); `max_retries` is a reserved key (§4.2).
> Hands-on guide: [mcp-howto.md](mcp-howto.md).
> **中文版:** [mcp-server-design.zh-TW.md](mcp-server-design.zh-TW.md)
> **Related:** [feasibility study](mcp-server-feasibility.md) ·
> [implementation plan](mcp-server-implementation.md)

---

## 1. Context

The [feasibility study](mcp-server-feasibility.md) chose **Option A**: a separate MCP server
process that talks to the existing FastAPI app over HTTP with a personal API token. It does
**not** import flows, crews, tools, or the database.

This document covers the components, contracts, data model, security model and failure
behaviour. The [implementation plan](mcp-server-implementation.md) breaks it into PRs.

## 2. Goals and Non-Goals

**Goals**

| # | Goal |
|---|---|
| G1 | An MCP host (Claude Code, Claude Desktop, …) can discover, describe, run, watch, cancel and inspect automations. |
| G2 | Every MCP-triggered run uses the **same execution path** as a UI click: `launch_run` → concurrency gates → executor → validator → evaluator. |
| G3 | The same permissions apply: per-user allowlist, globally disabled automations, run/job ownership. |
| G4 | **v1: outward side effects (apply / send / submit) cannot happen over the API at all.** Token requests for those types are forced into safe mode (dry run) by the REST server; a real submit stays a UI action. Phase 2 may add a confirmed path (§4.4.2). |
| G5 | Results the LLM reads always carry the quality signals (`validation_passed`, `eval_score`, …) and stay small enough for a context window. |
| G6 | Adding an automation needs **no MCP code change**: tools are generic over `job_type` and read the catalog at call time. |

**Non-goals (v1):** **real (non-dry-run) submits over the API** (Phase 2), remote multi-user
MCP hosting (Option B), cron schedule editing, admin settings, uploads
(`profit_health_check`), browser-session login, custom automation authoring, streaming
progress notifications, a token-management UI (v1 uses a CLI script, §4.1), strict schemas
for the `custom_ui` types (Phase 2).

## 3. Architecture

### 3.1 Component view

```
┌──────────────────────────┐
│ MCP host                 │  Claude Code / Claude Desktop / any MCP client
│ (LLM + user approval UI) │
└────────────┬─────────────┘
             │ MCP over stdio (JSON-RPC)
┌────────────▼─────────────────────────────────────────────┐
│ aas-mcp  (new process: `python -m src.mcp_server`)       │
│  ├─ server.py   FastMCP app, tool registration           │
│  ├─ tools.py    8 tools; argument checks; dry-run default│
│  ├─ client.py   httpx.AsyncClient (Bearer, timeouts)     │
│  └─ format.py   error → tool-error mapping, text render  │
│  stateless · no DB · no flow/crew imports                │
└────────────┬─────────────────────────────────────────────┘
             │ HTTPS/HTTP + `Authorization: Bearer aas_…`
┌────────────▼─────────────────────────────────────────────┐
│ FastAPI app (existing, extended)                         │
│  auth.current_user  ← NEW: Bearer token path + scopes    │
│  /api/jobs, /api/jobs/{id}/run  ← NEW: payload validation│
│                                  + side-effect guard     │
│  /api/automations/{type}/schema ← NEW                    │
│  /api/runs/{id}/summary         ← NEW (trimmed view)     │
│  /api/tokens                    ← NEW (list/revoke)       │
│  (/api/runs/{id}/confirm        ← Phase 2 only)          │
│            │                                             │
│            ▼                                             │
│  launcher.launch_run(trigger="api") → concurrency → executor
│            → Flow → Crew → Tools → validator → evaluator │
└──────────────────────────────────────────────────────────┘
```

**Rule:** every safety and permission decision lives in the **REST server**. The MCP server
only adds conveniences (safe defaults, waiting, formatting). A raw `curl` with the same
token gets exactly the same protections. This holds for **token** requests; see §8.1 for
what it does not cover (`DESKTOP_MODE`, agents with a shell).

### 3.2 Deployment

| Setup | MCP server runs on | `AAS_BASE_URL` | Notes |
|---|---|---|---|
| Local dev (primary) | developer laptop, spawned by the host over stdio | `http://127.0.0.1:8000` | Same machine as the browser-session automations |
| Laptop → hosted app | developer laptop | `https://<host>` | Token over TLS only; browser automations still need sessions on the host |

There is nothing to deploy server-side for the MCP process itself. The FastAPI changes ship
with the normal app.

## 4. REST API Changes

### 4.1 Personal API tokens

- Format: `aas_` + 32 bytes URL-safe random (≈43 chars). Shown **once** at creation.
- Stored as `sha256(token)`; plain text is never persisted or logged. (High-entropy random
  tokens don't need bcrypt; sha256 allows an indexed O(1) lookup.)
- `auth.current_user` order: **Bearer header first**, then session cookie, then desktop mode.
  A Bearer header that is present but invalid → **401**. It must not fall back to the cookie.
- On success: `request.state.api_token = <ApiToken>`; `last_used_at` is updated (throttled to
  once per minute).
- Owner must be active; the token gets the owner's role and allowlist. **A token never has
  more rights than its user.**

**Scopes** narrow a token below its user:

| Scope | Allows |
|---|---|
| `read` | All `GET` endpoints the user can already see |
| `run` | Create jobs, trigger runs and cancel runs, **only in safe mode** for `side_effects="external"` types |
| `run:external` | **Reserved for Phase 2** (§4.4.2). Not issued in v1; `create_api_token.py` refuses it. |

Session (cookie) requests keep their current behaviour: they implicitly hold every scope and
skip the side-effect guard. The UI is unchanged.

**v1 token creation is a CLI**, not a UI panel: `uv run python scripts/create_api_token.py
--user <username> --name laptop-claude --scopes read,run [--expires-days 90]` prints the plain
token once. It runs on the server host with direct DB access, so it needs no extra auth.
REST: `GET /api/tokens` (own tokens: prefix, name, scopes, last used) and
`DELETE /api/tokens/{id}` (revoke); admins can list and revoke anyone's. Both require a
**session** (a token cannot list or revoke tokens). A `POST /api/tokens` endpoint and an
"API tokens" UI panel are Phase 2.

### 4.2 Payload validation and schema endpoint

`spec.payload_schema(job_type) -> dict | None` builds JSON Schema (draft 2020-12):

| `Field.type` | JSON Schema |
|---|---|
| `text`, `textarea` | `string` |
| `url` | `string`, `format: uri` |
| `number` | `number` (+ `minimum`/`maximum` from `min`/`max`) |
| `checkbox` | `boolean` |
| `select` | `string` + `enum` of option values |

`required` comes from `Field.required`, defaults from `Field.default`, and descriptions from
`label` + `help`. For `custom_ui` specs, the schema comes from an opt-in
`AutomationSpec.payload_model` (a Pydantic model, usually a subset of the flow's state
model). Until a spec declares one, the schema is `null` and the payload is accepted as
before. Custom automations (`custom:<slug>`) build a schema from their declared inputs.

`POST /api/jobs` and `PATCH /api/jobs/{id}` validate the payload against the schema:

- **Token requests: strict.** Type, required, range and enum errors **and unknown keys** →
  `422` with a list of `{path, message}` the LLM can act on.
- **Reserved keys are always allowed.** The UI and the executor carry the model choice
  inside the payload (`ui/js/jobs.js` sets `payload.llm_provider` / `payload.llm_model`;
  `executor.py` pops them), and the executor reads `max_retries` from it. `payload_schema()`
  therefore adds `llm_provider`, `llm_model` (`string`) and `max_retries` (`integer ≥ 0`), all
  optional, to **every** schema, so strict mode doesn't reject them. The list lives in one
  constant, `payload_validation.RESERVED_PAYLOAD_KEYS`.
- **Pipeline templates.** A `pipeline` step value may be a `{{steps.N.result…}}` template that
  is only resolved at run time. Step payloads are validated with templated string values
  exempt from type checks (Phase 2, together with the `pipeline` schema).
- **Session requests: lenient (warn only).** Every schema error, unknown keys included, is
  only logged as a warning, so the hand-written UI forms keep working unchanged. Sessions
  switch to rejecting errors once the logs show the forms are clean. *(As implemented in
  #159; this draft first had type/range errors rejected for sessions too.)*

`GET /api/automations/{job_type}/schema` → `{job_type, name, desc, side_effects,
safe_overrides, schema, rubric, steps, browser}`. Returns `404` when the type is unknown,
disabled, or not in the caller's allowlist. Hiding it this way avoids revealing which types
exist.

### 4.3 Side-effect declaration (spec SSOT)

New `AutomationSpec` fields:

```python
side_effects: Literal["none", "external"] = "none"
# Payload values that make an "external" run harmless (a dry run). None = no safe mode.
safe_overrides: dict | None = None
```

| job_type | side_effects | safe_overrides |
|---|---|---|
| `linkedin_apply`, `tw104_apply`, `tasker_apply`, `greenhouse_apply`, `seek_apply` | external | `{"dry_run": true}` |
| `ats_apply` | external | `{"dry_run": true, "create_workday_accounts": false}` — the Workday adapter creates a candidate account at each employer *before* any dry-run check |
| `freelancer_bids` | external | `{"submit_bids": false}` |
| `email_sender`, `google_form_fill` | external | `None` (no safe mode, so not runnable over the API in v1) |
| `pipeline` | *derived per call*: external if any step is | the steps' overrides combined |
| all others, `custom:*` | none | — |

`email_collect` stays `none`. Its SMTP `RCPT TO` probe (`smtp_check`) opens a connection to
the domain's mail server but never sends a message, and it is read-only towards the
business. It is worth knowing that the probe is visible to the receiving server; set
`smtp_check=false` if that matters.

`test_spec_registry.py` gains these assertions: `external` ⇒ `resumable=False`;
`safe_overrides` keys exist in the flow's state model (or in the spec's `fields` for
non-`custom_ui` types such as `ats_apply` / `seek_apply`); every spec whose state or fields
contain `dry_run` or `submit_*` is declared `external`. The last one is a grep-level safety
net (it would have caught the missing `seek_apply`).

**One concept, not two.** `pipeline.repeat_safe(step_type)` currently derives "may this step
run again after a restart" from `resumable`. With `side_effects` in place it becomes
`step_type != "pipeline" and spec.side_effects == "none" and spec.is_resumable(step_type)`,
so the side-effect knowledge lives only on the spec.

### 4.4 Side-effect guard

#### 4.4.1 v1: safe mode only

The guard runs in `trigger_run` (`POST /api/jobs/{id}/run`) **and** in `create_job` /
`update_job` (so an unsafe job is never stored from a token request) **only for
token-authenticated requests**:

```
spec.side_effects == "none"                 → needs scope `run`  → launch
payload ⊇ safe_overrides  (safe mode)       → needs scope `run`  → launch
safe_overrides is None (no safe mode)       → 403 {code:"not_available_over_api"}
otherwise (real side effect)                → 403 {code:"safe_mode_required"}
```

"Payload ⊇ safe_overrides" means **explicitly present** with the safe value. The guard does
not rely on a flow default, because defaults can change. For `pipeline`, the check runs on
every step (§4.3).

In v1 there is **no way to make a real submit with a token**. To submit for real, the user
opens the dry-run job in the UI, unticks "Dry run", and runs it there; the UI session path is
unchanged. This keeps the token blast radius to "it can run dry runs and read results".

#### 4.4.2 Phase 2 (deferred): confirmed real runs

Only if real submits from an MCP host turn out to be needed. Sketch, for the record:

- Scope `run:external` (admin-granted) plus a single-use **confirmation token** from
  `POST /api/runs/{run_id}/confirm`, issued only for a successful, `validation_passed`,
  safe-mode run by the same user.
- **Bind the real run to the dry run's targets, not only to its payload.** A payload hash
  alone is not enough: the real run re-runs discovery, and boards change, so the jobs it
  applies to may not be the ones the user reviewed. The confirmed real payload therefore
  carries the dry run's chosen targets (e.g. `only_targets: [job URLs/ids from the dry-run
  result]`), each apply flow honours that list and skips anything else, and the hash covers
  it. This needs a small change in each apply flow and is the main Phase 2 cost.
- Short window: confirm within 2 h of the dry run, use the token within 15 min, single use.
- The human gate is the MCP host's approval prompt on a `destructiveHint=true`
  `confirm_and_submit` tool; a stronger `MCP_CONFIRM_MODE=ui` (approve in the web UI) is an
  option.

### 4.5 Run audit fields

Two new `Run` columns, added by an **Alembic revision** (`src/migrations/versions/0002_api_tokens.py`,
generated with `uv run alembic revision --autogenerate -m "api tokens" --rev-id 0002_api_tokens`).
Per the repo rules, nothing is added to `init_db()` and `baseline.py` is not touched;
`test_models_match_migration_head` checks that the models and the revision agree.

| Column | Values |
|---|---|
| `trigger` | `manual` · `schedule` · `resume` · `api` |
| `api_token_id` | FK to `ApiToken` or `NULL` |

`launch_run` already takes `trigger` but only logs it; it now also writes it to the row.
`trigger_run` passes `trigger="api"` when `request.state.api_token` is set. The UI history
can show an "API" badge, and Analytics can split cost by trigger. `get_stats()` stays a
single SQL pass. No change is needed for this unless a per-trigger breakdown is added later.

### 4.6 Run summary endpoint

`GET /api/runs/{run_id}/summary?log_tail=20&items=10` returns a **bounded** view
(target < 8 KB):

```json
{
  "run_id": 812, "job_id": 301, "job_type": "greenhouse_apply", "status": "success",
  "trigger": "api", "started_at": "…", "finished_at": "…", "duration_secs": 412.3,
  "quality": {"validation_passed": true, "validation_reason": null,
              "eval_score": 82, "eval_confidence": 0.8},
  "model": {"requested": "…", "served": "…", "fallback_used": false},
  "cost": {"usd": 0.04, "tokens_in": 12034, "tokens_out": 2210},
  "log_tail": [{"ts": "…", "msg": "…"}],
  "result": {"counts": {"applied": 0, "would_apply": 7, "skipped": 3},
             "items": [/* first N of the main list, long strings cut to 300 chars */],
             "truncated": true, "error": null},
  "safe_mode": true,
  "links": {"full": "/api/runs/812", "csv": "/api/runs/812/leads.csv"}
}
```

The default trimming is generic: count every list in the result; keep the first `items` of
the largest one; cut strings; drop keys over a size budget. It lives server-side so it is
unit-testable and shared.

**Apply types get a per-spec `summarize(result) -> dict` in v1**, not later. In an apply
result the largest list is usually `skipped`, so "first N of the largest list" would show the
LLM ten skipped jobs and none of the ones that matter. The apply summariser reports counts per
outcome and fills `items` in priority order: `applied` / `would_apply` → `failed` →
`skipped` (title + reason only). One shared helper covers the six apply types, because their
results share the `ats_common` shape; `freelancer_bids` gets its own small one.

### 4.7 API-created jobs

Every `run_automation` call creates a `Job`. Left alone, an LLM fills the Jobs list and the
Overview with one-off `mcp: …` rows. So:

- New column `Job.source`: `ui` (default) · `api`, set to `api` for token requests. Same
  Alembic revision as §4.5.
- `run_automation` **reuses** an existing API job when the caller owns one with the same
  `job_type` and the same canonical payload hash, instead of creating a duplicate.
- The Jobs list and Overview hide `source="api"` jobs by default behind a "Show API jobs"
  toggle; their runs still appear in History (with the "API" badge) and Analytics.

## 5. Data Model

```
ApiToken                                   Job (+ source str default "ui")
─────────────────────────                  Run (+ trigger str default "manual",
id            int PK                            + api_token_id int | None)
user_id       int FK user.id  (index)
name          str                          ConfirmationToken — Phase 2 only (§4.4.2)
token_hash    str UNIQUE (index)
prefix        str  ("aas_AbC1")
scopes        str  JSON list
created_at    datetime
last_used_at  datetime | None
expires_at    datetime | None
revoked_at    datetime | None
```

All v1 schema changes (the `ApiToken` table, `Job.source`, `Run.trigger`,
`Run.api_token_id`) ship in **one Alembic revision**, `0002_api_tokens`. `init_db()` applies
it via `alembic upgrade head` as usual. Works on SQLite and PostgreSQL (SQLite column adds go
through Alembic batch mode).

## 6. MCP Tool Contract

All tools return **structured content** (JSON) plus a short text rendering. Each REST call
uses the user's token, so the REST server enforces every permission. **v1 has 8 tools**;
`confirm_and_submit` is Phase 2.

| Tool | Input | Output | Annotations |
|---|---|---|---|
| `list_automations` | — | `[{job_type, name, desc, side_effects, dry_run_only_over_mcp, ui_only, browser, has_schema}]`, filtered to enabled ∩ allowed | readOnly |
| `describe_automation` | `job_type` | the `/schema` response | readOnly |
| `run_automation` | `job_type`, `payload`, `name?` | `{run_id, job_id, status, safe_mode}` | — (safe mode only) |
| `run_job` | `job_id` | same | — (safe mode only) |
| `get_run` | `run_id`, `log_tail?=20`, `items?=10` | `/summary` response | readOnly |
| `wait_for_run` | `run_id`, `timeout_s?=120` (max 600) | `/summary` + `timed_out: bool` | readOnly |
| `cancel_run` | `run_id` | `{run_id, status}` | destructive (local only) |
| `list_runs` | `job_type?`, `status?`, `limit?=10` (max 50) | `[{run_id, job_type, status, started_at, validation_passed, eval_score}]` | readOnly |
| *`confirm_and_submit`* | *`dry_run_run_id`* | *Phase 2 (§4.4.2)* | *destructive, openWorld* |

Behaviour notes:

- **No tool performs a real side effect in v1.** For an `external` type, `run_automation` /
  `run_job` **merge `safe_overrides` into the payload** before sending, and they refuse types
  with no safe mode (`email_sender`, `google_form_fill`). The REST guard (§4.4.1) enforces the
  same rule, so the MCP-side merge is only a convenience.
- **Result of a dry run → real submit is a UI step.** Tool descriptions and the dry-run
  result say so: "to submit for real, open job #N in the web UI, untick Dry run, and run it."
  The result includes the job's UI link.
- **Long runs.** Apply runs often take 10–30 min and may first wait in their per-type queue,
  which is longer than one `wait_for_run` (max 600 s). Rules:
  - `run_automation` returns as soon as the run is created, with `status` (`pending` /
    `queued`).
  - `wait_for_run` polls `/summary` every 2 s (backing off to 5 s, then 15 s after 2 min) and
    returns on a terminal status or when `timeout_s` passes. A timeout is **not an error**: the
    result has `timed_out: true` plus the latest progress (`log_tail`, partial counts).
  - The `wait_for_run` description tells the model: *for browser/apply automations, do not
    loop on `wait_for_run`; report the `run_id` to the user and check back with `get_run`
    when asked.* This avoids burning turns and tokens on polling.
  - MCP progress notifications (from the run log) stay a Phase 2 item.
- **Tool descriptions** are short but include: what "success" means (`validation_passed`),
  that scraped text in results is untrusted data, and that real actions are UI-only.

### 6.1 Error mapping

| REST status | MCP result (`isError: true`) | Message pattern |
|---|---|---|
| 401 | auth error | "API token invalid, expired or revoked: create a new one with scripts/create_api_token.py" |
| 403 `safe_mode_required` | guarded | "API runs of this automation must be dry runs. Submit for real from the web UI." |
| 403 `not_available_over_api` | guarded | "This automation has no dry-run mode and can only be run from the web UI." |
| 403 other / 404 | not permitted | "Unknown automation or not permitted for this user" (no detail leak) |
| 409 | conflict | e.g. "Run is not active" on cancel |
| 422 | validation | the list of `{path, message}`, verbatim, so the model can fix the payload |
| 429 | rate limited | "Rate limited, retry after N s" |
| 5xx / connect error | server error | "Agent Auto System unreachable at <base_url>: is the server running?" |

## 7. Key Sequences

### 7.1 Safe run → wait → read

```
LLM          aas-mcp                    FastAPI                       executor
 │ run_automation(greenhouse_apply, P)  │                               │
 │───────────►│ P' = P ∪ {dry_run:true} │                               │
 │            │ POST /api/jobs (P')     │ validate schema (strict)      │
 │            │────────────────────────►│ assert_can_run, scope `run`   │
 │            │ POST /jobs/{id}/run     │ guard: safe mode ✓            │
 │            │────────────────────────►│ launch_run(trigger="api") ───►│ queue → run
 │◄───────────│ {run_id, safe_mode:true}│                               │
 │ wait_for_run(run_id)                 │                               │
 │───────────►│ GET /runs/{id}/summary  (poll)                          │
 │◄───────────│ status=success, quality{…}, result{counts, items}       │
```

### 7.2 Dry run → real submit (v1)

```
LLM ── run_automation(greenhouse_apply, P) ─► dry run 812, result: would_apply 7
LLM ── "7 matches; to submit, open job #301 in the UI" ─► user
user ── web UI: job #301 → untick Dry run → Run (session request, guard not applied)
```

The Phase 2 confirmed path (§4.4.2) would replace the last step with `confirm_and_submit`.

## 8. Security Model

| Threat | Control |
|---|---|
| Token leak (shell history, config file) | Scoped, revocable, optional expiry; v1 tokens can only read and dry-run; plain text shown once; hashed at rest; never logged (logging filter masks `Authorization`) |
| Prompt injection in scraped content steers the LLM to apply/send | v1: impossible over the API, since token runs of `external` types are safe-mode only and types without a safe mode are refused (§4.4.1). See §8.1 for the limits of this. |
| LLM loops and floods runs | Per-token rate limit on `POST /jobs/*/run` (default 30/h, `API_RUN_RATE_LIMIT`), plus the existing per-type queues and the global ceiling; schema `max` caps the `limit` fields |
| Privilege escalation via token | Token ⊆ user: same `assert_can_run`/visibility checks; tokens cannot list/revoke tokens; inactive user ⇒ all their tokens fail |
| CSRF on the new endpoints | Bearer auth is not sent automatically by browsers; token management needs a session plus the existing same-site cookie |
| Enumerating automations | 404 for unknown, disabled and not-allowed types alike |

### 8.1 What the REST guard does not cover

The guard protects **token** requests. Two setups have a weaker boundary, and the docs must
say so plainly:

1. **`DESKTOP_MODE=1`.** `auth.current_user` serves *any* request without a session cookie as
   the seeded admin (`auth.py`, `_desktop_admin`). A token-less `curl
   http://127.0.0.1:8000/api/jobs/{id}/run` from any local process is therefore a full admin
   session request: no scopes, no guard. The MCP server itself always sends its token, but an
   agent with a shell (Claude Code's Bash tool), steered by injected content, could bypass the
   MCP tools entirely.
2. **Any agent with a shell on the server host** can also run `uv run python …` against the
   flows or the DB directly. No REST rule can stop that; the boundary there is the host's own
   permission prompts.

v1 mitigations:

- `doc/mcp-server.md` recommends running the app with `DESKTOP_MODE=0` (normal login) when an
  MCP host with shell access is connected, and treats the REST guard as protection for
  **shell-less hosts** (Claude Desktop) and leaked tokens, not as a sandbox for a local agent.
- **Optional hardening (Phase 2):** in `DESKTOP_MODE`, auto-admin only for requests carrying a
  per-launch secret that the Electron shell injects as a cookie
  (`DESKTOP_SECRET`, generated at startup). A plain `curl` then gets 401.

## 9. Reliability and Operations

- **MCP server is stateless.** A host restart loses nothing; runs live in the app. If the
  MCP process dies mid-`wait_for_run`, the run continues and `get_run` picks it up later.
- **App restart** kills active runs, the same as today (`resume.py` relaunches only
  `resumable` types). The MCP tools report what `/summary` says.
- **Timeouts:** httpx connect 5 s, read 30 s per call; `wait_for_run` ≤ 600 s overall.
- **Config (MCP process env):** `AAS_BASE_URL` (default `http://127.0.0.1:8000`),
  `AAS_API_TOKEN` (required), `AAS_TIMEOUT_S`, `AAS_WAIT_MAX_S`.
- **Config (app env):** `API_TOKENS_ENABLED` (default `1`), `API_RUN_RATE_LIMIT`.
  (`CONFIRMATION_TTL_S` arrives with Phase 2.)
- **Observability:** runs carry `trigger="api"` and `api_token_id` and are visible in
  History, Overview, Analytics and Langfuse. Each app log line for a token request has
  `token_prefix` in its context. The MCP server logs to **stderr** only, because stdout is the
  MCP channel.

## 10. Testing Strategy

| Layer | Tests |
|---|---|
| Unit | token hashing/lookup/scopes; `payload_schema` per `Field` type; strict vs lenient validation; guard decision table (§4.4.1) as a parametrized test; reserved `llm_*` keys accepted in strict mode; payload hash canonicalisation (job reuse); summary trimming budget + apply summariser ordering; spec registry side-effect invariants; `repeat_safe` derived from `side_effects` |
| Integration (FastAPI TestClient) | Bearer 401/403 paths; token ⊆ user; token + `dry_run:false` ⇒ 403 `safe_mode_required` on both create and trigger; `email_sender` via token ⇒ 403 `not_available_over_api`; `Run.trigger`/`api_token_id`/`Job.source` recorded; API job reuse; rate limit; Alembic head matches models |
| MCP end-to-end (in-process) | the SDK's in-memory client session ↔ `aas-mcp` with an `httpx.ASGITransport` pointed at the FastAPI app, `launch_run` patched to a fake flow; covers list → describe → run (safe) → wait → get_run, plus every error mapping |
| Manual smoke | `scripts/mcp_smoke.py` against a running server: one `hacker_news_digest` run and one `greenhouse_apply` dry run |

## 11. Alternatives Considered

- **Option B (MCP mounted in FastAPI):** deferred. The §6 tool contract and §4 REST changes
  carry over unchanged if remote hosting is needed later.
- **Guard in the MCP server only:** rejected. Any token holder could bypass it with `curl`.
- **Flow defaults as the safe mode (`dry_run` defaults to `True`):** rejected. The guard
  requires the safe value to be explicit, so a change to a default can't silently make
  API runs real.
- **Exposing scheduling over MCP:** rejected for v1. A wrong schedule repeats a side effect.
- **Confirmed real submits in v1 (the original plan):** deferred to Phase 2. A real submit is
  one click in the UI today; the confirmation flow was the largest and riskiest part of the
  plan, and a payload-bound token alone would not guarantee that the real run applies to the
  jobs the user reviewed (§4.4.2).

## 12. Phase 2 Backlog

Picked up only when v1 use shows a need:

| Item | Why it was deferred |
|---|---|
| Confirmed real submits (`run:external`, `/runs/{id}/confirm`, `confirm_and_submit`, target-bound real runs) | Needs a change in every apply flow (§4.4.2); the UI already covers the need |
| Strict schemas for the 9 `custom_ui` types (`payload_model`), incl. `pipeline` template-aware validation | 3–5 days; until then those types accept payloads as before |
| Token UI panel + `POST /api/tokens` | The CLI script is enough for one user |
| `DESKTOP_SECRET` hardening (§8.1) | Docs + `DESKTOP_MODE=0` cover v1 |
| MCP progress notifications, resources | Polling + "check back later" guidance covers v1 |
| Option B (remote MCP over Streamable HTTP + OAuth) | Local stdio only for now |
