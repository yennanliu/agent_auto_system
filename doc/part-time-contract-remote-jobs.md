# Part-time, Contract & Remote Jobs — Worldwide Sites and an Automation Plan

**English** · [繁體中文](part-time-contract-remote-jobs.zh-TW.md)

> **Status:** proposal / research doc. No code changes yet.
> **Scope:** where to find **part-time**, **contract / freelance** and **remote** work
> **worldwide** (not only Taiwan), and how to automate applying by **reusing what this repo
> already has**.

---

## 1. TL;DR

- These jobs live in **four kinds of places**: remote job boards, freelance marketplaces,
  vetted talent networks, and general job boards with a job-type filter. Regional boards
  sit on top of those.
- **You apply in one of four ways**, and the repo already automates each of them somewhere:

  | Apply channel | Already in the repo |
  |---|---|
  | **ATS form** (Greenhouse, Lever, Ashby, Workable…) | `ats_apply`, `greenhouse_apply` |
  | **Platform "quick apply"** (one-click on the board itself) | `linkedin_apply`, `seek_apply`, `tw104_apply` |
  | **Proposal / bid** (freelance marketplaces) | `freelancer_bids`, `tasker_apply` |
  | **E-mail or manual** | `manual[]` leads in `ats_apply`, `email_sender` |

- So most of the work is **new discovery sources plus one shared filter**, not new apply
  engines:
  1. add an **`employment_type` filter** (`full_time` / `part_time` / `contract` /
     `freelance` / `internship`) shared by every funnel;
  2. add **API-friendly remote boards** as `ats_apply` sources (Himalayas, Jobicy,
     Arbeitnow, Working Nomads) and read the job type Remotive already returns;
  3. switch on the **job-type filters the existing platforms already have** (LinkedIn,
     Seek / JobStreet; 104 already supports `part_time`);
  4. generalise `freelancer_bids` into a **proposal family** and add **Upwork** as the second
     marketplace, through its official API.

---

## 2. Terms

| Term | Meaning here |
|---|---|
| **Part-time** | An employee role with fewer hours (often 10–30 h/week). |
| **Contract** | A fixed-term role, often through an agency or paid by the hour or day (B2B / contractor / "freelance contract"). |
| **Freelance / gig** | Project-based work found on a marketplace, won with a proposal or bid. |
| **Remote** | Can be done from somewhere else. **Always check where the employer can hire**: many "remote" jobs are "remote within the US / EU / a time zone". |

> For a candidate based outside the employer's country (e.g. in Taiwan), the
> useful remote filter is **"worldwide" / "APAC" / "anywhere"**, or **contractor** roles,
> where the employer pays a foreign contractor instead of employing them. Platforms like
> Deel and Remote.com make that common.

---

## 3. Site catalogue (worldwide)

Legend for **Access** (how a program can read the listings):

- 🟢 **API / RSS**: a public, documented feed. Easiest and safest.
- 🟡 **HTML**: public pages, no login, may need a browser.
- 🔴 **Login / closed**: you need an account, the site has a bot wall, or the terms forbid automation.

**Fit** = how well it suits automation in this repo: **A** (do it next), **B** (possible later), **C** (manual only).

### 3.1 Remote job boards (global)

