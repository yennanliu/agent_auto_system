# Resume Tailor (`resume_tailor`)

Give it a list of jobs and your résumé; it writes one tailored résumé per job and a report
on how well each fits. **Nothing is submitted.** Read the result on the **Résumés** page
(`#resumes/<run>/<job>`), or with **Open report** on the run in Activity.

## Input

| Field | Meaning |
|---|---|
| `jobs` | Up to 10. Links, one per line (list numbers are fine). To paste a description instead, put it between lines of `---`; do that when a page needs a login. |
| `resume_path` | On the server: one `.pdf` / `.txt` / `.md`, a comma-separated list, or a folder of versions for different roles (`ai` / `infra` / `swe` in the file name, and the narrower `fde` / `sre` / `backend` / `fullstack`, picked when the job title says so; subfolders are not read). Empty = `ATS_RESUME_PATH`, then `GREENHOUSE_RESUME_PATH`. |
| `report_language` | Language of the evaluation and suggestions. The résumé keeps its own. |

## What the page shows, per job

| Tab | Content |
|---|---|
| Updated résumé | Shown first: the full text to read or copy, with TXT and PDF downloads |
| Diff | Every line of the new résumé next to its closest source: reworded, taken from another version (named), or **new** (no close source). Then what was left out |
| Evaluation & suggestions | Fit score (and the score before tailoring), verdict, suggestions, each requirement as met / partial / missing with a quote from the résumé, strengths, gaps, what an interviewer will probe, and the counted figures |
| Job description | The posting's text as read |
| Résumé versions | All versions, the one used first opened |

## How it works

1. **Read the job.** Headless Chromium renders the page. An embedded schema.org `JobPosting` is
   used as is; otherwise the LLM names the first and last line of the posting and the code cuts
   those lines out, so the text is always the page's own. A closed job fails with the page's own words.
2. **Tailor.** Same rules, keyword plan and fact check as the apply types
   ([ats_apply.md](ats_apply.md#tailored-résumé-tailor_resume)), plus one: a line
   that repeats six words in a row from the posting, found in none of your versions, is refused
   (a duty taken from the job is not your experience), and so is a SKILLS item in words only the posting has, and so is a summary that claims the job's
   title or duties in words none of your versions use, one that says "expert in" a tool only one past
   job's bullets mention (list it in SKILLS if you are) or in the posting's own phrases, or a bullet that adds a tool you know to work
   you never said it was used for. Employer, title, date and contact lines are
   always your template's own; the headline keeps only a role and a focus your own titles, headlines,
   summaries or SKILLS state, and your template's role when it is the job's. Ordinary words the
   posting shares with your résumés ("Sales", "Technical") are neither asked for nor kept in SKILLS
   (`skill_test`), and a skill you qualify, "Go (side projects)", keeps those words. A phrase only your
   bullets use ("performance tracking") stays a keyword for a bullet but is not listed as a skill. Your
   phone, e-mail and links are put back when the draft lost one (`own_contacts`). Up to 3 drafts. If none
   passes, each failing bullet of the last one is swapped for your own bullet about the same work at the
   same employer (or left out), a failing summary for your own, and the draft is checked again; the page says how many. If that fails
   too, the draft is shown as **Needs review**, with the reason and no download.
3. **Review.** Another model of the same provider scores it. Quotes that are not in the résumé
   are marked *unverified*. If no second model is available, the page says so.

The fit score is one model's opinion. The counted figures (keywords, bullets with a number,
repeated bullets) involve no model.

## Safety

- The report shows the résumé file's text, so only an admin's run may read any path. Other users
  may only name files under `RESUME_TAILOR_ROOTS` (comma-separated folders; unset = none).
- Job links must resolve to public addresses, checked again after redirects.
- The run result holds your full résumé text, contact details included. Like any run result it is
  sent to the LLM provider, and to Langfuse when that is configured. Deleting the run deletes it here.

## Saving to a résumé space

With `RESUME_SPACE_DIR` set to a clone of a private repo that has `scripts/space.py`, each run whose
`resume_path` is that repo's `templates/` folder is saved there: the résumés that passed the fact check,
their JDs, scores and template versions, committed and pushed by the script. Runs with any other résumé
path are never copied, so another user's résumé does not end up in your repo. The run log says what was
saved, or why not; a failure never changes the run, and the result is on the Résumés page either way.
Without access to the remote, the script still commits on this machine and pushes at the next sync that gets through.

## Code

`src/jobapply/flows/resume_tailor_flow.py` (steps) · `tools/resume_report.py` (reading, retries,
review parsing, diff) · `crews/resume_report_crew/` (locator, reviewer) ·
`src/routers/resume_reports.py` · `ui/js/resumes.js`

## In the apply automations

This job type only reports. The same rewrite and fact check can run inside every apply
automation, switched per automation in **Admin → Résumé tailoring** or per run with
`tailor_resume`: see [ats_apply.md](ats_apply.md#tailored-résumé-tailor_resume).
