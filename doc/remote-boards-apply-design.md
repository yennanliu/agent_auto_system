# Remote Job Boards (Global): Design & Implementation Plan

**English** · [繁體中文](remote-boards-apply-design.zh-TW.md)

> **Status:** design, ready to implement. No code changes in this PR.
> **Parent doc:** [part-time-contract-remote-jobs.md](part-time-contract-remote-jobs.md),
> where this is the first step (§3.1 "Remote job boards", PRs 1–2 of its §7).
> **Goal:** find **remote, part-time and contract** jobs on the global remote boards, and
> auto-apply to as many as possible **through the existing `ats_apply` funnel**.

---

## 1. Why start here

- **Easy to read.** Every board in scope has a free public JSON API with no key and no login.
- **Little new code.** `ats_apply` already has a discovery-source plug-in point
  (`tools/ats_sources.py`) and the adapters that apply. A new board is one function.
- **Covers all three job types.** These boards label each job full-time, part-time,
  contract or freelance, so the part-time / contract filter comes almost for free.
- **Global.** Not tied to one country, unlike 104, Seek or JobStreet.

---

## 2. What the boards actually return (checked live, 2026-12-11)

| Board | Endpoint | Paging | Job type field (values seen) | Where-can-hire field | Apply link |
|---|---|---|---|---|---|
| **Himalayas** *(new)* | `GET himalayas.app/jobs/api/search?q=…&employment_type=…&worldwide=…` | `page=` (20 / page) | `employmentType`: `Full Time`, `Part Time`, `Contractor`, `Temporary`, `Intern`, `Volunteer`, `Other` | `locationRestrictions` (countries), `timezoneRestrictions` (UTC offsets) | Back to Himalayas only. Job pages answer **403** to scripts |
| **Jobicy** *(new)* | `GET jobicy.com/api/jobs?count=…&tag=…&geo=…` (`/api/v2/remote-jobs` is now "legacy") | `nextCursor` | `jobType` / `jobTypeSlugs`: `full-time`, `part-time`, `contract`, `freelance`, `internship` | `jobGeo` (`UK`, `Anywhere`, …) | Back to Jobicy |
| **Arbeitnow** *(new)* | `GET arbeitnow.com/api/job-board-api?page=…` | `page=` (300 / page, refreshed hourly) | `job_types`: free text in EN / DE / FR (see §4.2) | `remote` (true / false), `location` | Back to Arbeitnow. **~2 %** of descriptions name an ATS |
| **Working Nomads** *(new, later)* | `GET workingnomads.com/api/exposed_jobs/` | none (≈40 latest) | none | `location` (free text) | `/job/go/<id>` **302-redirects to the employer**: 0 of 40 were an ATS, most were staffing agencies |
| **Remotive** *(existing)* | `GET remotive.com/api/remote-jobs?search=…` | none | `job_type`: `full_time`, `part_time`, `contract`, `freelance`, … (**not used today**) | `candidate_required_location` (`Worldwide`, …) | Back to Remotive |
| **Remote OK** *(existing)* | `GET remoteok.com/api` | none | none (no type tags seen) | `location` | `apply_url` back to Remote OK |

**What this means:** the remote boards are good at **finding** jobs and **labelling their
type**, but they almost never give the employer's application link. Today all of those jobs
end up as `manual[]` leads. §5 adds a way to resolve the employer, so many of them become
auto-apply candidates.

**Terms the boards set** (from their API responses):

- link back to the listing and name the board as the source (all boards);
- don't repost the jobs to other job sites (Remotive, Himalayas);
- Jobicy: application buttons should point to the original job URL;
- Arbeitnow: a free API, "please do not abuse"; commercial use needs a paid agreement.

We only use the listings to apply for one user, never to republish them. Every manual lead
keeps `source_url` pointing at the board.

---

## 3. Scope

**In:**