| Site | Types | Access | How you apply | Fit | Notes |
|---|---|---|---|---|---|
| [Remote OK](https://remoteok.com) | FT, contract, PT | 🟢 JSON API | Link to the employer (often an ATS) | **A ✅ in repo** | `ats_apply` source `remoteok` |
| [Remotive](https://remotive.com) | FT, contract, PT, freelance | 🟢 JSON API | Link to the employer | **A ✅ in repo** | `job_type` field is returned but **not used yet** |
| [We Work Remotely](https://weworkremotely.com) | FT, contract | 🟢 RSS | Board account + Cloudflare | **A ✅ in repo** | Listings come back as manual leads |
| [Himalayas](https://himalayas.app) | FT, PT, contract | 🟢 Free JSON API, no key | Link to the employer | **A** | `/jobs/api` and `/jobs/api/search`. Asks you not to repost its jobs to other job sites |
| [Jobicy](https://jobicy.com) | FT, PT, contract, freelance | 🟢 JSON API + RSS | Link to the employer | **A** | `GET /api/v2/remote-jobs`, with `geo`, `industry`, `tag` and a job-type filter |
| [Arbeitnow](https://www.arbeitnow.com) | FT, PT, freelance (EU-heavy) | 🟢 Free JSON API | Link to the employer (often an ATS) | **A** | `/api/job-board-api`. Has `remote` and `visa_sponsorship` flags. Asks for a link back |
| [Working Nomads](https://www.workingnomads.com) | FT, contract | 🟢 JSON feed | Link to the employer | **B** | Check the feed's terms before using it |
| [Remote.co](https://remote.co) | FT, PT, freelance | 🟡 HTML | Link to the employer | B | |
| [JustRemote](https://justremote.co) | FT, contract | 🟡 HTML | Link to the employer | B | |
| [NoDesk](https://nodesk.co) · [Jobspresso](https://jobspresso.co) · [Dynamite Jobs](https://dynamitejobs.com) | FT, PT, contract | 🟡 HTML | Link to the employer | B | Smaller boards |
| [4 Day Week](https://4dayweek.io) | FT, PT | 🟡 HTML | Link to the employer | B | Reduced-hours roles |
| [EU Remote Jobs](https://euremotejobs.com) · [Landing.jobs](https://landing.jobs) | FT, contract (EU) | 🟡 HTML | Link to the employer / on the site | B | |
| [FlexJobs](https://www.flexjobs.com) | PT, contract, remote | 🔴 Paid membership | Link to the employer | C | Hand-checked listings, but behind a paywall |

### 3.2 Freelance / project marketplaces (proposal or bid)

| Site | Region | Access | How you apply | Fit | Notes |
|---|---|---|---|---|---|
| [Freelancer.com](https://www.freelancer.com) | Global | 🟢 Official API | Bid + proposal | **A ✅ in repo** | `freelancer_bids` (drafts by default, `submit_bids` to place them) |
| [Upwork](https://www.upwork.com) | Global | 🟢 Official GraphQL API (OAuth, approved key) | Proposal (costs "Connects") | **A** | `marketplaceJobPostingsSearch` for search. Check that proposal-write scopes are granted before planning auto-submit |
| [Guru](https://www.guru.com) | Global | 🟡 HTML | Quote / bid | B | |
| [PeoplePerHour](https://www.peopleperhour.com) | UK / EU | 🟡 HTML | Proposal | B | |
| [Truelancer](https://www.truelancer.com) | India / global | 🟡 HTML | Proposal | B | |
| [Workana](https://www.workana.com) | Latin America | 🟡 HTML | Proposal | B | Spanish / Portuguese |
| [Malt](https://www.malt.com) | France, Germany, Spain, NL, BE | 🔴 Clients contact you | Profile only | C | You don't apply; you keep a good profile |
| [Fiverr](https://www.fiverr.com) | Global | 🔴 Sellers list "gigs" | Buyers come to you | C | Not an apply flow |
| [Contra](https://contra.com) | Global | 🔴 Login | Profile + proposal | C | |
| [Lancers](https://www.lancers.jp) · [CrowdWorks](https://crowdworks.jp) | Japan | 🟡 / 🔴 Login | Proposal (Japanese) | B | Large Japanese freelance markets |
| [Wishket](https://www.wishket.com) | Korea | 🔴 Login | Proposal (Korean) | C | |
| [Proginn 程序员客栈](https://www.proginn.com) · [Zhubajie 猪八戒](https://www.zbj.com) | China | 🔴 Login | Proposal (Chinese) | C | Payment and ID checks are China-specific |
| [Tasker 出任務](https://www.tasker.com.tw) | Taiwan | 🔴 Login (session) | Proposal | **A ✅ in repo** | `tasker_apply` |
| [Airtasker](https://www.airtasker.com) | Australia, UK | 🔴 Login | Offer on a task | C | Mostly local, in-person tasks |

### 3.3 Vetted talent networks (apply once, then get matched)

You pass **one** screening and they send you contracts. **Automation doesn't help much
here.** It's a one-time profile and interview, but worth listing.

| Site | Typical work | Notes |
|---|---|---|
| [Toptal](https://www.toptal.com) | Senior contract dev / design / finance | Strict screening, hourly contracts |
| [Arc.dev](https://arc.dev) | Remote dev, FT + contract | Also has an open job board |
| [Turing](https://www.turing.com) | Remote dev contracts with US companies | Includes AI-training contracts |
| [Andela](https://andela.com) | Remote dev (Africa, LatAm, global) | |
| [Lemon.io](https://lemon.io) · [Gun.io](https://gun.io) · [Braintrust](https://www.usebraintrust.com) | Dev contracts | |
| [Codementor](https://www.codementor.io) | Short paid help / mentoring | Fits part-time well |
| AI data / evaluation work ([Outlier](https://outlier.ai), [DataAnnotation](https://www.dataannotation.tech), [Mercor](https://mercor.com)) | Part-time remote AI training / eval | Flexible hours. Check the pay and terms per country |

### 3.4 General job boards with a job-type filter

These cover **every** country and job type. Part-time, contract and remote are filters on
the search.

| Site | Region | Filter | Access | Fit | Notes |
|---|---|---|---|---|---|
| [LinkedIn Jobs](https://www.linkedin.com/jobs) | Global | `f_JT` (F/P/C/T/I…), `f_WT=2` remote | 🔴 Login (session) | **A ✅ in repo** | `job_types` done — enforced per posting, since the search UI drops `f_JT`/`f_WT` (§6.3) |
| [Indeed](https://www.indeed.com) | 60+ countries | `jt=parttime/contract`, remote | 🔴 Bot wall (Cloudflare) | C | Terms prohibit automated access and applying: see the [evaluation (zh-TW)](indeed-automation-evaluation.zh-TW.md) |
| [Glassdoor](https://www.glassdoor.com) | Global | Job type, remote | 🔴 Login wall | C | |
| [Wellfound (AngelList)](https://wellfound.com) | Global startups | Job type, remote, "contract" | 🔴 Login | B | Many startups link an Ashby / Lever board → `ats_apply` |
| [Welcome to the Jungle (ex-Otta)](https://www.welcometothejungle.com) | EU / US / UK | Contract type, remote | 🟡 / 🔴 | B | Often links an ATS |
| [Built In](https://builtin.com) | US | Remote, contract | 🔴 Apply link for signed-in users only | C | Already ruled out in `ats_sources.py` |
| [Hacker News "Who is hiring?"](https://news.ycombinator.com) | Global | Free text (REMOTE, CONTRACT, PART-TIME) | 🟢 Algolia API | **A ✅ in repo** | `ats_apply` source `hn`. Also "Freelancer? Seeking freelancer?" threads |

### 3.5 Regional boards

| Region | Sites | Part-time / contract / remote | In repo |
|---|---|---|---|
| **Taiwan** | [104](https://www.104.com.tw), [1111](https://www.1111.com.tw), [518](https://www.518.com.tw), [Yourator](https://www.yourator.co), [Cake](https://www.cake.me) | 104 has 兼職 (`ro=2`) and 遠端 (`remoteWork=1`) filters | `tw104_apply` (part_time + remote) |
| **Japan** | [Indeed JP](https://jp.indeed.com), [Green](https://www.green-japan.com), [Wantedly](https://www.wantedly.com), [Findy Freelance](https://freelance.findy-code.io), [Levtech Freelance](https://freelance.levtech.jp), [バイトル](https://www.baitoru.com) (part-time) | Lots of IT contract work (業務委託) | — |
| **Korea** | [Wanted](https://www.wanted.co.kr), [JobKorea](https://www.jobkorea.co.kr), [Saramin](https://www.saramin.co.kr) | Contract (계약직) filter | — |
| **Hong Kong / China** | [JobsDB HK](https://hk.jobsdb.com), [CTgoodjobs](https://www.ctgoodjobs.hk), [BOSS 直聘](https://www.zhipin.com) | Part-time (兼職) filters | JobsDB HK returned 403 earlier (see `ats_sources.py`) |
| **SE Asia** | [JobStreet](https://www.jobstreet.com) (SG/MY/PH/ID), [MyCareersFuture](https://www.mycareersfuture.gov.sg) (SG), [Glints](https://glints.com), [Kalibrr](https://www.kalibrr.com) | JobStreet has work-type filters (Full time / Part time / Contract / Casual) | `seek_apply` + sources `jobstreet_*` |
| **Australia / NZ** | [Seek](https://www.seek.com.au), [Seek NZ](https://www.seek.co.nz) | Work-type filter, same Seek platform | `seek_apply` + sources `seek_au/nz` |
| **India** | [Naukri](https://www.naukri.com), [Instahyre](https://www.instahyre.com), [Truelancer](https://www.truelancer.com) | Contract, WFH filters | — |
| **Europe** | [freelancermap](https://www.freelancermap.com) (DE/AT/CH), [GULP](https://www.gulp.de), [freelance.de](https://www.freelance.de), [Malt](https://www.malt.com), [YunoJuno](https://www.yunojuno.com) (UK), [JobServe](https://www.jobserve.com) (UK contracts), [StepStone](https://www.stepstone.de), [Arbeitnow](https://www.arbeitnow.com) | IT contract ("Freiberuflich", "contract / day rate") is very common | Many EU employers use Personio / Recruitee / Teamtailor / Workable, which `ats_apply` already covers |
| **North America** | [Dice](https://www.dice.com) (US tech contracts), [Snagajob](https://www.snagajob.com) (hourly part-time), [Fractional Jobs](https://www.fractionaljobs.io), [Indeed](https://www.indeed.com) | Contract (C2C / W2), fractional part-time | — |
| **Latin America** | [Workana](https://www.workana.com), [GetOnBoard](https://www.getonbrd.com), [Torre](https://torre.ai) | Remote + contract | — |
| **Middle East / Africa** | [Bayt](https://www.bayt.com), [Andela](https://andela.com), [BrighterMonday](https://www.brightermonday.co.ke) | | — |

> Lists like this go stale fast. Before a board becomes a source, check it again live
> (does the API answer, do the terms allow it?), the way `ats_sources.py` records "verified
> live, Nov 2026".

---

## 4. How each kind of job is applied to

```
                 ┌─────────────────────────────── Discover ───────────────────────────────┐
                 │ remote boards (API/RSS) · HN · marketplaces · LinkedIn · Seek · 104 …   │
                 └───────────────┬─────────────────────────────────────────────────────────┘
                                 │  normalize → {title, company, location, url,
                                 │               employment_type, remote_scope, source}
                                 ▼
                 ┌────────────── Filter (deterministic) ──────────────┐
                 │ keywords · location · employment_type · remote     │
                 │ scope ("worldwide"/"APAC") · already-applied ledger│
                 └───────────────┬────────────────────────────────────┘
                                 ▼   optional LLM relevance gate (task_filter)
        ┌────────────────┬───────┴─────────┬──────────────────────┬──────────────────┐
        ▼                ▼                 ▼                      ▼
   ATS form        Platform quick      Proposal / bid          E-mail / manual
   (ats_apply)     apply (linkedin,    (freelancer_bids,       (manual[] leads,
                   seek, tw104)        upwork*, tasker)        email_sender*)
```

`*` = new, or new use of existing code.

---

## 5. What we can reuse

| Need | Reuse | What changes |
|---|---|---|
| Discovery from new remote boards | `tools/ats_sources.py`: a source is one function `(client, keywords, locations, log) → {refs, manual, warnings}`, registered in `SOURCES`. `_board_jobs()` already does filter → route ATS links → manual leads | Add `himalayas`, `jobicy`, `arbeitnow` (and maybe `workingnomads`) sources, about 20–40 lines each |
| Routing a link to an apply adapter | `tools/ats_router.py` `detect_ats()` + one adapter per ATS | Nothing. Remote / contract jobs on Greenhouse, Lever, Ashby… already work |
| Answering screening questions | `tools/ats_common.py` (`answer_question`, `plan_questions`, "skip rather than guess") | Add answer rules for contract questions: **hourly / day rate**, **hours per week**, **time-zone overlap**, **contractor vs employee**, **invoice / entity country** |
| Title / location matching | `ats_common.match_title()` | Add `employment_type` next to it (see §6.1) |
| Already-applied ledger | Keyed ledger in `ats_common`, `FREELANCER_LEDGER` in `freelancer_tool` | Reuse as is. Ledger keys stay per platform |
| Proposal drafting | `FreelancerProposalCrew` (facts only from `candidate_background`, `SKIP:` when it doesn't fit) + `freelancer_tool.suggested_bid` | Pull out a platform-neutral "proposal core" so Upwork and others share it |
| Platform quick apply | `linkedin_apply_tool`, `seek_apply_tool`, `tw104_apply_tool` (sessions via Admin → Sessions) | Add the platforms' own job-type URL filters (§6.3) |
| Résumé tailoring | `tools/resume_tailor.py` (reorder and reword only, never adds facts) | Reuse for contract CVs and for proposals |
| E-mail applications | `gmail_send_tool.py` / `email_sender` job type; HN source already extracts e-mails | Optional: an LLM-drafted short e-mail + CV, **draft-only by default** |
| Chaining | `pipeline` job type (`{{steps.N.result}}`) | e.g. `ats_apply (dry run)` → `email_sender` for manual leads with an e-mail |
| Scheduling | Cron `schedule` on a job, `CronScheduler` | Daily "new contract/remote roles" run |
| Drift detection | `AutomationSpec.canary`, `scripts/run_canaries.py` | One HTTP canary per new API source |
| Safety | `side_effects="external"` + `safe_overrides` (`dry_run`, `submit_bids`), MCP tokens are dry-run only | New apply / bid switches must be declared `external` (enforced by `test_spec_registry.py`) |
| Evals | `evals/<job_type>/` golden cases | Add cases for employment-type filtering and contract-question answers |

**Net:** no new job type is needed for remote / part-time / contract **employment**. It's
new sources plus one filter in `ats_apply`. Only **Upwork** needs new apply code, and it
fits the `freelancer_bids` pattern.

---

## 6. Proposed design

### 6.1 A shared `employment_type` filter

Add one payload field to the funnels that can use it (`ats_apply`, `greenhouse_apply`,
`linkedin_apply`, `seek_apply`, `tw104_apply`):

```text
employment_types: "part_time, contract"      # blank = any
remote_scope:     "worldwide, apac, asia"    # optional; blank = don't check
```

- **Normalise** each platform's label into one set:
  `full_time | part_time | contract | freelance | internship | temporary`.
  Put the mapping in `ats_common.py`, next to `ROLE_ALIASES`:

  | Platform | Where the type comes from |
  |---|---|
  | Lever | `categories.commitment` ("Contract", "Part-time"…) |
  | Ashby | `employmentType` (`FullTime`, `PartTime`, `Contract`, `Intern`, `Temporary`) |
  | Workable | `employment_type` / job type |
  | SmartRecruiters | `typeOfEmployment` |
  | Recruitee / Teamtailor / Personio | employment-type field on the offer |
  | Greenhouse | No standard field. Fall back to the title / `metadata` / text keywords ("Contract", "Part-time", "Freelance") |
  | Remotive / Jobicy / Himalayas / Arbeitnow | `job_type` / `jobType` / `employmentType` / `job_types` |
  | LinkedIn | Posting API `employmentStatus` / `formattedEmploymentStatus`, checked per job (§6.3) |
  | Seek / 104 | Filter on the server side through the search URL (§6.3) |

  > These field names haven't each been checked yet. Confirm them against a real response
  > from each platform when implementing.

- When a job has **no known type**, keep it and flag it `employment_type: "unknown"`, so
  a partly known feed never drops everything. A `strict_employment_type` flag can drop it
  instead.
- **Remote scope:** many remote jobs are limited to one country. Read the feed's region
  field (Remotive `candidate_required_location`, Himalayas `locationRestrictions`, Jobicy
  `jobGeo`) and match `remote_scope`. This uses the existing location-substring idea,
  plus aliases ("anywhere", "worldwide", "global").

### 6.2 New `ats_apply` discovery sources (🟢 API only, first)

| Source name | Endpoint | Type field | Remote scope field |
|---|---|---|---|
| `himalayas` | `https://himalayas.app/jobs/api/search` | `employmentType` | `locationRestrictions` |
| `jobicy` | `https://jobicy.com/api/v2/remote-jobs` | `jobType` (also a type filter on the request) | `jobGeo` |
| `arbeitnow` | `https://www.arbeitnow.com/api/job-board-api` | `job_types` | `remote` flag + `location` |
| `remotive` *(existing)* | already called | `job_type` → start using it | `candidate_required_location` |

Each one plugs into `_board_jobs()`. Listings that link an ATS go to the adapters;
everything else becomes a `manual[]` lead with a link back to the board, which these
boards' terms ask for. Each gets an HTTP **canary** and a trimmed real-response fixture in
`tests/unit/`.

> Respect each board's terms: link back, keep the request rate low, and **don't repost the
> listings anywhere**. The repo only uses them to apply.

### 6.3 Switch on the job-type filters the platforms already have

| Tool | Today | Add |
|---|---|---|
| `linkedin_apply_tool._search_url` | `f_AL=true`, `f_WT=2` (remote) | **Done, but not via the URL** — see the LinkedIn note below |
| `seek_apply_tool` / `ats_sources.seek_search` | keyword + where | Seek's work-type filter (full time / part time / contract / casual) |
| `tw104_apply_tool._search_url` | `ro=2` (兼職), `remoteWork=1` | Already done. Just map `employment_types: part_time` onto it |

These are small URL-parameter changes. The real apply code doesn't change.

**LinkedIn: the URL filter doesn't stick (verified Dec 2026).** The new
`/jobs/search-results/` UI rewrites the URL on load and keeps only `keywords`,
`geoId` and `start`: `f_JT` and `f_WT` are dropped, and a `job_types="part-time,
contract"` search returned only full-time jobs. So `linkedin_apply` still sends
`f_JT` (harmless; some A/B buckets may honour it) but enforces `job_types` itself:
before the relevance gate it reads each job's posting from the logged-in API
(`/voyager/api/jobs/jobPostings/{id}?decorationId=…WebFullJobPosting-65`, through
the run's browser context so the session cookies and the JSESSIONID csrf-token go
along) and skips a job whose `employmentStatus` is not wanted, with the reason
`job type Full-time not in contract, part-time`. A failed lookup keeps the job and
adds a warning (fail-open). The run logs once when the landed URL dropped `f_JT`,
and warns when it dropped `f_WT` (the remote filter is then not enforced).

**LinkedIn has no worldwide search.** With no `geoId` — and with the old
"Worldwide" geoId `92000000`, which the new UI ignores — LinkedIn reuses the
account's last-searched location (a "Worldwide" search returned Malaysia jobs). A
blank location or `worldwide` / `anywhere` / `global` / `remote` / `92000000`
therefore resolves to no geoId: a dry run warns, a live run refuses, like an
unresolvable location. Use a country or city (`United Kingdom`, `Singapore`, …) or
a numeric geoId; run once per market for several.

**External-apply forwarding (`include_external`, opt-in).** Most part-time /
contract postings apply on the employer's own site, not through Easy Apply. With
`include_external: true` the search drops `f_AL=true`; Easy Apply jobs still go
through the Easy Apply funnel, while an off-site job's `companyApplyUrl` (from the
same posting JSON; closed jobs skipped) is routed with `ats_router.detect_ats` and
returned in `external[]` (`job_id, title, company, location, employment_type,
linkedin_url, apply_url, ats, ats_supported`). `linkedin_apply` never opens or
submits anything on those sites. `ats_boards` is a comma-joined string of the
supported job URLs (Workday / Personio / BambooHR excluded — `ats_apply` lists
those for manual apply), ready to paste into `ats_apply`'s `boards` or to pipe in a
pipeline step: `"boards": "{{steps.0.result.ats_boards}}"`.

**Finding the ATS behind a company link.** After the scan, with the LinkedIn browser
closed, `tools/apply_target.py` checks each `external[]` row: the link itself, then the
employer's page (redirects followed, the one ATS job it names), then the employer's ATS
board when it lists the same title in the same country. It never requests LinkedIn. Each
row gets `status`, `via` (which check decided), `ref` and `reason`:

| `status` | Meaning | Collected in |
|---|---|---|
| `auto` | `ats_apply` can take it | `ats_boards` |
| `needs_account` | Workday: needs an account at that employer | `needs_account_boards` |
| `manual` | No single supported ATS job found, or finished by hand (Personio, BambooHR) | — |

Several openings with the same title that the location can't tell apart stay `manual`.
`ATS_RESOLVER_ENABLED=0` turns off the lookup by company name.

**External-only discovery (`external_only`).** `external_only: true` (implies
`include_external`) lists *only* external-apply jobs: an Easy Apply job — or one
whose posting JSON couldn't be read — is skipped before the relevance judge and
never opened, so LinkedIn's daily Easy Apply limit can't stop the scan, and
`max_applications` counts the ATS-supported `external[]` rows instead of
submissions. This is the LinkedIn → employer-site apply path end to end, as one
`pipeline` job (one `linkedin_apply` step per market, then one `ats_apply`):

```json
{"steps": [
  {"job_type": "linkedin_apply", "payload": {"keywords": "Forward Deployed Engineer, AI Engineer",
    "location": "Singapore", "job_types": "full-time", "external_only": true, "max_applications": 30}},
  {"job_type": "linkedin_apply", "payload": {"keywords": "Forward Deployed Engineer, AI Engineer",
    "location": "United Kingdom", "job_types": "full-time", "external_only": true, "max_applications": 30}},
  {"job_type": "ats_apply", "payload": {"boards": "{{steps.0.result.ats_boards}},{{steps.1.result.ats_boards}}",
    "max_applications": 50, "dry_run": true, "...": "candidate profile fields"}}
]}
```

Run it with `ats_apply` `dry_run: true` first and check `applied[]` / `skipped[]`.
Then submit **those reviewed jobs**: start a standalone `ats_apply` job whose
`boards` is the dry run's `ats_boards` string with `dry_run: false` — don't re-run
the whole pipeline live, which searches LinkedIn again and may pick different jobs.
Only an apply URL naming one job counts as supported (`ats_supported`): a link to a
whole employer board would let `ats_apply` choose any opening there, so it stays in
`external[]` for a manual apply, like jobs on an ATS `ats_apply` doesn't support.
If a step errors (say one market's scan fails), the pipeline stops before any later
apply/submit/send step instead of running it on the partial result.

In the app, a `linkedin_apply` run whose result has `ats_boards` shows a **🧭 Apply
with ATS Apply** button in its Result tab: it opens the ATS Apply form with those
job URLs as `boards`, the candidate profile copied from your own most recent
`ats_apply` job (its search scope — sources, keywords, location… — cleared), and
dry-run ticked (`create_workday_accounts` forced off); untick it to really submit.
That is the review-then-submit path above in two clicks.

### 6.4 A proposal family: `freelancer_bids` → marketplaces

Freelance marketplaces share one shape: **search → filter (budget, type, competition) →
LLM drafts a proposal from facts only → optional, opt-in submit → ledger**.

- Pull the shared parts (filter, proposal crew, ledger, "SKIP: reason") out of
  `freelancer_tool.py` / `freelancer_bids_flow.py` into a small `proposal_common` module.
- Add **Upwork** as a second platform (a `platform` field on the job, or an
  `upwork_proposals` job type that uses the same core):
  - search: official GraphQL `marketplaceJobPostingsSearch` (OAuth 2.0, approved API key;
    token kept on the server like `FREELANCER_OAUTH_TOKEN`);
  - **draft-only by default**. Submitting costs Connects (money), so it needs an explicit
    `submit_proposals` switch, `side_effects="external"` and `safe_overrides`;
  - if the API key can't submit proposals, stay **draft + deep link**: the user pastes the
    proposal. That's still most of the time saved.
- Sites with HTML or login only (Guru, PeoplePerHour, Lancers…) come later, and only if
  their terms allow it.

### 6.5 E-mail and manual leads

`manual[]` already collects careers pages and e-mail addresses (HN alone gives about 30 %
e-mails). Next step:

1. Rank the manual leads (LLM relevance, `task_filter`).
2. For leads with an e-mail: draft a short, specific application e-mail plus a tailored
   CV (`resume_tailor`). **Store it as a draft.** Sending stays a user action, or an
   explicit `send` switch on `email_sender` (already `external`).
3. For the rest: a clean CSV / report (reuse `leads.csv` and `report.pdf` from the runs
   router) for the user to apply to by hand.

---

## 7. Rollout plan (one PR each)

> **Step 1 is designed in detail:** [remote-boards-apply-design.md](remote-boards-apply-design.md)
> covers PRs 1–2 (remote boards + job-type filter), plus an employer resolver that turns
> about 1 in 4 board leads into auto-apply candidates.

| # | PR | Size | Value |
|---|---|---|---|
| 1 | `employment_type` + `remote_scope` normalisation and filter in `ats_common`, wired into `ats_apply` / `greenhouse_apply`; use Remotive's `job_type` | S–M | Contract / part-time filtering on every ATS board already supported |
| 2 | New sources `himalayas`, `jobicy`, `arbeitnow` (+ canaries, fixtures, evals) | M | Many more worldwide remote listings, all through the existing apply funnel |
| 3 | LinkedIn `f_JT` + Seek / JobStreet work-type + map onto 104 `part_time` | S | Part-time / contract on the quick-apply platforms |
| 4 | Contract answer rules (rate, hours / week, time-zone overlap, contractor status) in `ats_common` + new profile fields (`hourly_rate`, `weekly_hours`, `timezone`) | M | Fewer jobs skipped on contract-specific questions |
| 5 | `proposal_common` refactor of `freelancer_bids` (no behaviour change) | M | Base for more marketplaces |
| 6 | Upwork proposals: search + draft (submit only if the API allows it and it's switched on) | M–L | The largest freelance market |
| 7 | Manual-lead follow-up: rank, draft e-mail + tailored CV, CSV export | M | Uses leads that are found today but not acted on |

Per the PR-series convention, these could be titled
`part-time/contract/remote - part <n> - <summary>`.

---

## 8. Risks and guardrails

- **Terms of service.** Prefer official APIs and RSS. Don't scrape sites that forbid it
  (Indeed, Glassdoor, FlexJobs). Marketplaces like Upwork ban accounts that send generic
  mass proposals: keep the **facts-only, SKIP-when-unfit** drafting and low daily caps.
- **Money spent.** Upwork Connects and Freelancer bid credits cost money. Submitting is
  always opt-in, capped, and logged in the ledger.
- **"Remote" ≠ "can hire me".** Filter on `remote_scope`, and answer work-authorization
  questions truthfully (`authorized_countries`, `needs_sponsorship`). A contractor
  role is often the realistic path for a non-local candidate.
- **Scams.** Part-time and remote listings attract fake jobs (upfront fees, "pay to
  train", chat-app-only contact). Add a simple deny-list / LLM check before an e-mail
  application goes out.
- **Board drift.** Every new source gets a read-only canary, so a changed API shows up the
  next night instead of as a silent zero.
- **Dry run first.** All new apply / submit switches are `side_effects="external"` with
  `safe_overrides`, so MCP / token requests stay dry-run only.

---

## 9. Open questions

1. Which job types matter most: **contract**, **part-time**, or **freelance projects**?
   This decides whether PR 2 (sources) or PR 6 (Upwork) comes first.
2. Target **hourly / day rate** and **hours per week** for the profile fields?
3. Is an Upwork account plus API-key application acceptable? (It needs Upwork's approval.)
4. Which regions are worth a dedicated source after the global boards: Japan (業務委託),
   EU (freelancermap / Malt), or SE Asia?

---

## Sources (checked Dec 2026)

- Himalayas remote jobs API: <https://himalayas.app/docs/remote-jobs-api>, <https://himalayas.app/api>
- Jobicy API / RSS: <https://jobicy.com/jobs-rss-feed>
- Arbeitnow job board API: <https://www.arbeitnow.com/blog/job-board-api>
- Upwork developer docs (GraphQL): <https://www.upwork.com/developer/documentation/graphql>
- Existing repo notes: [ats_apply.md](ats_apply.md), [freelancer_bids.md](freelancer_bids.md),
  [seek_apply.md](seek_apply.md), `src/jobapply/tools/ats_sources.py` (live checks, Nov 2026)
