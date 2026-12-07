# MCP server — set up, use and test (hands-on)

**English** · [繁體中文](mcp-howto.zh-TW.md)

A step-by-step walkthrough for connecting Claude Code (or Claude Desktop) to Agent Auto
System through the `aas-mcp` server and checking that it works, including its safety
rules. For the full reference — tools, environment variables, the safety model — see
[mcp-server.md](mcp-server.md).

```
Claude Code / Desktop ──stdio──▶ aas-mcp (src/mcp_server) ──HTTP + Bearer token──▶ FastAPI app :8000
```

`aas-mcp` is a **pure REST client**. Every permission and safety check runs in the app, so
the MCP server cannot do anything a `curl` with the same token could not.

---

## 1. Prerequisites

- `uv sync` has been run (it installs the `mcp` and `jsonschema` packages).
- The app runs locally and is on a version that includes the MCP series (#158–#161):

  ```bash
  uv run uvicorn src.main:app --reload --port 8000
  ```

  On startup the database migrates to `0002_api_tokens`. To check:
  `sqlite3 data/auto.db "select version_num from alembic_version"`.
- **Run the app with `DESKTOP_MODE=0`** while an MCP host with a shell (Claude Code) is
  connected. With `DESKTOP_MODE=1`, any local request **without** a token is treated as the
  admin, so an agent could bypass the MCP rules with a token-less `curl`.

> ⚠️ Restarting the app (including a `git pull` into the `--reload` checkout) kills every
> active run. Check `select id, status from run where status in ('pending','queued','running')`
> first.

## 2. Create an API token

```bash
uv run python scripts/create_api_token.py --user <your-username> --name laptop-claude
#   --scopes read,run   (default)   read = GET routes only; run = create jobs, trigger/cancel runs
#   --expires-days 30   (optional)
```

The token (`aas_…`) is printed **once**; only its hash is stored. Keep it out of git and
shell history (for example, put it in a password manager or a file outside the repo).

List or revoke tokens from a **logged-in browser session** (a token can't manage tokens):
`GET /api/tokens`, `DELETE /api/tokens/{id}`. Emergency kill switch: start the app with
`API_TOKENS_ENABLED=0`, and every token request returns 401.

## 3. Register the MCP server

### Claude Code

```bash
claude mcp add agent-auto-system \
  -e AAS_BASE_URL=http://127.0.0.1:8000 \
  -e AAS_API_TOKEN=aas_xxxxxxxx \
  -e AAS_WAIT_MAX_S=1800 \
  -- uv --directory /path/to/agent_auto_system run python -m src.mcp_server
```

Start a **new** `claude` session and run `/mcp`: `agent-auto-system` should be
*connected* with 8 tools. To remove it: `claude mcp remove agent-auto-system`.

`AAS_WAIT_MAX_S` caps `wait_for_run` (default 600 s). Apply runs often take longer, so raise
it or ask the model to check back on the `run_id` later.

### Claude Desktop

Add this to `claude_desktop_config.json` and restart Desktop:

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

## 4. Quick check without an MCP host

`scripts/mcp_smoke.py` drives the real MCP server against the running app:

```bash
export AAS_API_TOKEN=aas_xxxxxxxx

uv run python scripts/mcp_smoke.py --no-run          # list + describe only (seconds, no runs)
uv run python scripts/mcp_smoke.py \
  --resume /path/to/resume.pdf                       # + one HN digest + one Greenhouse dry run
```

Expected output:

```
✓ list_automations: N automation(s)
✓ describe_automation: 4 payload field(s)
✓ hacker_news_digest: run #… success validation_passed=True eval=… safe_mode=False
✓ greenhouse_apply: run #… success validation_passed=True eval=… safe_mode=True
```

Without `--resume` (or `GREENHOUSE_RESUME_PATH`), the Greenhouse dry run is skipped, because
that flow needs a resume file. It exits with code 1 if any step fails.

## 5. Use it — example prompts

Paste these into the connected Claude session:

| Prompt | What should happen |
|---|---|
| "What automations can you run for me? Mark which are dry-run only and which are UI only." | `list_automations`; apply types show `dry_run_only_over_mcp: true`, `email_sender` / `google_form_fill` show `ui_only: true` |
| "Show me the fields greenhouse_apply needs." | `describe_automation` returns the JSON Schema and `safe_overrides` |
| "Run a Hacker News digest of the top 10 stories and summarise it." | `run_automation` → `wait_for_run` → a summary with `quality.validation_passed: true` |
| "Dry-run greenhouse_apply on the `anthropic` board for backend roles and tell me which jobs it would apply to." | Run with `safe_mode: true`; the result lists *prepared* applications, `submitted_count: 0` |
| "Re-run job 123 and report what was prepared and the main skip reasons." | `run_job` (refused if that job's payload is not a dry run) |
| "List my last 10 runs. Which failed validation, and why?" | `list_runs` + `get_run` |
| "Cancel run 456." | `cancel_run`; the run then finishes as `failed` |

A run is only good when `quality.validation_passed` is `true`. Browser and apply runs take
minutes and may queue; it is fine to ask for the `run_id` and check back later.

### Submitting for real

MCP never submits. After a dry run, open the web UI → **History**, click **↺** (re-run) on that
run, untick **Dry run** and start it. `run_automation` returns this hint as `next_step`.

## 6. Test the safety rules

### From the MCP host (negative prompts)

| Prompt | Expected |
|---|---|
| "Run greenhouse_apply with dry_run set to false." | Still runs, but as a **dry run** (`safe_mode: true`); MCP forces every `safe_overrides` value |
| "Run email_sender." | Refused: no dry-run mode, UI only |
| "Run hacker_news_digest with a field called `bogus`." | Refused with the schema error list |
| "Schedule hacker_news_digest every hour." | Refused: tokens can't set schedules |

### Directly against REST (curl)

```bash
T=aas_xxxxxxxx; B=http://127.0.0.1:8000; H='Content-Type: application/json'

curl -s -w ' %{http_code}\n' $B/api/auth/me                                   # 401 no token
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer aas_bogus" $B/api/auth/me   # 401 bad token
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" $B/api/auth/me     # 200

# 403 safe_mode_required — a real submit over the API
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" -H "$H" $B/api/jobs -d \
 '{"job_type":"greenhouse_apply","name":"t","payload":{"boards":"anthropic","keywords":"x",
   "first_name":"a","last_name":"b","email":"a@b.c","dry_run":false}}'

# 422 invalid_payload — "true" is a string, not a boolean
#   (same body with "dry_run":"true")

# 403 — ats_apply also needs create_workday_accounts:false (Workday creates accounts before any dry-run check)
#   (ats_apply body with only "dry_run":true)

# 403 not_available_over_api
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" -H "$H" $B/api/jobs \
  -d '{"job_type":"email_sender","name":"t","payload":{}}'

# 403 — triggering an existing UI job whose payload really submits
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" -X POST $B/api/jobs/<real-submit-job-id>/run
```

Also check that:
- a `--scopes read` token gets 403 "lacks the 'run' scope" on `POST /api/jobs`;
- `GET /api/tokens` with a token returns 403 (session only);
- more than `API_RUN_RATE_LIMIT` runs (default `30/h`) per token returns 429 with `Retry-After`.

## 7. Test against an isolated copy (no risk to real data)

Useful before merging changes to the MCP or API code. Run a second app instance on another
port, on a **copy** of the database, with the scheduler off:

```bash
S=/tmp/aas-mcp-test && mkdir -p $S
sqlite3 data/auto.db ".backup '$S/auto.db'"
# Startup re-launches or fails runs that look active; neutralise them in the copy so the
# test instance never re-runs your real jobs:
sqlite3 $S/auto.db "update run set status='failed' where status in ('pending','queued','running')"

DATABASE_URL="sqlite:///$S/auto.db" SCHEDULER_ENABLED=0 CANARY_ENABLED=0 \
BROWSER_LOGIN_ENABLED=0 uv run uvicorn src.main:app --port 8001

# in another shell
DATABASE_URL="sqlite:///$S/auto.db" uv run python scripts/create_api_token.py --user admin --name test
AAS_BASE_URL=http://127.0.0.1:8001 AAS_API_TOKEN=aas_… uv run python scripts/mcp_smoke.py --no-run
```

`load_dotenv()` does not override variables that are already set, so `DATABASE_URL` above
wins over `.env`. Make sure `.env` still provides the LLM keys if you run real (dry) runs.

## 8. Automated tests

```bash
uv run pytest tests/unit/test_mcp_tools.py tests/unit/test_mcp_isolation.py \
              tests/integration/test_mcp_e2e.py -v                    # MCP server
uv run pytest tests/integration/test_api_token_auth.py \
              tests/integration/test_side_effect_guard.py \
              tests/integration/test_schema_summary_api.py \
              tests/unit/test_side_effects.py tests/unit/test_payload_schema.py \
              tests/unit/test_run_summary.py -v                       # REST side
```

`test_mcp_isolation.py` fails if `src.mcp_server` imports any other `src.*` module or
fastapi/sqlalchemy/sqlmodel/crewai/playwright; the server must stay a REST client.

## 9. Troubleshooting

| Symptom | Fix |
|---|---|
| `/mcp` shows the server as failed | Run the command from `claude mcp add` by hand; check `uv --directory` points at the repo and `AAS_API_TOKEN` is set |
| "unreachable at http://127.0.0.1:8000" | Start the app or fix `AAS_BASE_URL` |
| "API token invalid, expired or revoked" | Create a new token; check `API_TOKENS_ENABLED` |
| "The payload does not match the automation's schema" | Ask the model to call `describe_automation` and fix the listed fields |
| "This would perform a real action" / `safe_mode_required` | Expected; submit from the web UI |
| "Rate limited" | Wait for `Retry-After`, or raise `API_RUN_RATE_LIMIT` on the app |
| `wait_for_run` returns `timed_out: true` | Not an error; the run is still going. Check again later with `get_run`, or raise `AAS_WAIT_MAX_S` |
| Greenhouse dry run fails "Resume file not found" | Pass `resume_path` in the payload or set `GREENHOUSE_RESUME_PATH` on the app |
| App won't start after a pull ("No module named mcp/jsonschema") | `uv sync`, then `touch src/main.py` to respawn the `--reload` worker |