1. New discovery sources `himalayas`, `jobicy`, `arbeitnow` (then `workingnomads`).
2. A normalised **job type** and **remote scope** on every source listing.
3. Two new `ats_apply` filters: `employment_types` and `remote_scope`.
4. An **employer resolver**: turn a board listing into the same job on the employer's ATS.

**Out (later steps of the parent doc):** LinkedIn `f_JT`, Seek work-type, the Upwork
proposal flow, contract-specific screening answers, drafting e-mail applications.

**No new job type.** Everything lands in `ats_apply`, which is already
`side_effects="external"` with `safe_overrides={"dry_run": True, …}`, so MCP / token runs
stay dry-run only.

---

## 4. Design

### 4.1 Where it fits

```
ats_apply payload: sources="himalayas, jobicy, remotive"  employment_types="contract, part_time"
                   remote_scope="worldwide, asia"          keywords / location (unchanged)
        │
        ▼
ats_sources.collect()                               ← existing
  ├─ himalayas_source / jobicy_source / arbeitnow_source / remotive_source / …
  │     └─ parse → Listing{title, company, company_slug, location, url, html,
  │                        apply_url, employment_types[], remote_scope[]}
  ├─ _board_jobs(): keyword + location match        ← existing
  │                + employment_types + remote_scope   ← NEW (§4.3)
  │                + route ATS links in the text     ← existing
  └─ resolve_employers(manual leads)                ← NEW (§5)
        ├─ hit  → BoardRef(platform, token, job_id) → refs   (auto-apply)
        └─ miss → stays in manual[] (with type + scope)
        │
        ▼
ats_apply_tool._discover() → adapters → plan → fill → submit (dry_run by default)   ← existing
```

### 4.2 The normalised job type

One set of values, defined in `ats_common.py` next to `ROLE_ALIASES`:

```
full_time | part_time | contract | freelance | internship | temporary | other
```

| Board value (as seen live) | → |
|---|---|
| Himalayas `Full Time` · Jobicy `full-time` · Remotive `full_time` · Arbeitnow `Full Time`, `Full-time`, `fulltime permanent`, `Perm - Full-time`, `Employee / Full-Time`, `Unbefristeter arbeitsvertrag`, `Cdi - …` | `full_time` |
| Himalayas `Part Time` · Jobicy `part-time` · Remotive `part_time` · Arbeitnow `Part Time`, `parttime permanent`, `parttime fixed term`, `Werkstudent`, `working student` | `part_time` |
| Himalayas `Contractor` · Jobicy `contract` · Remotive `contract` · Arbeitnow `Contract`, `fulltime fixed term`, `parttime fixed term` | `contract` |
| Jobicy `freelance` · Remotive `freelance` · Arbeitnow `freelance`, `Selbstständiger / freelancer` | `freelance` |
| Himalayas `Intern` · Jobicy `internship` · Arbeitnow `internship`, `Intern`, `apprenticeship` | `internship` |
| Himalayas `Temporary` | `temporary` |
| Arbeitnow seniority-only labels (`Entry`, `Experienced`, `berufserfahren`, `Mid`, `Manager`, `teamleitung`, `Student college`) | ignored (not a type) |

Rules:

- A listing can have **several** types (Arbeitnow `parttime fixed term` = part-time and contract).
- **Title words add a type** when the board has none or gets it wrong: `Contract`,
  `Contractor`, `Freelance`, `Part-time`, `Part Time`, `Internship` in the title. (Remotive
  labelled "Inside Sales Contractor" `full_time`.)
- **No type known** (Remote OK, Working Nomads, some Arbeitnow): `employment_types=[]`,
  shown as `unknown`.

### 4.3 The two new filters

New `ats_apply` payload fields (declared as `Field`s in `spec.py`, so the generic form shows
them with no UI code):

| Field | Example | Meaning |
|---|---|---|
| `employment_types` | `contract, part_time` | Keep a listing if **any** of its types is in the list. Blank = any type. |
| `remote_scope` | `worldwide, asia, taiwan` | Keep a listing if it can hire there (see below). **Default blank = don't check**; the example is only a placeholder. |
| `include_unknown_type` | checkbox, default **on** | Keep listings whose type is unknown. Off = drop them. |

