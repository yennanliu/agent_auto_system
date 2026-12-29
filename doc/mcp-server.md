# MCP Server (`aas-mcp`) — User Guide

Use Agent Auto System's automations from an MCP host such as Claude Code or Claude
Desktop: list and describe automations, start runs, wait for and read validated
results, list and cancel runs. Every run goes through the app's own flows, quality
gate and evaluator.

Design: [mcp-server-design.md](mcp-server-design.md) · Plan:
[mcp-server-implementation.md](mcp-server-implementation.md) · Step-by-step setup and testing:
[mcp-howto.md](mcp-howto.md) ([繁體中文](mcp-howto.zh-TW.md))

## Safety model

- `aas-mcp` is a separate process and a **REST client only**. Every permission and
  safety rule is enforced by the FastAPI app, so a raw `curl` with the same token gets
  the same treatment.
- A token never has more rights than its user. Scopes narrow it further:
  - `read` covers GET routes;
  - `run` covers creating jobs and triggering and cancelling runs.
  - `run:external` (needs `run`) lets the token submit for real. It is never a
    default: the owner grants it on purpose, per token —
    `scripts/create_api_token.py --user … --name … --scopes read,run,run:external`.
- **Without `run:external`, nothing outward-facing happens over the API.** Apply and
  bid automations (`*_apply`, `freelancer_bids`) run as **dry runs** only, and
  `email_sender` / `google_form_fill` cannot be run at all. With it, the REST API
  accepts those requests as the web UI does (`aas-mcp`'s own `run_automation` tool
  still asks for dry runs).
- Without that scope, to submit for real the user opens the web UI → **History**,
  clicks **↺** on the dry run, unticks **Dry run** and starts it.
- Tokens cannot set cron schedules. Each token may start at most 30 runs per hour
  (`API_RUN_RATE_LIMIT`).
- Kill switch: `API_TOKENS_ENABLED=0` on the app makes every token request 401.

> **`DESKTOP_MODE` caveat.** With `DESKTOP_MODE=1`, the app treats any local request
> *without* a token as the admin. The REST guard only protects token requests, so an
> agent with a shell (Claude Code's Bash tool) could bypass the MCP tools with a
> token-less `curl`. Run the app with `DESKTOP_MODE=0` (normal login) when an MCP host
> with shell access is connected. The guard is meant to protect shell-less hosts
> (Claude Desktop) and leaked tokens. It is not a sandbox for a local agent.

## Setup

1. Start the app (`uv run uvicorn src.main:app --port 8000`).
2. Create a token. It is printed once; only its hash is stored:

   ```bash
   uv run python scripts/create_api_token.py --user <your-username> --name laptop-claude
   ```

   You can list and revoke tokens from a logged-in browser session: `GET /api/tokens`,
   `DELETE /api/tokens/{id}`.
3. Register the server.

   **Claude Code:**

   ```bash
   claude mcp add agent-auto-system \
     -e AAS_BASE_URL=http://127.0.0.1:8000 \
     -e AAS_API_TOKEN=aas_xxxxxxxx \
     -- uv --directory /path/to/agent_auto_system run python -m src.mcp_server
   ```

   **Claude Desktop** (`claude_desktop_config.json`):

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

   `uv run aas-mcp` (the `[project.scripts]` entry) works too.
4. Check it against the running app: `AAS_API_TOKEN=aas_… uv run python scripts/mcp_smoke.py`
   (add `--no-run` to skip the two runs).

Environment of the MCP process:

| Variable | Default | Meaning |
|---|---|---|
| `AAS_API_TOKEN` | (required) | the token from step 2 |
| `AAS_BASE_URL` | `http://127.0.0.1:8000` | where the app runs |
| `AAS_TIMEOUT_S` | `30` | per-request read timeout |
| `AAS_WAIT_MAX_S` | `600` | cap for `wait_for_run` |

## Tools

| Tool | What it does |
|---|---|
| `list_automations` | Automations you may run, with `side_effects`, `dry_run_only_over_mcp` and `ui_only` |
| `describe_automation` | Payload JSON Schema, rubric, steps, `safe_overrides` |
| `run_automation` | Create (or reuse) a job and start a run. Apply types are forced to dry runs |
| `run_job` | Start a new run of an existing job |
| `get_run` | Bounded summary (< 8 KB): status, quality, cost, `safe_mode`, log tail, trimmed result |
| `wait_for_run` | Wait for a finish or a timeout. `timed_out: true` is not an error |
| `cancel_run` | Cancel an active run |
| `list_runs` | Recent runs with `validation_passed` / `eval_score` |

A run counts as good only when `quality.validation_passed` is true. Browser and apply
runs take minutes and may queue, so ask the model to report the `run_id` and check
back later instead of waiting.

## Example prompts

- "What automations can you run for me?"
- "Run a Hacker News digest of the top 10 stories and summarise it."
- "Dry-run a Greenhouse apply on the `anthropic` board for backend roles in Taipei,
  then tell me which jobs it would apply to."
- "Which of my runs failed validation this week, and why?"

## Troubleshooting

| Message | Fix |
|---|---|
| "unreachable at http://127.0.0.1:8000" | Start the app, or fix `AAS_BASE_URL` |
| "API token invalid, expired or revoked" | Create a new token; check `API_TOKENS_ENABLED` |
| "The payload does not match the automation's schema" | Call `describe_automation` and fix the listed fields |
| "This would perform a real action" | Expected: submit from the web UI |
| "Rate limited" | Wait for `Retry-After`, or raise `API_RUN_RATE_LIMIT` on the app |
