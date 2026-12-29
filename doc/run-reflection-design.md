# Run reflection — learning from every automation run

> Status: **design / options only — nothing here is implemented.**
> Date: 2026-12-21

## 1. Problem

Every run already records a lot of evidence: `run.result` (applied / skipped lists
with per-item reasons, `warnings`, `summary`), the step `log`, `validation_reason`,
`eval_score` / `eval_notes`, retries, model fallback, cost and duration. Canaries add
scraper-drift results.

Nobody reads that evidence across runs. Lessons are rediscovered by hand, in chat,
and then lost. For example, one batch of 11 `tw104_apply` / `linkedin_apply` runs on
2026-12-21 surfaced all of these, and none of them was written down anywhere durable:

| Signal in the run | What it teaches | Where it should go |
|---|---|---|
| `linkedin_apply` "Worldwide" refused (no working worldwide filter) | The job's payload is unrunnable; the UI should not let you save it | issue (UI validation) / fix the job |
| LinkedIn daily Easy Apply cap hit in the 2nd of 7 queued runs; the other 5 then did nothing | Queueing many LinkedIn runs on one day is wasted; the cap should be shared state that skips queued runs early | issue (scheduler / concurrency) |
| 104 bot check at page 118 while 4–5 `tw104_apply` runs were active | Effective safe concurrency for 104 is lower than configured | config change (`concurrency.yaml`) |
| 104 keyword `AI`: 403 scanned, 0 new, 343 filtered | Keyword is saturated / too broad; costs 10 min of LLM filtering per run | job tuning / lower cadence |
| Taiwan part-time LinkedIn: 365 of 383 skipped as Full-time | The search does not apply the job-type filter at query time | issue (scraper) |
| `modal page did not load` ×15, `did not reach Submit within 12 steps` ×2 | Possible DOM drift in Easy Apply | issue / canary candidate |
| `clicked 確認送出 but never reached /job/apply…` | Unconfirmed submit — needs manual check | manual follow-up list |

Goal: turn each run's (or each batch's) evidence into **durable, reviewable
lessons**, routed to either a **GitHub issue** (something to fix in code/config) or a
**committed workspace in the repo** (knowledge to keep), without leaking personal data.

## 2. Constraints

- **The repo is public.** Run results contain the candidate's name, email, phone,
  answers, the companies applied to and job URLs. Anything committed or put in an
  issue must be redacted/aggregated. `data/` (ledgers, answers, sessions) stays
  git-ignored and is never a source for committed text verbatim.
- **Runs live in the local DB.** A GitHub Action (like `daily-new-jobs.yml`) cannot
  read `data/auto.db`; reflection has to run where the server runs, or read through
  the REST API / `aas-mcp` with a `read` token.
- **Reflection must never break a run** — same rule as `evaluator` and
  `langfuse_tracer`: degrade to a no-op, never raise into the executor.
- **Scraped text is untrusted.** Job descriptions and page text end up in logs; an
  LLM reflector must treat them as data (prompt-injection risk), and any lesson that
  feeds back into automation behaviour needs a human gate.
- **No duplicate noise.** The same failure in 30 runs should be one issue with a
  counter, not 30 issues.

## 3. Approaches

### A. Deterministic post-run digest (no LLM)

After `_update_run()`, a pure function turns the run into a small structured
"reflection record": counts, a histogram of normalized skip/failure reasons, warnings,
stop reason (cap hit, bot check, incomplete listing), duration, cost, eval score.
Reasons are normalized into **fingerprints** (e.g. `linkedin.daily_cap`,
`tw104.bot_check`, `linkedin.modal_not_loaded`) by a per-automation rule table,
declared on the `AutomationSpec` (like `canary`).

- Output: a DB row (`RunReflection`) and/or a line in a committed digest file.
- Pros: cheap, deterministic, testable, no privacy surprises (it only emits counts and
  fingerprints), works offline.
- Cons: only finds what the rules already know about; new failure modes end up as
  `other`.

### B. LLM reflection step in the harness ("Reflexion"-style)

A new harness stage after `validate → evaluate`: an independent model (same
independence rule as the eval judge) reads the result, the tail of the log and the
digest from A, and returns structured lessons:

```json
{"lessons": [{"fingerprint": "...", "category": "bug|config|tuning|data|drift|manual",
  "observation": "...", "evidence": ["run 1112: ..."], "suggested_action": "...",
  "confidence": 0.0}]}
```

- Pros: catches new patterns, writes readable explanations, proposes the action.
- Cons: costs tokens on every run; non-deterministic; hallucination risk (it needs
  evidence quoted from the run); prompt-injection from scraped text.
- Variant: only run B when A flags something abnormal (failure, `other`-bucket
  reasons, 0 applied, a warning). That cuts most of the cost.

### C. Issue filing with fingerprint dedupe

Route `bug` / `drift` / `config` lessons to GitHub issues. Each fingerprint maps to
**one** open issue, found by a hidden marker (`<!-- reflection:linkedin.daily_cap -->`)
or a label. A new occurrence adds a comment, or updates a counter in the issue body, and
never opens a duplicate. Open an issue only when a threshold is crossed (e.g. seen in
≥ N runs or ≥ 2 days), the same "page on the flip" idea as `canary.decide_alert()`.