**Remote scope check.** A listing's scope comes from Himalayas `locationRestrictions`,
Jobicy `jobGeo`, Remotive `candidate_required_location`, and Remote OK / Arbeitnow / Working
Nomads `location`. It matches when:

- the scope is empty or says `Worldwide`, `Anywhere` or `Global` (always a match), **or**
- any `remote_scope` entry is a substring of it, after aliases: `asia` matches `APAC`,
  `Asia-Pacific`; `europe` matches `EU`, `EMEA`; `americas` matches `LATAM`, `North America`.

The filters run **inside `_board_jobs()`**, so every existing source gets them too. They
apply to **source listings only**. A board or job URL the user pastes is not filtered by
type (ATS-side job types are a later step).

> **Fix needed along the way.** `_board_jobs()` matches with `j["location"] or "remote"`, so
> a listing with an empty location counts as "remote". Arbeitnow has many **onsite** jobs
> with an empty location (287 of 300 had `remote: false`). The Arbeitnow parser must set the
> location itself: `"Remote"` only when `remote` is true, otherwise the real location or
> `"Germany"`.

### 4.4 The new sources

Each one is about 30 lines plus its parser, registered in `SOURCES` and `_ALIASES`.

| Source | Requests per run | Search |
|---|---|---|
| `himalayas` | ≤ 5 keywords × ≤ 2 pages (20 each). With exactly one `employment_types` value, it's sent as `employment_type=` | `q=<keyword>`. Blank keywords → one unfiltered page |
| `jobicy` | ≤ 5 keywords, `count=50` each | `tag=<keyword>` (`geo=` when `remote_scope` names one region) |
| `arbeitnow` | pages 1–2 (≤ 600 listings), no search parameter | Local keyword match only |
| `workingnomads` *(PR 4)* | 1 request | Local match. A matched listing's `/job/go/` redirect is read (no follow) to get the employer URL, which then goes through `detect_ats` |

All follow the existing patterns: a failing source becomes a warning, never an error; a
small fixed request budget; manual leads link back to the board.

### 4.5 Result changes

- `manual[]` entries gain `employment_types`, `remote_scope` and, when resolved,
  `resolved: "greenhouse:6sense"`.
- New counters: `filtered_by_type`, `filtered_by_scope`, `resolved_count`.
- `summary` gets one more clause, e.g. "… 12 of 40 board leads matched on the employer's ATS".

---

## 5. The employer resolver

**Problem:** remote boards don't give the employer's apply link, so their jobs can't be
auto-applied today.

**Idea:** most employers post the same job on a public ATS board under their own name. Find
that board and check it really has **this** job.

### 5.1 Steps (per manual lead, after filtering)

1. **Candidate tokens** from the company: the board's `companySlug` (Himalayas, Jobicy),
   else the name lower-cased with non-alphanumerics dropped (`Grafana Labs` → `grafanalabs`).
2. **Local cache first:** look the token up in the board caches the scan scripts already
   write (`data/ats_boards.json`, `data/greenhouse_boards.json`). No network.
3. **Live probe** if it's not cached: call the existing adapter's `discover()` for that
   token on **Greenhouse, Lever, Ashby, Workable, Recruitee and Teamtailor**, in that order,
   stopping at the first board found. Each one already raises on **404 = no board**, and a
   connection error (an unknown `<token>.recruitee.com` / `.teamtailor.com` subdomain) also
   counts as a miss. No new HTTP code: these are the same read-only calls `ats_apply` makes.
4. **Corroborate:** accept the board only if it lists a job whose **normalised title equals**
   the listing's title. Then emit a **job-scoped** `BoardRef(platform, token, job_id)`.
   Otherwise the lead stays manual.
5. The ref joins `refs` as `sourced`, so it still goes through the keyword and location
   filters, the already-applied ledger and the "skip rather than guess" answer rules.

