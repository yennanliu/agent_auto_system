# ATS Apply (`ats_apply`)

Auto-apply on employers' job boards across applicant-tracking systems, with no login.
It applies on **Greenhouse, Ashby, Workable, Recruitee, Teamtailor and SmartRecruiters**, and on **Workday**
at employers where you have an account and stored its password. Workday jobs at employers
without a stored account are discovered and listed for manual apply, and so are **Lever** jobs
([why](#lever-listed-for-manual-apply-hcaptcha)). A sibling of `greenhouse_apply`: same profile
fields, same LLM gates, same answer rules (shared through `tools/ats_common.py`).

## Boards

`boards` takes any mix of board or job URLs and `platform:token` shorthand, separated by
commas or new lines. Links inside copied text are picked out. `tools/ats_router.py` resolves each entry:

| Platform | URL forms | Shorthand |
|---|---|---|
| Greenhouse | `boards.greenhouse.io/<token>[/jobs/<id>]`, `job-boards.greenhouse.io/…` | `greenhouse:figma` |
| Lever | `jobs.lever.co/<site>[/<uuid>[/apply]]` (and `jobs.eu.lever.co`) | `lever:palantir` |
| Ashby | `jobs.ashbyhq.com/<page>[/<uuid>]` | `ashby:openai` |
| Workable | `apply.workable.com/<account>[/j/<SHORTCODE>]`, `<account>.workable.com/j/…` | `workable:huggingface` |
| SmartRecruiters | `jobs.smartrecruiters.com/<Company>[/<id>-slug]` | `smartrecruiters:BoschGroup` |
| Recruitee | `<company>.recruitee.com[/o/<slug>]` (custom careers domains: use the shorthand) | `recruitee:channable` |
| Teamtailor | `<company>.teamtailor.com[/jobs/<id>-<slug>]` (custom careers domains: use the shorthand) | `teamtailor:anyfin` |
| Personio (discovery) | `<company>.jobs.personio.de[/job/<id>]` (or `.com`) | `personio:clark` |
| BambooHR (discovery) | `<company>.bamboohr.com/careers[/<id>]` | `bamboohr:scribd` |
| Workday | `<tenant>.<wdN>.myworkdayjobs.com/[<lang>/]<site>[/job/…]`, `<wdN>.myworkdaysite.com/recruiting/<tenant>/<site>/…` | `workday:ngc.wd1/Northrop_Grumman_External_Site` |

A job URL applies to that one job and bypasses the keyword and location filters. A bare
token (`palantir`) is ambiguous and is rejected.

### Pasting links from a job board you browse yourself

Indeed's terms forbid automated access and automated applying
([terms, section 21](https://tw.indeed.com/legal?hl=en)), so you do the browsing and this
job type does the form:

1. On Indeed, open a job marked "Apply on company site" and click through.
2. Copy the address of the page you land on. Collect several, one per line.
3. Paste them into **Job Boards / Job Links** and run with dry-run on. Check `applied[]`,
   `skipped[]` and `manual[]`, then untick dry-run to submit.

`tools/ats_paste.py` handles links that aren't an ATS URL:

| Pasted link | What happens |
|---|---|
| Employer's page with `gh_jid=` / `ashby_jid=` in the address | Fetched once; the embed on the page names the board, giving that one job. For `gh_jid` without an embed (Stripe, Databricks), Greenhouse's API is asked for that job on the board named like the domain, and it counts only if Greenhouse says the job is published on that same site |
| Employer's page with one ATS job link presented as how to apply | Fetched once; that job |
| A short link that redirects to an ATS job | That job |
| Employer's page naming only a whole board, several jobs or no supported ATS | `manual[]`: never widened to the company's other jobs, unless `expand_career_pages` is on (below) |
| Indeed, LinkedIn, 104, Seek, JobStreet, Glassdoor | `manual[]` with what to do instead. **Never requested**, not even through a redirect |

A resolved job is treated like a pasted job URL: it skips the keyword and location filters.
Pages built entirely by JavaScript can't be read this way and stay manual. Only public
addresses are fetched, at most 30 per run.

### A careers page that lists several jobs (`expand_career_pages`)

Off by default. When on **and** `keywords` is set, a pasted page that names one whole board
(a link or redirect to it, several job links on it, a Greenhouse / Ashby embed, or the
board's address anywhere in the page source) is read as that board (`ats_paste.page_board`):

- the board is listed and filtered by `keywords` and `location`, like a board you paste;
- at most 3 applications go to it (`EXPANDED_BOARD_CAP`) unless `max_per_board` is set;
- a page naming boards of more than one company, or none, stays in `manual[]`;
- without `keywords` nothing is expanded and the run warns: the pick would be every open
  job at the company;
- the result's `expanded[]` lists each page and the board it led to.

A page about one job still gives that one job. The ledger, the per-run cap and the
"skip rather than guess" answer rules apply unchanged.

## Leaving titles out (`exclude_keywords`)

`exclude_keywords` (e.g. `manager, director, intern`) drops a listed job whose title has
every word of a phrase, as whole words, whatever `keywords` matched: `platform engineer`
also matches "Engineering Manager, Platform". The run reports `excluded_by_title`. A job
link you paste is never excluded.

## Discovery sources (`sources`)

Besides boards you name, `sources` finds jobs elsewhere (`tools/ats_sources.py`). Each
source splits what it finds in two:

- **links to a supported ATS** are added to the run like a board would be. Unlike a job URL
  you paste, they are **still filtered** by `keywords` and `location`. When a post links
  specific jobs, only those jobs are used, not the company's whole board;
- **everything else** (a careers page, an e-mail address, a job-board listing) is
  returned in `manual[]` with `source` and a `source_url` linking back.

`boards` is optional when `sources` is set. A run that finds only manual leads returns
them without needing a résumé.

| Source | Where | What it yields (checked live, Nov 2026) |
|---|---|---|
| `hn` | the latest "Ask HN: Who is hiring?" thread (official Algolia API) | The best source. Of 243 posts, 36 linked a supported ATS directly (mostly Ashby, then Lever, Greenhouse, Workable) and 74 gave an e-mail address. Keywords and location are matched against the whole post. Posts marked "no longer hiring" are skipped. |
| `remoteok` | `remoteok.com/api` | **Discovery only.** The apply button (`/l/<id>`) redirects back to Remote OK even in a real browser. 2 of 97 listings had an ATS link in their text, and those get routed. |
| `remotive` | `remotive.com/api/remote-jobs` (one `search=` per keyword, up to 5, merged) | **Discovery only.** The employer link isn't on the job page. 1 of 16 listings had an ATS link in its text. |
| `weworkremotely` | the programming and devops RSS feeds | **Discovery only.** Job pages need a job-seeker account and sit behind a Cloudflare check. The RSS descriptions had no ATS links. |
| `himalayas` | `himalayas.app/jobs/api/search` (one `q=` per keyword, up to 5, 2 pages of 20 each) | **Discovery only** (checked Dec 2026). The apply link points back at Himalayas and its job pages refuse scripts (HTTP 403). Each lead carries the board's `job_types` (`Full Time`, `Part Time`, `Contractor`, …) and `remote_scope` (the countries a hire may live in; `Worldwide` when unrestricted). |
| `jobicy` | `jobicy.com/api/jobs` (one `tag=` per keyword, up to 5, 50 each) | **Discovery only.** Jobicy asks that applications go through its job URL. Leads carry `job_types` (Jobicy's own `jobType` labels as given, e.g. `Full-Time`, `Part-Time`, `Contract`, `Internship`) and `remote_scope` (from `jobGeo`). |
| `workingnomads` | `workingnomads.com/api/exposed_jobs/` (its ~40 newest jobs, matched locally) | Its apply link (`/job/go/<id>`) **302-redirects to the employer**: for up to 20 matching listings the redirect is read, not followed. A target that is one ATS job is applied to; a whole ATS board or any other employer page becomes the lead's `url` (the board link stays in `source_url`). Live (Dec 2026), 0 of 40 targets were an ATS: most were staffing agencies (lemon.io, Proxify), and some stay on a Working Nomads confirm-location page. No job-type field; title words still type it. |
| `arbeitnow` | `arbeitnow.com/api/job-board-api` (newest 2 pages of 300; no search parameter, so keywords are matched locally) | **Discovery only.** Mostly onsite jobs in Germany / Europe; an onsite listing gets its real location (or `Germany`), never "remote". About 2 % of listings name an ATS in their text, often in a footer, which is not routed. Leads carry the board's `job_types` (English, German or French labels). |
| `seek_au`, `seek_nz`, `jobstreet_sg`, `jobstreet_my`, `jobstreet_ph`, `jobstreet_id` | Seek's search API (`/api/jobsearch/v5/search`, one per market; your first location is sent as Seek's `where`) | **Discovery only.** It's one platform: Seek in AU/NZ, JobStreet in SE Asia. Applying is Seek's own logged-in Quick Apply, and job pages are behind a bot challenge, so here every match is a manual lead linking to the job — use the **Seek Quick Apply** automation (`seek_apply`, [seek_apply.md](seek_apply.md)) to apply. The site's country is added to each location (JobStreet SG says just "Central Region"). The API is internal and undocumented, so a run makes at most 5 searches per market. **JobsDB HK / TH** answer with HTTP 403 and aren't included. |

**Which links count.** On a job-board listing (`remoteok`, `remotive`, `weworkremotely`,
`himalayas`, `jobicy`, `arbeitnow`, `workingnomads`),
an ATS link is routed only when it is **presented as how to apply** ("Apply here",
"To apply: …"). Links to other roles ("take a look at our Senior DevOps position") and
footers (an EEO or AAP policy, privacy notice or benefits page) are not routed, and the
listing stays a manual lead. Real listings had both: one employer's "AAP Policy Statement"
footer pointed at a *different* Lever job. HN hiring posts are about hiring, so their ATS
links route unless they are boilerplate. Links to an ATS we can't apply on stay in the
lead as a manual link.

The job boards' API terms ask for a link back and credit. Every lead keeps the board's own
job URL and names the board in `reason`.

### Finding board leads on the employer's own ATS (`resolve_employers`)

The remote boards rarely expose the employer's form, so their listings are manual leads.
With `resolve_employers` on (the default; `ATS_RESOLVER_ENABLED=0` turns it off server-wide),
`tools/ats_resolver.py` looks each lead's company up on **Greenhouse, Lever, Ashby,
Workable, Recruitee and Teamtailor** with the adapters' own read-only `discover()`, and
turns it into a job ref **only when that board lists the same job title** (normalised).
A token match alone can be a different company with the same name, so it is never
applied to. Resolved jobs go through every filter, the ledger and the answer rules like
any sourced job, and are listed in `resolved[]` (`resolved_count`). If the employer's
listing then fails or its own location fails your filter, the lead goes back to `manual[]`
with that reason. A resolver error is a warning; its leads stay manual.

| Step | How |
|---|---|
| Tokens | The board's `company_slug`, else the name: `grafanalabs`, then `grafana-labs` |
| Cache | `data/ats_resolver.json` (git-ignored; `ATS_RESOLVER_CACHE`): hits for 7 days, misses for 30 |
| Scan caches | A token in `data/greenhouse_boards.json` / `data/ats_boards.json` names its platform, with no probing |
| Probe | Both spellings on Greenhouse / Lever / Ashby, the compact one on Workable / Recruitee / Teamtailor. 404 or a connection error = miss |
| Budget | ≤ 30 companies and ≤ 120 lookups a run, 0.3 s apart (≈ 2 min worst case); companies with the most leads first |
| Throttle | 403 / 429 skips that platform for the rest of the run. The miss is cached with the platforms it couldn't ask (`unasked`), and the next run asks only those |

**HN posts that link the employer's own site** (no ATS link in the post) get two more
tries, in this order:

1. **The careers page.** The post's careers link is fetched (one GET, ≤ 30 pages a run) and
   its ATS links are routed like an HN post's: job links become job refs, a bare board link a
   board ref. The employer's own page is its word, so no title check is needed. Live:
   Namespace's page linked 16 Ashby jobs.
2. **A role-checked name probe**, when the page is unreadable (a bot wall answers 403) or
   links no ATS. The company name (parentheses dropped: "Enveritas (YC S18)" → `enveritas`)
   is probed as above, and the board is accepted only when it lists a role the post's header
   names: a role of three words or more may sit inside a longer title ("Backend Software
   Engineer" in "Backend Software Engineer - Python/Postgres"); a two-word one ("Software
   Engineer") must be the whole title. Live, the looser rule took UK "CORTEX" for the US
   company on `greenhouse:cortex`. An accepted board becomes a board ref, so the run's
   keywords, location and `remote_scope` still pick its jobs; if none is picked, the lead
   goes back to `manual[]`.

Each match is logged and listed in `resolved[]` with `via` (`careers page` / `name + role`).

Live (Dec 2026, Himalayas + Jobicy + Remotive + Remote OK, keywords `software engineer,
developer, python`): 142 leads from 114 companies. Run 1 resolved **21 (15 %)**; run 2,
reusing the cache, **29 (20 %)**. Most resolved boards are on Greenhouse. Workable
throttles (HTTP 429) after a few dozen probes in every run.

### Job type and remote scope (`employment_types`, `remote_scope`)

Two optional filters for **source listings** (boards you paste are not filtered by them):

| Field | Example | Keeps |
|---|---|---|
| `employment_types` | `contract, part_time` | listings of any of these types: `full_time`, `part_time`, `contract`, `freelance`, `internship`, `temporary` (`pt`, `ft`, `contractor`, `gig`… are accepted) |
| `remote_scope` | `worldwide, asia, taiwan` | remote listings that may hire there. A listing that says worldwide / anywhere, or doesn't say, always matches. `asia` also matches `APAC`, `europe` matches `EU` / `EMEA`, `us` matches `USA` / `United States`; there are no per-country presets (`asia` doesn't match `Philippines`). A bare "Remote" location counts as not stated. Onsite listings are dropped: Arbeitnow's onsite jobs, HN posts whose header says onsite / hybrid and never remote, and Seek / JobStreet jobs that don't say remote or work from home. A remote Arbeitnow job shows its office city in the location but states no scope |
| `include_unknown_type` | on (default) | with `employment_types` set, also listings whose type nobody states (Remote OK, We Work Remotely) |

The type comes from the board's own label, normalised by `ats_common.normalize_job_types`:
Himalayas `Contractor`, Jobicy `part-time`, Remotive `job_type`, Seek / JobStreet
`workTypes`, Arbeitnow's English / German / French labels (`parttime fixed term` = part-time
+ contract, `Unbefristeter arbeitsvertrag` = full-time, `Werkstudent` = part-time). Title
words add a type: `Contractor`, `Freelance`, `Part-time`, `Intern(ship)`, and `Contract` when
set apart (`… (Contract)`, `… | Contract`, a trailing `Contract`; not `Contract Manager`).
HN posts are typed from their header (`Acme | Engineer | Contract | Remote`). The filter
runs before a listing's ATS link is routed, so a full-time job never reaches the adapters
on a contract-only run. Himalayas (`employment_type=`, comma-separated) and Jobicy (`type=`,
one request per type; it has no `freelance` / `temporary` filter, so those get one
unfiltered request) filter on their side too, so the request budget goes to jobs of the
wanted type. Every lead carries `employment_types` (`[]` = unknown) and, where
the board says, `job_types` (its own labels) and `remote_scope`. The result reports
`filtered_by_type` / `filtered_by_scope`.

**Not built:** **Built In** only shows the employer link to signed-in users (`applyUrl` is
empty when signed out), and its Apply button opens a login popup. **Google Jobs** has no
official API, and the usual route (SerpAPI) needs a paid key, so it couldn't be tested
here. A new source is one function that returns `{"refs", "manual", "warnings"}`,
registered in `SOURCES`.

## Funnel

Each platform is an `Adapter` (`tools/ats_<platform>.py`). The runner
(`tools/ats_apply_tool.run_ats_apply`) does everything else: title and location matching,
round-robin across boards, the "already applied" ledger, the relevance gate, caps, and
dry-run.

| Step | Greenhouse | Lever | Ashby | Workable |
|---|---|---|---|---|
| Discover | Job Board API | Postings API `api.lever.co/v0/postings/<site>` | Job Board API `api.ashbyhq.com/posting-api/job-board/<page>` | `POST apply.workable.com/api/v3/accounts/<acct>/jobs` |
| Read the form (no browser) | `…/jobs/<id>?questions=true` | the server-rendered apply page's HTML (`li.application-question`) | the hosted page's public GraphQL `ApiJobPosting` | `GET apply.workable.com/api/v1/jobs/<code>/form` |
| Fill | react-select by input id | inputs by `name`. Radio and checkbox values are the option texts. Location is an autocomplete | `[data-field-path=<path>]` containers. Yes/No buttons, location combobox, date picker (MM/DD/YYYY) | inputs by id (phone by `name`). The dropdown is a combobox with its own listbox. Booleans are radio buttons valued `true`/`false`. The cookie banner is declined first |
| Confirmed when | `/confirmation` page | `/thanks` page | "Thank you for applying" | "Application submitted" |

Answers are planned **in Python before any browser opens**, using the same rules as
Greenhouse (`ats_common.answer_question`): extra answers, profile defaults, sponsorship
vs. authorization, languages, "decline" for EEO questions, and acknowledgements. A
required question with no confident answer **skips the job**, never guessed.

### LLM answers to required questions (optional)

The screening answerer (`GreenhouseAnswerCrew`, shared by `greenhouse_apply`, `ats_apply`
and `seek_apply`) is asked only about a **required** question the rules missed, and only
when `candidate_background` is set or `answer_from_resume` is on. A job is skipped only when
neither the rules nor the answerer can answer, and the question is then **reported**. The
rules below are enforced in code rather than in the prompt:

| Rule | Where |
|---|---|
| **Sensitive questions** (work authorization / visa / citizenship, criminal record, pay, notice or start dates, clearances / certificates / licences, identity numbers, legal undertakings) are answered like any other, from your facts with checked evidence, and flagged `sensitive: true`. `llm_sensitive=skip` keeps them from the LLM altogether | `core/planning.SENSITIVE_RE`, `is_sensitive` |
| **Self-identification** (gender, ethnicity, veteran, disability…) is never put to the LLM: the only answer is the decline option | `call_answer_fn`, `DEMOGRAPHIC_RE` |
| **Evidence**: each answer comes with a passage quoted from your own facts; the flow checks the quote is really there (case and whitespace folded) and drops the answer if not | `greenhouse_apply_flow._evidence_found` |
| **Second reader**: a drafted answer that passes the quote check is re-read by `AnswerCheckCrew` against all your facts, on another model of the run's provider when there is one (the drafting model only as a last resort). It must say `supported`; a rejection, an unreadable verdict or a failed call drops the answer. The quote must be at least 3 words | `_check`, `_checker_llm`, `MIN_EVIDENCE_WORDS` |
| **Facts** are your `candidate_background`, your saved `keyword: answer` lines, and with `answer_from_resume` the résumé text at `resume_path` (every variant in a folder), up to 24,000 characters | `_candidate_facts` |
| **Scope**: `llm_answer_scope=select` lets it only pick among a question's options, never write text | `build_llm_callbacks` |

The run result reports both sides:

- `llm_answered[]`: every answer it wrote (`company`, `title`, `job_id`, `question`,
  `answer`, `evidence`, `sensitive`), sensitive ones first; counts in `llm_answered_count`
  and `llm_sensitive_count`. Read it on a dry run before submitting.
- `llm_declined[]`: every question it was asked and did not answer, with the `reason` and,
  when the model had an answer whose evidence failed the check, that `suggestion`. These are
  the answers to add to `data/default_answers.txt`, where the rules use them without the LLM.

One question is put to the LLM once per company and run.

Platform specifics:

- **Ashby and Workday date questions** ("When can you start?") are answered from the notice period
  (`2 weeks` → today + 14 days) or from an explicit `start date: 2027-01-15` extra answer.
- **Contact fields** on Ashby and Workable are recognised by label
  (`ats_common.standard_for_label`). A sentence that only mentions GitHub or LinkedIn
  ("Share 2–3 contributions (GitHub PRs…)") is treated as a question, not the URL field.
- **Ashby fields that differ per company:** a digits-only field gets the bare number of a saved
  answer (`50,000€` → `50000`), or nothing when that would be a guess (a range, another currency
  or period than the question's). A name field relabelled "First name" gets the first name. A
  country question whose list has no cities gets the country.
- **"Living in X, or willing to relocate?"** with only Yes / No is "Yes" when either half is true.
  Willingness comes from a saved `relocate: …` answer; without one the question stays unanswered.
- **Options that are statements** ("I have the right to work … and do not need a sponsor") are
  checked against the candidate's work status for that country. A false one is replaced by the one
  true statement, or the question stays unanswered.
- **Written-answer prompts** ("Tell us about…", "In 2–3 lines…") never get a one-word rule answer.
  They go to a saved answer, then the LLM answerer, or stay unanswered.
- **Questions Ashby shows only after an answer** ("Please briefly describe your current situation"
  after Yes to visa sponsorship) are not in its form API. After filling, the page is read again and
  each new required question is answered by the same rules; one with no answer skips the job, in a
  dry run too.
- **Ledger:** `ATS_LEDGER` (default `data/ats_applied.json`), keyed
  `<platform>:<token>/<job id>`. Greenhouse jobs also check and write the
  `greenhouse_apply` ledger, so switching between the two job types never re-applies.
- **Job ids:** one job can have several ids (a Workable shortcode or SmartRecruiters posting per
  ad), and a LinkedIn link may carry one the board doesn't list. `Adapter.listed_job_id` maps it
  to the listed id. Lever site names are case-sensitive, so the URL's spelling is tried too.
- Radio buttons and checkboxes are ticked and then **verified**. A click that lands on an
  overlay falls back to a DOM click (`ats_apply_tool.tick`).

## Recruitee: planned from the API, filled by question text

No account. The careers-site API (`<company>.recruitee.com/api/offers/` and
`/api/offers/<slug>`) lists every offer and describes its whole form, so it is planned
**before** the browser opens, as on Lever / Ashby / Workable:

- built-ins: `options_cv`, `options_cover_letter`, `options_phone`, `options_photo`, each
  `required` / `optional` / `off`. A required one the profile can't fill skips the job; a
  required photo always does.
- `open_questions`: `boolean` (a Yes/No pair), `single_choice` / `multi_choice` (one radio or
  checkbox per option), `string` / `text` / `salary` (text; a `salary` box is `type=number`,
  so only the amount is typed). `infobox` is skipped; `file`, `video` and `date` are never
  guessed (required → skipped).

The hosted form names its inputs after the API (`candidate.name`, `candidate.email`,
`candidate.phone`, `candidate.cv`, `candidate.coverLetterFile`, `candidate.agreements.<n>.consent`),
**but its question ids are the form's own, not the API's** (they are server-rendered and no
API exposes them). Each API question is therefore found by its **text**: the hidden
`candidate.openQuestionAnswers.<form id>.openQuestionId` input's parent starts with the
question. Only an exact match, or a long (40+ characters) first paragraph, counts, and it
must be unique; otherwise the job fails rather than filling the wrong question. Typing the
phone as `+886…` sets the country picker. Only **required** consent boxes are ticked.

Custom-domain careers sites may show a Cookiebot banner late, with only "Manage
preferences" / "Allow all". The adapter opens the preferences and saves with every optional
category off (never "Allow all"), again just before Send, since the banner covers it.

Some employers (bunq) send applicants to their own careers site instead of the hosted
form: that job fails with "form did not load".

**Verified live (dry run, Channable, 2026-11-20):** planned from the API, then every field
filled and the Send button found, not clicked. The confirmation after Send hasn't been
observed live.

## Teamtailor: planned from the server-rendered form

No account. Jobs come from the career site's JSON Feed (`<company>.teamtailor.com/jobs.json`:
`url` = `…/jobs/<id>-<slug>`, `title`, and a schema.org `_jobposting` with the location).
`<job url>/applications/new` returns the application form as server-rendered HTML, so it is
planned **before** the browser opens:

- built-ins `candidate[first_name|last_name|email|phone]` (required when the label says
  "Required"), the résumé upload (`forms--inputs--upload`, `…-required-value`), the cover
  letter, and consent boxes;
- an **Address** box some employers add (`candidate[location][query]`), answered with
  `current_location` only when it is required. It is an autocomplete: typed text alone is
  rejected ("Address can't be blank"), so a suggestion is picked, and the job is not sent
  when none matches or the match is in another country;
- questions: each `[data-question-mandatory]` block, with a hidden `question_id` and a
  `forms--inputs--<kind>` control: `text` (`[text]` / `[number]`), `boolean` (Yes/No),
  `choice` (radios, or checkboxes when multiple choice). Anything else is never guessed.

In the browser each question is found by its `question_id`, the résumé goes into the upload
component's file input, and only the **required** consent box is ticked ("contact me about
future jobs" and SMS consent are left alone). The hidden `verify_token` / `ctoken` fields
are set by the page's own script, as for any visitor.

**Verified live (dry run, Anyfin *Site Reliability Engineer*, 2026-11-21):** planned over
HTTP, filled, résumé uploaded, Submit found and not clicked. A long "Background check?"
question there showed a shared-rule bug: the text mentions "criminal record", so the
criminal-record rule answered **No**, but the question asks whether you *accept* the check.
That rule now answers only questions about having a record.

**Confirmation seen live** (Bluprintx, 2026-12-22): a real application with the Address box
was sent and the confirmation text appeared.

## Lever: listed for manual apply (hCaptcha)

Lever's apply pages load hCaptcha. In real use no automated Submit ever reached the
`/thanks` page: every one of 64 attempts up to 2026-12-22 ended `unconfirmed`, and each one
used up `max_applications`. A CAPTCHA is never solved or bypassed, so Lever jobs are found
and filtered as before, then listed under `manual[]` with the apply link.

- A Lever job already in the ledger is **skipped, not listed**. For a `pending` one, check
  your e-mail before applying by hand: the employer may have received it.
- `ATS_LEVER_AUTO_APPLY=1` turns form filling back on (the live smoke script sets it, to keep
  dry-running the form). Lever posts the form only once hCaptcha passes, so a job it holds
  back was not sent: it goes to `manual[]` and is not written to the ledger.

## Personio and BambooHR: discovery only (a bot check guards the form)

Both have public job feeds, so their matching jobs are found and filtered like any other
board, then listed under `manual[]` with the apply link and the reason:

- **Personio**: `https://<company>.jobs.personio.de/xml` (some boards use `.com`; both are
  tried). Only each `<position>`'s direct children are read, so a description heading such
  as "DEIN TEAM" is never taken for a job title. The hosted form is simple and
  server-rendered, but **Submit stays disabled until Cloudflare Turnstile issues a token**,
  which it doesn't do for an automated browser (checked live on Clark and 1KOMMA5°,
  2026-11-21).
- **BambooHR**: `https://<company>.bamboohr.com/careers/list` (JSON; an unknown company
  redirects to bamboohr.com). `/careers/<id>/detail` even describes the form, but it has a
  visible **reCAPTCHA "I'm not a robot" checkbox** next to Submit (checked live on Scribd).
  The form also has a honeypot field ("Please leave this field blank").

A CAPTCHA or bot check is **never solved or bypassed** by the automation, so such jobs
are left to you.

## SmartRecruiters: guest apply, planned in the browser

No account is needed. The Posting API lists jobs; each posting's `applyUrl` opens the
one-click apply page. That page sits behind DataDome: **headless browsers get "Access is
temporarily restricted", headed Chrome gets through** (the default, `ATS_HEADLESS=0`). A
blocked job is reported as `blocked` and not retried. When DataDome shows its interactive
check ("Verification Required", a slider in a `captcha-delivery.com` iframe), the job goes to
`manual[]` with its link: **the automation never solves or bypasses it**, and DataDome tends
to reject even a person's slide inside the automated browser. Apply in your own browser.
(`ATS_HUMAN_CHECK_WAIT` lets a headed run wait for a person, but expect it to fail once the IP
has been flagged.) Keep SmartRecruiters runs small: repeated automated visits get the IP
flagged. There is no public form-definition API
and the screening questions are rendered into the page, so the adapter plans in the browser
(`plans_in_browser`), as on Workday:

1. **Page 1.** The résumé goes into the *Resume* drop zone **first**: SmartRecruiters parses
   it and rewrites name / e-mail / phone, so the profile's values are typed after it. The
   city is an autocomplete: only a suggestion naming that city (and country, when the
   profile gives one) is picked, never "London, Ontario" for London, UK. The phone is typed as
   the full international number. LinkedIn / website, and the cover letter as the message to
   the hiring team. *Next*.
2. **Screening questions** (`/screening`, when the job has any). Each `sr-question-field-<type>`
   (TEXT, SELECT incl. multi-select, RADIO, CURRENCY, LANGUAGES, INFO) is read and answered with the
   shared rules. **Diversity questions** (age, gender, ethnicity, disability, first
   generation, veteran, …) only ever get the "prefer not to answer" option. A required
   question with no confident answer skips the job and is listed in `unanswered`; add it to
   `extra_answers`. A **CURRENCY** box ("current annual salary", in GBP) takes a bare number, so
   it is filled only from a saved answer stating that same currency and period (`current annual
   salary: 9,393 GBP per year`): nothing is converted, and the LLM is never asked.
   The required privacy-notice box is ticked; other boxes are left alone.
3. **Submit** unless dry-run (`prepared`, stopped before Submit). Counted only on the
   confirmation page.

Learned on a live posting (Wise): the `spl-*` web components have open shadow roots (Playwright
pierces them); option and radio text is the element's `label` **property**, not an
attribute; `spl-radio` / `spl-checkbox` are the controls themselves (role + `aria-checked`,
no inner `<input>`); select options live in the menu named by the input's `aria-controls`.
`tests/e2e/test_smartrecruiters_apply_browser.py` runs the flow, submit included, against a
local stand-in with those shapes. **A real submission hasn't been made yet**, so the
confirmation check (a `confirmation` / `success` path, or "Thank you for applying") is
verified only on the stand-in.

## Workday

Workday has the most employer boards of any ATS: about 1,300 distinct boards in the
SimplifyJobs listings alone. Its job list is public:

```
POST https://<tenant>.<wdN>.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs
{"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "..."}
```

`tools/ats_workday.py` uses it:

- **Search, not full listing.** It sends the run's keywords as `searchText`, at up to 100
  jobs per term, instead of paging through boards with thousands of jobs. Role shorthand is
  expanded first, as the title filter does (`swe` → "software engineer", …). Keywords are
  taken one alternative each per round, de-duplicated, up to 5 terms. A Workday job link
  searches its requisition id, and is cached per job, not as the whole board.
- **Throttling.** Workday rate-limits **across companies** with HTTP 429 and no
  `Retry-After` header. Pages are paced 1 s apart, and a 429 backs off (5, 10, 20, 40 s).
  In the browser the same refusal is a bot-check page ("Just a moment…"): the job waits
  up to 25 s for it to clear by itself, then fails with "refused the page for now".
  403, 404, 410 and 422 mean the board is disabled, unknown or closed, and are never
  waited on.
- **Applying needs an account per employer.** Workday has no guest apply: every
  employer (tenant, e.g. `3m.wd1`) has its own candidate account.
  - **Opt-in creation:** with **Create Workday accounts** (`create_workday_accounts`) on, a
    missing account is created with the run's `email` and a generated 20-character password.
    The e-mail and password are saved to **`data/workday_accounts.json`** *before* the form is
    sent, so the account can't be lost. The file is mode 0600 and under `data/`, which is
    git-ignored (a unit test checks this). **Never commit or push it.** If Workday asks to
    verify the e-mail, the job reports `account_unverified`; click the link, and the next
    run signs in and applies (nothing was sent, so it isn't written to the ledger). An e-mail that already has an account there fails with a pointer to store its
    password. This happens in a dry run too: creating the account is the one step a dry
    run doesn't hold back.
  - **Or create it yourself** on the employer's careers site with the run's `email`, then
    store its password:

  ```bash
  uv run python scripts/workday_password.py set 3m.wd1   # prompts; encrypted with APP_SECRET
  ```

  Passwords are looked up in this order: the env var `WORKDAY_PASSWORD_3M_WD1`, the
  encrypted settings store, `data/workday_accounts.json`, then (macOS) a Keychain item with
  service `agent-auto-system workday 3m.wd1` and the e-mail as account. Without opt-in
  creation, jobs at an employer with no stored password go to `manual[]` with their link and
  the reason. No résumé is needed for a
  run whose only matches are such jobs.
- **The questions are read after sign-in.** Workday shows them only inside the wizard, so
  the adapter plans in the browser (`plans_in_browser`), one step at a time: sign in, open
  the job (or **Continue Application** for a saved draft), then on each step read every
  visible `formField-*` (label, kind, options), answer it with the shared rules, and *Save
  and Continue*. Workday's own fields get defaults: Phone Device Type "Mobile"; Country
  and "How did you hear" come from the shared rules. Only a **required** terms /
  acknowledgement box is ticked, and demographic questions get the decline option.
- **Nothing is guessed.** A required question with no confident answer stops the job at
  that step (`skipped`, listed in `unanswered`). Workday keeps the draft, so add the answer
  to `extra_answers` and the next run resumes it. The résumé is uploaded only if the draft
  has none yet.
- **Saved default answers.** Standing answers to personal questions (address, "bonded",
  "academic ranking", salary…) can be kept in **`data/default_answers.txt`**, in the same
  `keyword: answer` lines as `extra_answers` (`#` starts a comment). Every ATS run applies
  them after its own `extra_answers`, so a run's own answer wins. The file is personal data
  under the git-ignored `data/` (override the path with `ATS_DEFAULT_ANSWERS_FILE`); tests
  never read it.
- **Locale specifics (Micron, Taiwan, 2026-11-21).** "Given / Family Name - Western Script"
  is the profile's name (the *Local Script* one is left alone). Next to the *Country Phone
  Code* widget, Phone Number takes the national number: "+886 963335868" is typed as
  "963335868", or Workday rejects it as an invalid format. A required *Upload a file*
  box counts as answered once the résumé is attached.
- **Dry run stops at Review.** Otherwise Submit counts only on Workday's confirmation; an
  unconfirmed submit is recorded `pending`, as on the other platforms.
- **Verified live on 3M** (2026-11-20): sign-in, resuming a draft, all steps, stopping at
  Review (dry run), and a **real submission**. Workday confirmed it; Candidate Home lists it
  *In Process*, and the job page then shows "You applied for this job" with no Apply button.
  On Review, Submit is the same footer button as *Save and Continue* (`pageFooterNextButton`)
  with the label "Submit", so the adapter clicks the footer button whose text is Submit.
  `tests/e2e/test_workday_apply_browser.py` covers the whole flow against a local stand-in
  built from the same hooks.

## Tailored résumé (`tailor_resume`)

Off by default. **Every apply type** can use it; which ones do is set in two places:

1. **Admin → Résumé tailoring**: one switch per automation, plus one per platform inside
   `ats_apply` (platform switches are on, so they follow the `ats_apply` one). Stored in the
   DB, used from the next run on, no restart (`settings_store.resume_tailor_on`).
2. **The run**: `tailor_resume` true / false wins over the switch; left out of the payload
   (an API call, an older scheduled job), the switch decides. For `ats_apply`,
   `tailor_platforms` ("ashby, workday") replaces the platform switches for that run.

| Site | What it gets |
|---|---|
| Greenhouse | the text, pasted ("Enter manually") |
| Ashby, Workable, Recruitee, Teamtailor, Lever | the PDF replaces the planned résumé upload, once every question has an answer |
| Workday, SmartRecruiters | the PDF, uploaded on the wizard's résumé page |
| LinkedIn Easy Apply | the PDF, uploaded at the résumé step. LinkedIn keeps uploads: the file name carries the job id (`…_Resume_ref<id>.pdf`) and the picker never sends one job's file to another |
| Seek / JobStreet | the PDF, uploaded at the documents step (same naming) |
| 104 | no upload exists, only résumés saved on the site: up to 5 of the most relevant checked bullets go below the 自我推薦信, never changing the letter, within its 2,000 characters |
| Tasker, Freelancer, proposal drafts | no résumé on the site: the text (without email or phone) is the proposal writer's extra facts |

On LinkedIn and Seek a **dry run** makes the PDF but does not upload it. Any failure — no
job description, a rewrite that fails the fact check, an upload the page never lists — uses
what the run would send without tailoring. `tools/job_resumes.py` holds the shared part.
The LinkedIn and Seek upload steps are tested on local stand-in pages only, not yet on the
live sites.

How the rewrite works: where a form lets the candidate paste the résumé as plain text —
today Greenhouse's **Enter manually** beside the upload (`resume_text`), in both
`greenhouse_apply` and `ats_apply` — the LLM (`ResumeTailorCrew`) rewrites the
résumé for that one job and the filler pastes it instead of uploading the
file. **Workday** takes a file, so the same checked text is printed to a
one-column PDF (`resume_tailor.tailored_pdf`, headless Chromium), read back to
make sure an ATS extracts the same words, and uploaded as
`<First>_<Last>_Resume.pdf` (kept under `data/tailored_resumes/pdf/`;
`applied[].resume_tailored` / `resume_file`). In a resumed draft the
tailored PDF replaces a file named like one in the résumé library (left by an
earlier run); any other attachment is kept.

**What the rewrite is for** — the three readers of a résumé, in one LLM call:

1. **ATS / HR screen** — a deterministic **keyword plan** (`resume_tailor.keyword_plan`)
   runs first: the JD's skill terms, product names, acronyms and two-word
   phrases, split into *supported* (the candidate's skill vocabulary states
   them: SKILLS sections, tech terms / names in bullets — never a degree or
   summary prose) and *unsupported*. The prompt must use every supported one
   in the JD's spelling, in SKILLS and in the bullets whose work involves it,
   and never write an unsupported one. Headline `"<role family> (<focus> /
   <focus>)"` — never a seniority (Staff / Principal) copied from the job title;
   a SUMMARY written for the job; SKILLS lists tools only.
2. **Interviewer** — every line must survive "tell me more": per role the 3–5
   most relevant bullets first, duplicate bullets merged (the templates repeat
   several), vague or unrelated ones dropped.
3. **STAR + numbers** — one line per bullet: action + what / tech + scale +
   measurable result. Numbers only from the sources, staying with the work they
   measure; a bullet without a metric may take the one another variant states
   for the same work. Years of experience only as stated, never worked out
   from the dates.

- **Sources of facts** = the picked variant + the other variants of the résumé
  library (`resume_path` folder). Nothing else — not the JD, not the
  `tailored/` hand-made copies.
- **Fact check** (`resume_tailor.accept`, hard — a failure never ships):
  empty or under 40 % of the original's length; came back unchanged; dropped
  the candidate's e-mail / name; dropped any year (a role); a number no source
  states (digit separators ignored); a **number moved onto different work**
  (`misattributed_metrics`: the bullet must share ≥ 25 % of its content words
  with a source line stating that number — 0 of 467 real tailored résumés
  flagged); a **term borrowed from the JD** that no source states — tech terms
  (`PyTorch`, `C++`), names the JD writes mid-sentence or in a list (`Redis`,
  `Go`), acronyms (`GCP`); a plural counts as stated (`VMs` ↔ `VM`), an
  acronym's expansion too (`ML` ↔ `Machine Learning`); Title Case JD headings
  and generic caps (US, IT, HR) never count; a **tool no source states** even
  when the JD never names it (`_unsourced_names`: one-word SKILLS items and
  tech terms in bullets, e.g. an invented `Prometheus`; `K8s` ↔ `Kubernetes`
  and `Postgres` ↔ `PostgreSQL` count as stated).
- **Quality review** (`resume_tailor.review`, soft): fewer than 80 % of the
  supported keywords used, fewer bullets with a number than the original, or
  duplicate bullets — the same wording, the same two numbers on overlapping
  work, or the same tools plus a shared number (one achievement borrowed from
  two résumé versions).
- **Employer boilerplate is cut from the posting first**
  (`resume_tailor.strip_boilerplate`): "About us", pay, benefits, interview
  process, locations and EEO sections, up to the next heading about the job.
  They were up to two thirds of a real posting, pushed requirements past the
  6,000-character cut, and filled the never-claim list with "Salary",
  "Seattle" and the company's own name. The plan also leaves out the hiring
  company, too-general words ("Services") and capitalised words the posting
  uses as ordinary ones ("Product"). `accept()` reads the posting, not these
  lists, so a shorter never-claim list loosens no fact check.
- **One corrective retry**, spent on whichever problem the first answer has:
  fact check failed → retry with the reason and the whole never-claim list
  (a second failure uploads the file); safe but generic → retry with the
  review's notes and keep the better of the two safe answers (`quality`).
  An LLM error is not retried.
- **Log** per job: ATS keywords covered, share of bullets with a number and
  JD focus (base → tailored), and the requirements left unclaimed.
- **Copies** of every accepted rewrite go to `data/tailored_resumes/`
  (`TAILORED_RESUME_DIR`), never overwritten (`_2`, `_3` …).
- **Fallback to the original behaviour — upload the file** — on every failure:
  no readable résumé text, no LLM, no job description, an LLM error, a rejected
  rewrite, or a live form whose paste box can't be revealed.
  `applied[].resume_tailored` tells which jobs got the pasted version; the
  pasted text is in that entry's `answers`.
- **Evaluate on your own résumé** (read-only; fetches public Greenhouse JDs,
  never applies): `uv run python scripts/resume_tailor_eval.py --resume
  ~/Desktop/job_cv_new --first … --last … --email … --jobs deliveroo/8243077,…`
  — prints keywords / metrics / duplicates base → tailored per job.
  `--cases <dir>` reads postings from JSON files instead (no network), with
  `--min-coverage`, `--allow-failures` and `--report` for CI.
- **CI** (`.github/workflows/resume-tailor.yml`, on PRs touching the tailor,
  weekly, and on demand): the offline tailor tests, then a live eval of the
  checked-in postings (`tests/fixtures/resume_tailor/jobs`, golden plans in
  `expected.json`) against the fictional library in
  `tests/fixtures/resume_library`. The live job needs `GEMINI_API_KEY` or
  `OPENAI_API_KEY` as a repository secret and skips green without one.
- **Tests**: unit `tests/unit/test_resume_tailor.py` (guard incl. the borrowed
  terms and stuffed keywords seen in real runs, keyword plan, review, the
  retry orchestration with a fake LLM); integration
  `tests/integration/test_resume_tailor_integration.py` (flow → crew → guard →
  retry; tasks.yaml placeholders == flow inputs, interpolated by the real
  Crew); browser e2e `tests/e2e/test_greenhouse_apply_browser.py` (the tailored
  text reaches a submitted form; every fallback submits the file). Live (real
  LLM, skipped without a key; Gemini 2.5 Flash + gpt-4o-mini) on a three-variant
  fixture library (`tests/fixtures/resume_library/`), asserting all of the
  above: `pytest tests/integration/test_resume_tailor_integration.py -m e2e`
  and `pytest tests/e2e/test_greenhouse_apply_browser.py -k live`.

## Résumé library (role variants)

`resume_path` may name a **folder** (or a comma-separated list of files) holding
role variants of the same résumé, e.g. `swe_template.pdf`, `ai_eng_template.pdf`,
`infra_eng_template.pdf` (`tools/resume_library.py`):

- **Role of each file** — from its file name tokens (`ai` / `ml` / `llm` / `fde` →
  ai; `infra` / `sre` / `devops` / `platform` / `cloud` → infra; `swe` / `sde` /
  `backend` / `fullstack` → swe), else from the text's headline.
- **Pick per job** — deterministic, no LLM: most role phrases in the job title wins
  ("Machine Learning Engineer" → ai, "Site Reliability Engineer" → infra), then the
  job description (Greenhouse); no signal ("Staff Engineer") → the swe variant.
  Logged as `📄 résumé for '<title>': <file> (title: …)`; `applied[].resume` names it.
- **File forms** (Lever, Ashby, Workable, Recruitee, Teamtailor, SmartRecruiters,
  Workday, Seek link-outs) upload the picked variant, or its tailored PDF with
  `tailor_resume` on.
- **Paste forms** with `tailor_resume` on rewrite the picked variant and receive the
  other variants as supplementary facts — the rewrite may borrow a bullet or skill
  from them. `accept()` checks numbers and JD skills against the union of the
  variants (still nothing none of them states), and the structure checks (length,
  years, name / e-mail) against the picked base.
- PDFs exported with one text run per word (Canva / Google Docs) are re-read in
  pypdf's layout mode, so the pasted text keeps its lines.

## CAPTCHA after Submit (human in the loop)

Some boards answer an automated browser's Submit click with a challenge. OpenAI's
Ashby board, for example, runs reCAPTCHA Enterprise, and the first real Ashby
submits (2026-12-14) ended "unconfirmed" with no confirmation e-mail. **A CAPTCHA is
never solved or bypassed by code.** Instead, after Submit:

- `ats_common.captcha_challenge(page)` looks for a challenge frame that is actually on
  screen (reCAPTCHA `bframe`, hCaptcha `frame=challenge`, Turnstile, DataDome).
  reCAPTCHA keeps its bframe parked off-screen and hidden on every form, so a parked
  frame doesn't count.
- In a headed run, the log asks the person at the screen to solve it: `⏸ … solve it in
  the browser window (waiting up to 180 s)`. The run then polls for the board's
  confirmation or e-mail-code page until it appears, until the challenge has been gone
  for 20 s with no confirmation, or until `ATS_CAPTCHA_WAIT_S` runs out (default 180;
  `0` = don't wait). A headless run doesn't wait, because nobody can see the window.
- An unsolved challenge adds "(reCAPTCHA challenge after Submit was not solved)" to the
  `unconfirmed` reason.
- Every `unconfirmed` submit (CAPTCHA or not) saves a full-page screenshot plus the
  page's visible text under `ATS_EVIDENCE_DIR` (default `data/screenshots/unconfirmed/`,
  git-ignored) and records the path in the entry's `evidence`.

This covers every adapter that uses `submit_and_confirm` (Ashby, Lever, Workable,
Recruitee, Teamtailor) and Greenhouse's own submit.

## Security code after Submit (human in the loop)

Some boards e-mail a one-time code after Submit and wait for it on the same page. In a
headed run the log says `⏸ … security code e-mailed — type it in the browser window and
submit (waiting up to 180 s)`: the page stays open, you type the code from your mailbox, and
the job counts as applied once the board's confirmation shows. The run never reads the
mailbox.

You can also send the code to the run, which types it and submits (Greenhouse's code boxes):

```bash
curl -X POST localhost:8000/api/runs/<run id>/security-code \\
  -H "Authorization: Bearer $AAS_API_TOKEN" -H "Content-Type: application/json" -d '{"code": "…"}'
```

The code stays in memory and is never logged. `409` means the run isn't waiting for one. If the
board refuses the code, the run says so and keeps waiting for another.

If no confirmation comes before `ATS_CODE_WAIT_S` runs out (default 180; `0` = don't wait),
the job ends `needs_verification`, as in a headless run, which doesn't wait. The run does
nothing else while it waits, so set `0` for unattended runs. This covers Greenhouse and every
adapter that passes `verify_texts` to `submit_and_confirm`.

## Unconfirmed submissions

If Submit is clicked but no confirmation appears, the employer **may still have
received the application**. Sending it again on a later run could duplicate it. So such
a job (`unconfirmed`, or `needs_verification` when the board e-mailed a code):

- is written to the ledger with `"status": "pending"`. Later runs skip it with
  "submitted on an earlier run but never confirmed", and **never resend it
  automatically**. Check your e-mail or the employer's portal, then delete the entry from
  the ledger if you want it retried;
- is **not** counted in `applied` or `submitted_count`; `unconfirmed_count` reports it;
- **does** use up `max_applications`, so an uncertain submission can't push a run past
  its cap.

A platform that asks for an e-mailed code **3 times in a row** is throttling: the run stops
applying there, goes on with the other platforms, and warns how many jobs were not tried.
Those are not in the ledger, so a run a few hours later picks them up.

Confirmation is matched on the platform's own route (a whole URL path segment such as
`thanks`, never a substring that a company slug could contain) or on its confirmation
text.

## Not verified live

Every adapter has been **dry-run against real boards** (Palantir on Lever, OpenAI on
Ashby, Hugging Face on Workable): the forms were opened and filled and the Submit button
was found. Ashby's **post-submit confirmation** has since been seen on
real applications; Lever's has **not** (hCaptcha holds the form back), nor has Workable's. The
markers (`/thanks`, the "Thank you for applying" and "Application submitted" texts) come
from the platforms' known flows and are covered by the hermetic e2e fixtures. A wrong
marker makes a real application show up as `unconfirmed`. It is still blocked from being
sent again (see above), so the cost is a manual check, not a duplicate.

## Finding boards by country

`scripts/ats_country_boards.py` is the Lever, Ashby, Workable and Workday counterpart of
`greenhouse_country_boards.py`. It uses the same country presets and engineering-title
filter.

```bash
uv run python scripts/ats_country_boards.py scan                  # all four platforms; data/ats_boards.json
uv run python scripts/ats_country_boards.py scan --platform workday   # paced: 2 workers, 2 s, searches "engineer"
uv run python scripts/ats_country_boards.py scan --platform workable --limit 50
uv run python scripts/ats_country_boards.py report taiwan uk      # data/ats_reports/<country>_<date>.md
uv run python scripts/ats_region_report.py europe                # one report for a whole region (europe / asia), no network
uv run python scripts/ats_region_report.py asia --create-issue   # body + comments when over GitHub's 65k limit
```

- **Where candidates come from:** the job-board-aggregator Lever and Ashby lists, plus
  every Lever, Ashby and Workable link in the SimplifyJobs and hiring-without-whiteboards
  repos (resolved by `ats_router`).
- **How each board is checked:** with the platform adapter's own `discover()`, the same
  code `ats_apply` runs.
- **Dead vs. throttled:** an HTTP 404 means the board is dead. Throttling pauses the scan
  and retries, so it never marks a board dead.
- **The report:** its `boards:` line uses `platform:token`, ready to paste into an
  `ats_apply` job.

## Env

```
ATS_RESUME_PATH=/abs/path/resume.pdf   # falls back to GREENHOUSE_RESUME_PATH
ATS_LEDGER=data/ats_applied.json
ATS_HEADLESS=0                         # headed real Chrome by default (captchas)
ATS_CAPTCHA_WAIT_S=180                 # wait for a human to solve a post-Submit CAPTCHA (0 = off)
ATS_CODE_WAIT_S=180                    # wait for a human to type an e-mailed security code (0 = off)
ATS_EVIDENCE_DIR=data/screenshots/unconfirmed  # screenshot + text of unconfirmed submits
ATS_LEVER_AUTO_APPLY=0                 # 1 = fill Lever forms instead of listing them (hCaptcha)
```

## Tests

| File | What |
|---|---|
| `tests/unit/test_ats_apply.py` | router, each adapter's discovery, form parsing and planning against **real captured responses** (`tests/fixtures/ats/`), the shared runner with fake adapters, and the flow |
| `tests/e2e/test_ats_apply_browser.py` | hermetic Chromium runs on locally served copies of each platform's **real form DOM** (`tests/e2e/ats_fixture/`), plus a full `run_ats_apply` funnel through Lever. Checks the exact values submitted |
| `tests/unit/test_ats_recruitee.py` / `tests/e2e/test_recruitee_apply_browser.py` | Recruitee routing, discovery and planning against a captured Channable offer; a Chromium run on a stand-in whose question ids differ from the API's, with a late Cookiebot banner |
| `tests/unit/test_ats_teamtailor.py` / `tests/e2e/test_teamtailor_apply_browser.py` | Teamtailor routing, the JSON Feed, form parsing and planning against a captured Anyfin form; a Chromium run on that real form DOM with a shim for its scripts |
| `tests/unit/test_ats_personio_bamboohr.py` | Personio / BambooHR routing and discovery against captured feeds (ottonova, Scribd), and the runner listing them as manual with the reason |
| `tests/unit/test_ats_sources.py` | each source against **real captured responses** (HN thread, Remote OK, Remotive, We Work Remotely RSS, with e-mail addresses scrubbed to `@example.com`), plus how source refs flow through the runner: filtering, de-duplication, leads-only runs |
| `scripts/ats_live_smoke.py` | **operational check, not pytest** (tests stay offline): a dry run against live Greenhouse, Lever, Ashby and Workable boards and every discovery source. Never submits. Exits 1 on API or form drift. A board or source whose every failure is a throttle / bot wall (HTTP 403 / 408 / 425 / 429 / 999, the canaries' transient statuses) is reported `blocked`, not `FAILED`, and doesn't fail the exit code unless `--strict` |

## Answering the questions that cost the most jobs

A job is skipped rather than sent with a guessed answer, and its questions are recorded in
`unanswered`. To answer the common ones once for every later run:

```bash
uv run python scripts/unanswered_questions.py report     # ranked: jobs missing only this question first
uv run python scripts/unanswered_questions.py template   # writes data/unanswered_questions.txt to fill in
uv run python scripts/unanswered_questions.py save       # adds filled-in lines to data/default_answers.txt
```

A saved answer applies to every question that contains its text, so questions under four
words ("Degree") are reported but left out of the form. `save` never replaces an answer
you already have. Both files are personal data: git-ignored and readable only by you.
