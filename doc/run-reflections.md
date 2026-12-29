# Run reflections

After each run finishes, the runner writes a short note about it to a GitHub issue, so
runs can be audited and learned from later (`src/automation/reflection.py`). The idea
and the format come from my-manager's `scripts/reflect.py`; both can write to the same
daily issue.

- **One issue per day**, titled `運作回顧 YYYY-MM-DD`, label `reflection`. One comment per run.
- **A day with a problem** (a run that failed, finished with warnings, recorded an
  error, or left submits unconfirmed) gets the `needs-review` label and stays open until you close it. Other days are
  closed when the next day's issue is opened. A closed day is reopened if a later run
  that day goes wrong.
- **Sections** (only the ones with content): 事件與錯誤 (the error, a failed validation),
  踩坑 (the run's warnings), 環境事實 (result counts, model, tokens, cost, duration,
  dry-run or real), 能力缺口 (required questions an apply run could not answer, and how
  many the LLM declined), 決策回顧 (how many answers the LLM wrote, how many sensitive).

## What is and is not written

Only what the program knows from the stored result and metrics. No model writes prose.
Not written: answers, names, résumé or log text. E-mail addresses are masked, each line
is cut to 500 characters, and an entry that looks like it holds a password or token is
not sent at all. These are pattern checks; they cannot catch everything, which is why
the target must be private.

## Setup

| Env | Meaning |
|---|---|
| `REFLECT_REPO` | `owner/name` of a **private** repo. Unset = the feature is off. A public repo is refused on every write (this repository is public, so point it elsewhere) |
| `REFLECT_GH_ACCOUNT` | take the token from `gh auth token --user <account>` |
| `REFLECT_GITHUB_TOKEN` | or give a token with Issues read/write on that repo (wins over the account) |
| `REFLECT_SCOPE` | `all` (default) or `problems`: only runs that need review |
| `REFLECT_STATE` | state file (default `data/reflect.json`; remembers the issue just opened) |

Restart the server after changing these.

## Limits

- A run cancelled from the UI writes no reflection (the executor never reaches its end).
- A reflection that cannot be written is logged as a warning and never affects the run.
- Runs on several machines can open the same day's issue twice; the lock is per machine.
- There is no long-term summary: the issues are the record.