### 5.2 Why the title check is required

A token alone can name a **different company** with the same name. This is the same failure
`email_collect` guards against: Maps answers an unknown company with whatever was nearest. A
token match without the same job title is **never** applied to. This rule must stay.

### 5.3 Measured hit rate (live, 2026-12-11)

| Step | Result |
|---|---|
| Local caches only (Greenhouse + Workday), exact name, 262 companies from 5 boards | 47 matched a cached board (**18 %**) |
| Live probe on Greenhouse / Lever / Ashby, 45 companies | 13 had a board (**29 %**) |
| … and that board listed the **same title** | **11 of 45 (24 %)** |

So about **one in four remote-board leads becomes an auto-apply candidate**. Today that
number is about zero.

### 5.4 Budgets and caching

- At most **30 companies probed per run** (≤ 180 GETs over 6 platforms), 0.3 s apart, stopping early on
  429 / 403 (that's a throttle, not drift).
- Results are kept in a small **resolver cache** (`data/ats_resolver.json`, git-ignored):
  hits for 7 days, misses for 30 days. A later run never re-probes a known miss.
- Kill switch: payload field `resolve_employers` (checkbox, default on) and env
  `ATS_RESOLVER_ENABLED=0`.
- Later, if needed: SmartRecruiters / Workday (their tokens rarely match a company name),
  and name variants (`-inc`, `hq`, `labs`).

---

## 6. Safety

| Concern | How it's handled |
|---|---|
| Accidental real submits | No change: `ats_apply` stays `external`, `dry_run=True` by default, and MCP / tokens are forced to dry run |
| Wrong employer | The title check in §5.2. A resolved job is also still subject to all the ATS answer rules |
| Board terms | Read-only API use, small budgets, link back in every lead, never republished |
| Spamming employers | Existing ledger + `max_applications` / `max_per_board` caps apply unchanged |
| Throttling | 403 / 429 stop that source or the resolver for this run, with a warning |

---

## 7. Testing

- **Fixtures:** trimmed **real** responses under `tests/fixtures/ats/` (`himalayas_search.json`,
  `jobicy_jobs.json`, `arbeitnow_page1.json`, `workingnomads.json`), with e-mail addresses
  rewritten to `@example.com`, the same as the existing ones.
- **Unit (`tests/unit/test_ats_sources.py`):** each parser; the type mapping table (every
  value in §4.2); title-word inference; the remote-scope matcher and its aliases; the
  Arbeitnow onsite / empty-location case; source request budgets.
- **Resolver (`tests/unit/test_ats_resolver.py`, new):** cache hit, live hit with the same
  title → job ref, live hit with no matching title → stays manual, 404 on all platforms →
  cached miss, 429 → stops probing, `ATS_RESOLVER_ENABLED=0`.
- **End to end with a fake client:** a Himalayas contract listing → resolved to a Lever job →
  appears in `ats_apply` candidates; a full-time one is filtered out by `employment_types`.
- **Live:** `scripts/ats_live_smoke.py` gets a `--sources himalayas,jobicy` dry-run case
  (never submits).
- **Canary (decided: keep it simple).** No new canary code in this series. The existing
  `ats_apply` canary (Lever apply form) stays as it is. A changed board API shows up as
  (a) a `"<source>: source unavailable"` warning in the run result, (b) a failing fixture
  test when the parser is updated, and (c) the `--sources` case in `ats_live_smoke.py`.
  Revisit only if a source breaks silently, i.e. returns 0 jobs with no error.

---

## 8. Implementation plan

PR titles follow the series format: `remote boards - part <n> - <summary>`.

| PR | Contents | Done when |
|---|---|---|
| **1. Sources** | `himalayas_source`, `jobicy_source`, `arbeitnow_source` (+ aliases, fixtures, tests); `Listing` gains `employment_types` and `remote_scope` (parsed, not yet filtered); Arbeitnow location fix; `sources` help text + `doc/ats_apply.md` updated | A dry run with `sources=himalayas,jobicy,arbeitnow` returns manual leads with types and scopes; all tests pass |
| **2. Filters** | Type mapping + title inference in `ats_common`; `employment_types`, `remote_scope`, `include_unknown_type` fields; filters in `_board_jobs()` (so Remotive / Remote OK / WWR / HN get them too); Remotive `job_type` used; new counters | `employment_types=contract` keeps only contract-labelled listings from every source |
| **3. Employer resolver** | `tools/ats_resolver.py`: cache → probe → title check → job `BoardRef`; `resolve_employers` field + env kill switch; `data/ats_resolver.json` (git-ignored); `resolved_count` | On a live dry run, ≥ 15 % of filtered leads become candidates, and none resolves without an exact title match |
| **4. Working Nomads + polish** | `workingnomads_source` with redirect reading; live-smoke case; region aliases tuned on real data; doc updates (EN + zh-TW) | Source works and is documented; smoke test green |

PRs 1 and 2 can be merged together if review prefers. PR 3 is independent of PR 2.

---

## 9. Decisions (2026-12-11)

| # | Question | Decision |
|---|---|---|
| 1 | `include_unknown_type` default | **On.** Listings with no known type are kept and shown as `unknown`. |
| 2 | Resolver platforms in PR 3 | **Greenhouse, Lever, Ashby, Workable, Recruitee, Teamtailor**, all through the existing adapters' `discover()` (§5.1). |
| 3 | Default `remote_scope` | **Keep it easy to build:** default **blank** (no check). The matcher is a substring match plus one small built-in alias table (§4.3: `worldwide`/`anywhere`/`global` always match; `asia`↔`APAC`; `europe`↔`EU`/`EMEA`; `americas`↔`LATAM`/`North America`). No per-country presets. The form placeholder shows `worldwide, asia, taiwan`. |
| 4 | Canary | **No new canary code** (§7). Rely on source warnings, fixture tests and the live smoke case. |

---

## 10. Implementation status (2026-12-11)

| Part | PR | Status |
|---|---|---|
| 1. Sources: Himalayas, Jobicy, Arbeitnow | #167 | Merged |
| 2. Job-type + remote-scope filters | #168 | Merged |
| 3. Employer resolver | #169 | Merged |
| 4. Working Nomads | #170 | Merged |

All four were merged into `main` on 2026-12-11, in order. Each has unit tests and an
end-to-end integration test (`tests/integration/test_remote_boards.py`: the real executor
and flow, with only the network faked).

**What changed from the design, and why** (all found while testing against the live APIs):

| Topic | Design | Built |
|---|---|---|
| Jobicy endpoint | `/api/v2/remote-jobs` | `/api/jobs`: the v2 endpoint now answers with a "legacy, please migrate" notice |
| Type filter on the server | Himalayas only, one type | Himalayas (`employment_type=`, comma-separated) **and** Jobicy (`type=`, one request per type). Jobicy answers `freelance` / `temporary` with HTTP 400, so those get one unfiltered request that is filtered locally. Live: Himalayas contract / part-time leads went from 19 to 75, Jobicy from 5 to 34 |
| Leads | `employment_types` | Both the board's own labels (`job_types`, verbatim) and the canonical `employment_types` (`[]` = unknown). Seek / JobStreet `workTypes` and HN post headers are typed too |
| Resolver budget | 30 companies, 180 lookups | 30 companies, **120 lookups** (≈ 2 min worst case), companies with the most leads first |
| Resolver probing | all tokens × 6 platforms | Both spellings on Greenhouse / Lever / Ashby, compact only on Workable / Recruitee / Teamtailor (9 lookups for a miss, not 12) |
| Throttling | stop probing for the run | Skip **that platform** for the rest of the run. **Workable throttled (HTTP 429) in every live run**, and stopping everything resolved nothing. A miss is cached with the platforms it couldn't ask (`unasked`), and the next run asks only those |
| Working Nomads | read the redirect | Read for up to 20 matching listings. A non-ATS employer page becomes the lead's `url` |
| Tests | resolver on | The resolver is **off in tests** (`tests/conftest.py`), so no test probes the network or writes `data/` |

**Measured live:**

- **Resolver:** 142 leads from 114 companies (Himalayas + Jobicy + Remotive + Remote OK, software keywords). Run 1 resolved **21 (15 %)**; run 2, reusing the cache, **29 (20 %)**. Most boards found are Greenhouse (Canonical alone resolved 7 leads).
- **Remote contract / part-time jobs are mostly limited to one country** (usually the US), so `remote_scope` narrows results a lot.
- **Working Nomads:** its redirects led to staffing agencies, not ATS boards (0 of 40).

**Bug found and fixed along the way (#168):** `ats_common.py` already had a module-level
`_ANYWHERE` (the answer rules' region pattern, which includes `apac|asia`) further down the
file. It replaced the scope matcher's own, so Asia / APAC listings matched every
`remote_scope`. Renamed to `_SCOPE_ANYWHERE`, with regression cases from live scope strings.

**Fixed in code review before merging** (CodeRabbit, coldtea-pr-lens and a Claude Code review):

| Part | Problem | Fix |
|---|---|---|
| 1 | Himalayas stopped paging when a full page had one job without a URL | Decide on the raw page length |
| 1 | Some Arbeitnow descriptions are entity-encoded (`&lt;a href=…&gt;`), so their apply links were missed | Decode them before reading links |
| 2 | A bare `Remote` location became `remote_scope=["Remote"]`, so every `remote_scope` filter dropped it | Bare remote words count as "not stated" |
| 2 | `freelance` on Himalayas returned nothing: it was sent as `Contractor`, which the local filter then rejected | A type the board can't name means an unfiltered request, filtered locally |
| 2 | Onsite HN posts and Seek / JobStreet jobs passed the scope filter | HN headers that say onsite / hybrid (and never remote) are onsite; Seek jobs are onsite unless they say remote / work from home |
| 2 | A remote Arbeitnow job's office city became its hire scope | The city stays in the location text only |
| 3 | A resolved lead whose ATS job wasn't picked (listing failed, location filtered) vanished from the result | It goes back to `manual[]` with the reason |
| 3 | A malformed cache entry (`"at": null`) failed the run; two runs in one process could clobber the cache file | Caught as a warning; temp file named per thread |
| 3 | No log while probing, so Abort waited for the whole budget | One log line per company looked up |
| 4 | Roles behind one employer page (a staffing agency) collapsed into one lead | Dedup on link + title |
| 4 | A redirect to a whole ATS board queued every matching job on it | Only a redirect to one ATS job is applied to |

**Live check after merging (2026-12-11, dry run, nothing submitted):**

- `scripts/ats_live_smoke.py`: all four new sources are OK (Himalayas 40 leads, Jobicy 18, Arbeitnow 100, Working Nomads 11). Greenhouse, Lever and Ashby forms were prepared. The three failures were already there before this work: Workable answered HTTP 429 (also the cause of the HN failure, whose jobs are on Workable), and JobStreet SG answered HTTP 403 (bot wall).
- **Resolver, end to end with a real browser** (Himalayas + Jobicy + Remotive + Remote OK, software keywords, `max_applications=3`):
  - **192** board leads, of which **27** (14 %) were found on the employer's own ATS: Greenhouse (Canonical, Affirm, GitLab, Twilio, PubNub, Cloudbeds), Lever (Xsolla), Ashby (Fin) and Recruitee (Kodland). It took 120 lookups in about 2 minutes, and Workable was skipped after HTTP 429.
  - All 27 went through the normal funnel. **2 applications were prepared in a real browser** (both on Ashby, at Fin) and **none were submitted**.
  - The other 25 were skipped. Most had required questions the answer rules can't answer, which is the "skip rather than guess" policy. One was already in the Greenhouse ledger.
  - **Conclusion:** the resolver works. What limits automatic applications now is answer coverage, not discovery.