- Pros: lands where code work is tracked; dedupe keeps it quiet; closed issues show
  the lesson was acted on (and reopen if it comes back).
- Cons: needs `gh` auth from the machine that has the DB; issue text must be redacted;
  noise if the thresholds are wrong.

### D. Committed reflection workspace in the repo

A folder, e.g. `reflections/`, maintained by a script and committed by a PR or a
direct commit (the same mechanism as `report/YYYYMMDD/new_job.txt`):

```
reflections/
  LESSONS.md                    # curated, human-reviewed, per automation
  <job_type>/YYYY-MM-DD.md      # auto-generated daily digest (aggregates only)
  fingerprints.yaml             # known fingerprints → meaning, owner, linked issue
```

- Pros: lessons are versioned, diffable and greppable, and Claude Code / humans read
  them as context; `LESSONS.md` becomes onboarding material for each automation.
- Cons: a public repo means strict aggregation (no companies, URLs or answers); daily
  files can grow into noise, so they need a retention or rollup policy.

### E. Periodic batch reflection (cross-run, nightly or weekly)

Instead of (or in addition to) per-run reflection, a scheduled job reads all runs since
the last reflection and looks for **trends** no single run shows: yield per keyword
over time (saturation), per-board apply rate, cap and bot-check frequency by time of day,
eval score drift, cost per successful application, model-fallback rate. Implemented as
a script (`scripts/reflect_runs.py`) run by the in-app `CronScheduler` or by local cron,
writing D and calling C.

- Pros: the most valuable lessons are trends (e.g. "104 `AI` keyword has produced 0
  applications in the last 5 runs"); one LLM call per batch, not per run.
- Cons: lessons arrive late (up to a day); needs a "since" watermark.

### F. Claude Code agent reflection via `aas-mcp`

A scheduled Claude Code session (a `/schedule` routine, or local cron running
`claude -p`) with a `read`-scope `aas-mcp` token reads recent runs, compares them with
`reflections/LESSONS.md` and open issues, and then opens or updates issues and a PR
that edits `LESSONS.md`.

- Pros: no new app code; full reasoning and repo context; output is a reviewable PR;
  it reuses the existing safety boundary (MCP is a read-only REST client here).
- Cons: depends on an agent session being available; harder to unit-test; cost per
  session; the MCP read API may need a "runs since" / result-detail endpoint.

### G. Closed loop — lessons feed back into automations

Turn approved lessons into inputs the flows read at start: e.g. per-automation
`known_pitfalls` in the spec, suggested default answers appended to a *review queue*
(never directly into `data/default_answers.txt`), keyword retirement suggestions,
concurrency suggestions.

- Pros: this is the point of learning: the next run behaves better.
- Cons: highest risk; it must be gated by a human approval step (PR review or an
  Admin UI "accept lesson" button), and must never let scraped text change behaviour
  directly.

### H. Human-in-the-loop annotations in the UI

Add a "lessons" panel on the run page: show A/B output, and let the user
accept / dismiss / edit a lesson, or turn it into an issue with one click. Dismissals
teach the fingerprint table what is noise.

- Pros: cheap to curate; builds labelled data for improving A/B.
- Cons: only works if someone looks at the UI.

## 4. Comparison

| | Cost | Determinism | Finds new patterns | Cross-run trends | Privacy risk | Effort |
|---|---|---|---|---|---|---|
| A digest | ~0 | high | no | via E | low | S |
| B LLM per run | $$ | low | yes | no | medium | M |
| C issues | ~0 | high | – (a sink) | – | medium (redact) | S |
| D workspace | ~0 | high | – (a sink) | – | medium (redact) | S |
| E batch | $ | medium | yes | **yes** | low (aggregates) | M |
| F agent | $$ | low | yes | yes | medium | S (no app code) |
| G closed loop | ~0 | – | – | – | **high** | L |
| H UI | ~0 | – | – | – | low | M |

A–B, E–F produce lessons; C and D are where they go; G and H decide what happens to them.

## 5. Suggested phasing (for discussion)

1. **A + D**: fingerprint table on the spec plus a deterministic digest; nightly
   aggregate committed under `reflections/<job_type>/`. No LLM, no issues yet.
   Learn what the fingerprints look like.
2. **E + C**: a batch script for trends; issues opened only for fingerprints over a
   threshold, deduped by marker.
3. **B (on anomaly only)** or **F**: LLM explanations for the `other` bucket and for
   new failure modes.
4. **H, then G**: curation in the UI, then the human-approved feedback loop.

## 6. Open questions

- Destination per category: is `config` / `tuning` an issue, or only a line in
  `LESSONS.md`?
- Redaction policy: is the company name allowed in public text (it already is in
  `report/`), but never URLs to applications, answers or personal fields?
- Where the batch runs: in-app scheduler (`CANARY_ENABLED`-style flag) vs local cron
  vs a Claude Code routine.
- Does `aas-mcp` need a "runs since <id>" and a "run result detail" tool for F?
- Retention: roll daily digests into a weekly file after N days?
- Should reflection see runs triggered by other users and API tokens, or only the
  owner's?
