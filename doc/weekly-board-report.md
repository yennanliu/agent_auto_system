# Weekly board report

Once a week, rescan the Greenhouse and Workday boards and open GitHub issues that list
only the **roles that are new since the last report**. It automates what was done by hand
for #247–#254 (Greenhouse, per country) and #130 / #134 / #137 / #138 (Workday, per region).

| | |
|---|---|
| Script | `scripts/weekly_board_report.py` |
| Schedule | `.github/workflows/weekly-board-report.yml`: Mondays 01:23 UTC (09:23 Asia/Taipei), or **Actions → Weekly board report → Run workflow** |
| State | `report/weekly_boards/seen.json`: ids of the postings already listed; the workflow commits it |
| LLM | none. Titles and locations are matched by rules, so there is no model, key or cost |

## What a run does

1. **Scan**: `greenhouse_country_boards.py scan` and
   `ats_country_boards.py scan --platform workday`. A board that was throttled is asked
   again with `--resume` (two more passes); it is never recorded as gone.
2. **Render** the usual lists, keeping only roles that are not in `seen.json`:
   - Greenhouse: one list per country preset (`greenhouse_country_boards.py report --list`).
   - Workday: Asia and Europe, each as SWE and as AI engineering
     (`ats_region_report.py <region> [--role ai]`).
3. **Open one issue per list** that has a new role, labelled `job-boards`. A list with
   nothing new opens no issue, so a quiet week is a few issues, not twelve.
4. **Remember** what each issue listed, right after it is open, and commit `seen.json`.

Each issue starts with a **New roles only** note: how many matching roles are open, how
many were already known, how many are new. Its board list is ready to paste into
`greenhouse_apply` / `ats_apply` (dry run first).

Both scans are throttled on purpose: Greenhouse blocks an IP that reads too fast and
Workday answers 429 / 502 across tenants.

## The workflow's three jobs

On a GitHub runner the Greenhouse scan takes about 35 minutes, but Workday lets a runner's address check only about 250
boards an hour. The first run, one job for everything, was cancelled at the six hour
limit with 1,000 of 1,740 Workday boards checked and nothing reported. So the workflow
splits the work:

| Job | Does | Time |
|---|---|---|
| `greenhouse` | `--only greenhouse --create-issue`: scan, open the Greenhouse issues, commit `seen.json` | ~40 min |
| `workday-scan` (6 shards) | `--only workday --scan-only --shard <i>/6`: each shard checks its sixth of the boards on its own runner and uploads its cache as an artifact | ~1–2 h each |
| `workday` | `--only workday --workday-shards shards --create-issue`: merge the caches that arrived, open the Workday issues, commit `seen.json` | minutes |

The Greenhouse issues no longer wait for Workday. `workday` runs after both other jobs
(so the two never push `seen.json` at once) and also when a shard failed. A board belongs
to a shard by a hash of its name, so the shards never overlap. To change the number of
shards, change `WORKDAY_SHARDS` and the `matrix.shard` list together.

## When something goes wrong

| What happened | Result |
|---|---|
| A scan exits with an error, or a cache comes back with no live board | exit 1, no issue, nothing remembered |
| Some boards never answered | the run reports the boards that did; the missing ones are picked up next week (their roles are still unseen) |
| A Workday shard fails or is cut short | the lists are made from the shards that arrived (the log says how many are missing); the missing boards' roles are not remembered, so next week lists them |
| `gh` fails half way | the issues already open are remembered, the rest are listed again next run |
| `seen.json` is deleted | the next run lists every open role (the first, full list). Re-seed instead: see below |

## Running it yourself

```bash
uv run python scripts/weekly_board_report.py                  # scan, write the markdown, open nothing
uv run python scripts/weekly_board_report.py --skip-scan      # same, from the caches as they are
uv run python scripts/weekly_board_report.py --create-issue --label job-boards
uv run python scripts/weekly_board_report.py --skip-scan --seed   # remember today's roles, report nothing
uv run python scripts/weekly_board_report.py --only greenhouse    # one platform: greenhouse | workday
```

The markdown goes to `data/weekly_board_reports/<date>/`. Only `--create-issue` and
`--seed` write `seen.json`; a dry run changes nothing.

On the machine that applies, roles in the applied ledgers (`data/greenhouse_applied.json`,
`data/ats_applied.json`) are left out as well. CI has no ledger, so there the seen file is
the only filter.

### As a local cron job instead of GitHub Actions

Use this if GitHub's runners get blocked by a board API. Keep the state outside the
checkout so the working tree stays clean, and disable the workflow so the two do not both
report:

```cron
23 9 * * 1  cd ~/agent_auto_system && uv run python scripts/weekly_board_report.py --create-issue --label job-boards --seen data/board_seen.json >> data/weekly_board_report.log 2>&1
```

## Leaving employers out

Set the repository variable `BOARD_REPORT_EXCLUDE` (Settings → Secrets and variables →
Actions → Variables) to a comma-separated list of Greenhouse board names or Workday
tenants, or pass `--exclude-board` locally:

```bash
gh variable set BOARD_REPORT_EXCLUDE --body "someboard,sometenant"
```

An excluded employer's roles are not remembered, so they are listed once the exclusion is
lifted.

## Changing what is listed

- **Countries / regions**: `COUNTRIES` in `scripts/greenhouse_country_boards.py`, `REGIONS`
  in `scripts/ats_region_report.py`. A new country's open roles are all new on its first run.
- **Titles**: `is_engineering_title` (Greenhouse), `is_swe` / `is_ai` (Workday).
- **Day and time**: the `cron` line of the workflow.
