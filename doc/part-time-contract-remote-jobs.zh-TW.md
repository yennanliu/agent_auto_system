# 兼職、約聘與遠端工作：全球求職網站與自動化應徵規劃

[English](part-time-contract-remote-jobs.md) · **繁體中文**

> **狀態：** 提案／研究文件，尚未修改任何程式碼。
> **範圍：** 全球（不只台灣）哪裡找得到**兼職**、**約聘／接案**與**遠端**工作，以及如何
> **重用本 repo 現有的程式**來自動化應徵。

---

## 1. 重點摘要

- 這類工作分布在**四種地方**：遠端求職網、接案平台、篩選型人才網，以及有職務類型篩選的
  綜合求職網。各地區的求職網則疊在這些之上。
- **應徵方式只有四種**，而 repo 裡每一種都已經有自動化的程式：

  | 應徵方式 | repo 現有的實作 |
  |---|---|
  | **ATS 表單**（Greenhouse、Lever、Ashby、Workable…） | `ats_apply`、`greenhouse_apply` |
  | **平台快速應徵**（在求職網上一鍵應徵） | `linkedin_apply`、`seek_apply`、`tw104_apply` |
  | **提案／出價**（接案平台） | `freelancer_bids`、`tasker_apply` |
  | **Email 或手動** | `ats_apply` 的 `manual[]` 名單、`email_sender` |

- 所以主要工作是**新增求職來源，加上一個共用篩選**，而不是寫新的應徵引擎：
  1. 新增共用的 **`employment_type` 篩選**（`full_time`／`part_time`／`contract`／
     `freelance`／`internship`），所有流程都能用；
  2. 把**有 API 的遠端求職網**加成 `ats_apply` 的來源（Himalayas、Jobicy、Arbeitnow、
     Working Nomads），並讀取 Remotive 原本就有回傳的職務類型；
  3. 打開**現有平台本來就有的職務類型篩選**（LinkedIn、Seek／JobStreet；104 已支援 `part_time`）；
  4. 把 `freelancer_bids` 泛化成**提案流程**，透過官方 API 加入 **Upwork** 當第二個平台。

---

## 2. 名詞

| 名詞 | 本文的意思 |
|---|---|
| **兼職（Part-time）** | 工時較少的受雇職位（常見每週 10–30 小時）。 |
| **約聘（Contract）** | 有固定期間的職位，常透過派遣公司，或按時、按日計酬（B2B／contractor／「freelance contract」）。 |
| **接案（Freelance／gig）** | 在接案平台上以專案計的工作，靠提案或出價爭取。 |
| **遠端（Remote）** | 可以在別的地方完成的工作。**一定要確認雇主能在哪裡聘人**：很多「遠端」其實是「限美國／歐盟／某個時區內遠端」。 |

> 對於人不在雇主所在國（例如在台灣）的求職者，有用的遠端篩選是
> **「worldwide」／「APAC」／「anywhere」**，或是 **contractor** 職位：雇主付錢給海外的
> 承包者，而不是雇用他。Deel、Remote.com 這類平台讓這種安排很常見。

---

## 3. 網站清單（全球）

**讀取方式**圖例（程式怎麼讀到職缺）：

- 🟢 **API／RSS**：公開且有文件的資料來源。最容易、也最安全。
- 🟡 **網頁**：公開頁面，不用登入，但可能需要瀏覽器。
- 🔴 **登入／封閉**：需要帳號、網站有機器人防護，或服務條款禁止自動化。

**適合度** = 適不適合在本 repo 自動化：**A**（下一步就做）、**B**（之後可以做）、**C**（只能手動）。

類型縮寫：FT = 全職、PT = 兼職、contract = 約聘、freelance = 接案。

### 3.1 遠端求職網（全球）

| 網站 | 類型 | 讀取方式 | 怎麼應徵 | 適合度 | 備註 |
|---|---|---|---|---|---|
| [Remote OK](https://remoteok.com) | FT、contract、PT | 🟢 JSON API | 連到雇主（常是 ATS） | **A ✅ 已實作** | `ats_apply` 來源 `remoteok` |
| [Remotive](https://remotive.com) | FT、contract、PT、freelance | 🟢 JSON API | 連到雇主 | **A ✅ 已實作** | 有回傳 `job_type` 欄位，但**還沒用到** |
| [We Work Remotely](https://weworkremotely.com) | FT、contract | 🟢 RSS | 需要網站帳號，且有 Cloudflare | **A ✅ 已實作** | 職缺會列為手動名單 |
| [Himalayas](https://himalayas.app) | FT、PT、contract | 🟢 免費 JSON API，不用金鑰 | 連到雇主 | **A** | `/jobs/api` 與 `/jobs/api/search`。要求不要把職缺轉貼到其他求職網 |
| [Jobicy](https://jobicy.com) | FT、PT、contract、freelance | 🟢 JSON API + RSS | 連到雇主 | **A** | `GET /api/v2/remote-jobs`，可依 `geo`、`industry`、`tag` 和職務類型篩選 |
| [Arbeitnow](https://www.arbeitnow.com) | FT、PT、freelance（偏歐洲） | 🟢 免費 JSON API | 連到雇主（常是 ATS） | **A** | `/api/job-board-api`。有 `remote` 與 `visa_sponsorship` 標記。要求附上原網站連結 |
| [Working Nomads](https://www.workingnomads.com) | FT、contract | 🟢 JSON feed | 連到雇主 | **B** | 使用前先確認 feed 的使用條款 |
| [Remote.co](https://remote.co) | FT、PT、freelance | 🟡 網頁 | 連到雇主 | B | |
| [JustRemote](https://justremote.co) | FT、contract | 🟡 網頁 | 連到雇主 | B | |
| [NoDesk](https://nodesk.co) · [Jobspresso](https://jobspresso.co) · [Dynamite Jobs](https://dynamitejobs.com) | FT、PT、contract | 🟡 網頁 | 連到雇主 | B | 規模較小的求職網 |
| [4 Day Week](https://4dayweek.io) | FT、PT | 🟡 網頁 | 連到雇主 | B | 縮短工時的職位 |
| [EU Remote Jobs](https://euremotejobs.com) · [Landing.jobs](https://landing.jobs) | FT、contract（歐洲） | 🟡 網頁 | 連到雇主／站內應徵 | B | |
| [FlexJobs](https://www.flexjobs.com) | PT、contract、遠端 | 🔴 付費會員 | 連到雇主 | C | 職缺經人工審核，但要付費 |

### 3.2 接案平台（提案或出價）

| 網站 | 地區 | 讀取方式 | 怎麼應徵 | 適合度 | 備註 |
|---|---|---|---|---|---|
| [Freelancer.com](https://www.freelancer.com) | 全球 | 🟢 官方 API | 出價 + 提案 | **A ✅ 已實作** | `freelancer_bids`（預設只起草，開 `submit_bids` 才出價） |
| [Upwork](https://www.upwork.com) | 全球 | 🟢 官方 GraphQL API（OAuth，金鑰需審核） | 提案（會花 Connects） | **A** | 用 `marketplaceJobPostingsSearch` 搜尋。規劃自動送出前，先確認拿得到寫入提案的權限 |
| [Guru](https://www.guru.com) | 全球 | 🟡 網頁 | 報價／出價 | B | |
| [PeoplePerHour](https://www.peopleperhour.com) | 英國／歐洲 | 🟡 網頁 | 提案 | B | |
| [Truelancer](https://www.truelancer.com) | 印度／全球 | 🟡 網頁 | 提案 | B | |
| [Workana](https://www.workana.com) | 拉丁美洲 | 🟡 網頁 | 提案 | B | 西班牙文／葡萄牙文 |
| [Malt](https://www.malt.com) | 法、德、西、荷、比 | 🔴 由客戶主動聯繫 | 只有個人檔案 | C | 你不用應徵，維護好檔案就好 |
| [Fiverr](https://www.fiverr.com) | 全球 | 🔴 賣家上架「服務」 | 買家主動找你 | C | 不是應徵流程 |
| [Contra](https://contra.com) | 全球 | 🔴 需登入 | 個人檔案 + 提案 | C | |
| [Lancers](https://www.lancers.jp) · [CrowdWorks](https://crowdworks.jp) | 日本 | 🟡／🔴 需登入 | 提案（日文） | B | 日本最大的接案平台 |
| [Wishket](https://www.wishket.com) | 韓國 | 🔴 需登入 | 提案（韓文） | C | |
| [程序员客栈 Proginn](https://www.proginn.com) · [猪八戒 Zhubajie](https://www.zbj.com) | 中國 | 🔴 需登入 | 提案（中文） | C | 付款與身分驗證是中國特有的 |
| [Tasker 出任務](https://www.tasker.com.tw) | 台灣 | 🔴 需登入（session） | 提案 | **A ✅ 已實作** | `tasker_apply` |
| [Airtasker](https://www.airtasker.com) | 澳洲、英國 | 🔴 需登入 | 對任務出價 | C | 多半是本地的實體任務 |

### 3.3 篩選型人才網（通過一次審核，之後由平台媒合）

你只要通過**一次**審核，平台就會把案子送給你。**自動化在這裡幫助不大**：只是一次性的
個人檔案和面試，但值得列出來。

| 網站 | 常見工作 | 備註 |
|---|---|---|
| [Toptal](https://www.toptal.com) | 資深的開發／設計／財務約聘 | 審核嚴格，按時計酬 |
| [Arc.dev](https://arc.dev) | 遠端開發，全職 + 約聘 | 也有公開的求職板 |
| [Turing](https://www.turing.com) | 美國公司的遠端開發約聘 | 也有 AI 訓練的約聘 |
| [Andela](https://andela.com) | 遠端開發（非洲、拉美、全球） | |
| [Lemon.io](https://lemon.io) · [Gun.io](https://gun.io) · [Braintrust](https://www.usebraintrust.com) | 開發約聘 | |
| [Codementor](https://www.codementor.io) | 短時間的付費協助／指導 | 很適合兼職 |
| AI 資料／評測工作（[Outlier](https://outlier.ai)、[DataAnnotation](https://www.dataannotation.tech)、[Mercor](https://mercor.com)） | 兼職遠端 AI 訓練／評測 | 時間彈性。依國家確認報酬與條款 |

### 3.4 有職務類型篩選的綜合求職網

涵蓋**所有**國家和職務類型。兼職、約聘、遠端都是搜尋時的篩選條件。

| 網站 | 地區 | 篩選 | 讀取方式 | 適合度 | 備註 |
|---|---|---|---|---|---|
| [LinkedIn Jobs](https://www.linkedin.com/jobs) | 全球 | `f_JT`（F/P/C/T/I…）、`f_WT=2` 遠端 | 🔴 需登入（session） | **A ✅ 已實作** | `job_types` 已完成：搜尋頁會丟掉 `f_JT`／`f_WT`，改成逐一檢查職缺（§6.3） |
| [Indeed](https://www.indeed.com) | 60 多個國家 | `jt=parttime/contract`、遠端 | 🔴 機器人防護（Cloudflare） | C | 條款禁止自動存取與自動應徵，見[評估](indeed-automation-evaluation.zh-TW.md) |
| [Glassdoor](https://www.glassdoor.com) | 全球 | 職務類型、遠端 | 🔴 需登入 | C | |
| [Wellfound (AngelList)](https://wellfound.com) | 全球新創 | 職務類型、遠端、「contract」 | 🔴 需登入 | B | 很多新創連到 Ashby／Lever 求職頁 → 交給 `ats_apply` |
| [Welcome to the Jungle（前 Otta）](https://www.welcometothejungle.com) | 歐洲／美國／英國 | 合約類型、遠端 | 🟡／🔴 | B | 常連到 ATS |
| [Built In](https://builtin.com) | 美國 | 遠端、約聘 | 🔴 應徵連結只給登入使用者 | C | `ats_sources.py` 已經排除 |
| [Hacker News「Who is hiring?」](https://news.ycombinator.com) | 全球 | 自由文字（REMOTE、CONTRACT、PART-TIME） | 🟢 Algolia API | **A ✅ 已實作** | `ats_apply` 來源 `hn`。另有「Freelancer? Seeking freelancer?」討論串 |

### 3.5 各地區求職網

| 地區 | 網站 | 兼職／約聘／遠端 | repo 現況 |
|---|---|---|---|
| **台灣** | [104](https://www.104.com.tw)、[1111](https://www.1111.com.tw)、[518](https://www.518.com.tw)、[Yourator](https://www.yourator.co)、[Cake](https://www.cake.me) | 104 有兼職（`ro=2`）與遠端（`remoteWork=1`）篩選 | `tw104_apply`（兼職 + 遠端） |
| **日本** | [Indeed JP](https://jp.indeed.com)、[Green](https://www.green-japan.com)、[Wantedly](https://www.wantedly.com)、[Findy Freelance](https://freelance.findy-code.io)、[Levtech Freelance](https://freelance.levtech.jp)、[バイトル](https://www.baitoru.com)（打工） | IT 業務委託（約聘）很多 | — |
| **韓國** | [Wanted](https://www.wanted.co.kr)、[JobKorea](https://www.jobkorea.co.kr)、[Saramin](https://www.saramin.co.kr) | 有約聘（계약직）篩選 | — |
| **香港／中國** | [JobsDB HK](https://hk.jobsdb.com)、[CTgoodjobs](https://www.ctgoodjobs.hk)、[BOSS 直聘](https://www.zhipin.com) | 有兼職篩選 | JobsDB HK 先前回傳 403（見 `ats_sources.py`） |
| **東南亞** | [JobStreet](https://www.jobstreet.com)（新／馬／菲／印尼）、[MyCareersFuture](https://www.mycareersfuture.gov.sg)（新加坡）、[Glints](https://glints.com)、[Kalibrr](https://www.kalibrr.com) | JobStreet 有工作類型篩選（Full time／Part time／Contract／Casual） | `seek_apply` + 來源 `jobstreet_*` |
| **澳洲／紐西蘭** | [Seek](https://www.seek.com.au)、[Seek NZ](https://www.seek.co.nz) | 工作類型篩選，同一個 Seek 平台 | `seek_apply` + 來源 `seek_au/nz` |
| **印度** | [Naukri](https://www.naukri.com)、[Instahyre](https://www.instahyre.com)、[Truelancer](https://www.truelancer.com) | 約聘、在家工作篩選 | — |
| **歐洲** | [freelancermap](https://www.freelancermap.com)（德奧瑞）、[GULP](https://www.gulp.de)、[freelance.de](https://www.freelance.de)、[Malt](https://www.malt.com)、[YunoJuno](https://www.yunojuno.com)（英國）、[JobServe](https://www.jobserve.com)（英國約聘）、[StepStone](https://www.stepstone.de)、[Arbeitnow](https://www.arbeitnow.com) | IT 約聘（「Freiberuflich」、「contract／day rate」）非常普遍 | 很多歐洲雇主用 Personio／Recruitee／Teamtailor／Workable，`ats_apply` 已支援 |
| **北美** | [Dice](https://www.dice.com)（美國科技約聘）、[Snagajob](https://www.snagajob.com)（時薪兼職）、[Fractional Jobs](https://www.fractionaljobs.io)、[Indeed](https://www.indeed.com) | 約聘（C2C／W2）、fractional 兼職 | — |
| **拉丁美洲** | [Workana](https://www.workana.com)、[GetOnBoard](https://www.getonbrd.com)、[Torre](https://torre.ai) | 遠端 + 約聘 | — |
| **中東／非洲** | [Bayt](https://www.bayt.com)、[Andela](https://andela.com)、[BrighterMonday](https://www.brightermonday.co.ke) | | — |

> 這類清單很快就會過時。某個網站要變成來源之前，先實際再確認一次（API 還有回應嗎？條款
> 允許嗎？），就像 `ats_sources.py` 記錄的「verified live, Nov 2026」那樣。

---

## 4. 各類工作怎麼應徵

```
                 ┌─────────────────────────────── 探索 ───────────────────────────────┐
                 │ 遠端求職網 (API/RSS) · HN · 接案平台 · LinkedIn · Seek · 104 …      │
                 └───────────────┬─────────────────────────────────────────────────────┘
                                 │  正規化 → {title, company, location, url,
                                 │            employment_type, remote_scope, source}
                                 ▼
                 ┌────────────── 篩選（確定性規則） ──────────────────┐
                 │ 關鍵字 · 地點 · employment_type · 遠端範圍         │
                 │ （"worldwide"/"APAC"）· 已應徵紀錄                 │
                 └───────────────┬────────────────────────────────────┘
                                 ▼   可選的 LLM 相關性把關（task_filter）
        ┌────────────────┬───────┴─────────┬──────────────────────┬──────────────────┐
        ▼                ▼                 ▼                      ▼
   ATS 表單        平台快速應徵        提案／出價              Email／手動
   (ats_apply)     (linkedin,          (freelancer_bids,       (manual[] 名單,
                   seek, tw104)        upwork*, tasker)        email_sender*)
```

`*` = 新增，或現有程式的新用途。

---

## 5. 可以重用的部分

| 需求 | 重用什麼 | 要改什麼 |
|---|---|---|
| 從新的遠端求職網探索 | `tools/ats_sources.py`：一個來源就是一個函式 `(client, keywords, locations, log) → {refs, manual, warnings}`，註冊在 `SOURCES`。`_board_jobs()` 已經做好篩選 → 把 ATS 連結導向 adapter → 其餘列為手動名單 | 新增 `himalayas`、`jobicy`、`arbeitnow`（也許加 `workingnomads`）來源，每個約 20–40 行 |
| 把連結導到應徵 adapter | `tools/ats_router.py` 的 `detect_ats()` + 每個 ATS 一個 adapter | 不用改。Greenhouse、Lever、Ashby… 上的遠端／約聘職缺本來就能應徵 |
| 回答篩選問題 | `tools/ats_common.py`（`answer_question`、`plan_questions`、「寧可跳過也不亂猜」） | 加上約聘常見問題的規則：**時薪／日薪**、**每週工時**、**時區重疊**、**承包者或員工**、**開發票的公司或國家** |
| 職稱／地點比對 | `ats_common.match_title()` | 在旁邊加上 `employment_type`（見 §6.1） |
| 已應徵紀錄 | `ats_common` 的 keyed ledger、`freelancer_tool` 的 `FREELANCER_LEDGER` | 直接重用，紀錄仍依平台分開 |
| 起草提案 | `FreelancerProposalCrew`（只用 `candidate_background` 裡的事實，不適合就回 `SKIP:`）+ `freelancer_tool.suggested_bid` | 抽出跨平台的「提案核心」，讓 Upwork 等平台共用 |
| 平台快速應徵 | `linkedin_apply_tool`、`seek_apply_tool`、`tw104_apply_tool`（session 透過 Admin → Sessions 管理） | 加上各平台自己的職務類型 URL 篩選（§6.3） |
| 客製履歷 | `tools/resume_tailor.py`（只調整順序和措辭，絕不新增事實） | 重用在約聘履歷和提案 |
| Email 應徵 | `gmail_send_tool.py`／`email_sender` 工作類型；HN 來源已經會抓 Email | 可選：LLM 起草簡短的 Email + 履歷，**預設只存草稿** |
| 串接 | `pipeline` 工作類型（`{{steps.N.result}}`） | 例如 `ats_apply（dry run）` → 對有 Email 的手動名單跑 `email_sender` |
| 排程 | job 上的 cron `schedule`、`CronScheduler` | 每天跑一次「新的約聘／遠端職缺」 |
| 偵測網站改版 | `AutomationSpec.canary`、`scripts/run_canaries.py` | 每個新的 API 來源加一個 HTTP canary |
| 安全 | `side_effects="external"` + `safe_overrides`（`dry_run`、`submit_bids`），MCP token 只能 dry run | 新的應徵／出價開關都要宣告為 `external`（`test_spec_registry.py` 會檢查） |
| 評測 | `evals/<job_type>/` 黃金案例 | 新增職務類型篩選與約聘問題回答的案例 |

**結論：** 遠端／兼職／約聘的**受雇職位**不需要新的工作類型，只要在 `ats_apply` 新增來源
加一個篩選。只有 **Upwork** 需要新的應徵程式，而且可以套用 `freelancer_bids` 的模式。

---

## 6. 設計提案

### 6.1 共用的 `employment_type` 篩選

在用得到的流程（`ats_apply`、`greenhouse_apply`、`linkedin_apply`、`seek_apply`、
`tw104_apply`）加一個 payload 欄位：

```text
employment_types: "part_time, contract"      # 空白 = 不限
remote_scope:     "worldwide, apac, asia"    # 可選；空白 = 不檢查
```

- 把各平台的標籤**正規化**成同一組：
  `full_time | part_time | contract | freelance | internship | temporary`。
  對照表放在 `ats_common.py`，跟 `ROLE_ALIASES` 放一起：

  | 平台 | 職務類型的來源 |
  |---|---|
  | Lever | `categories.commitment`（「Contract」、「Part-time」…） |
  | Ashby | `employmentType`（`FullTime`、`PartTime`、`Contract`、`Intern`、`Temporary`） |
  | Workable | `employment_type`／職務類型 |
  | SmartRecruiters | `typeOfEmployment` |
  | Recruitee／Teamtailor／Personio | 職缺上的僱用類型欄位 |
  | Greenhouse | 沒有標準欄位。改從職稱／`metadata`／內文關鍵字判斷（「Contract」、「Part-time」、「Freelance」） |
  | Remotive／Jobicy／Himalayas／Arbeitnow | `job_type`／`jobType`／`employmentType`／`job_types` |
  | LinkedIn | 職缺 API 的 `employmentStatus`／`formattedEmploymentStatus`，逐一檢查（§6.3） |
  | Seek／104 | 透過搜尋 URL 在伺服器端篩選（§6.3） |

  > 上面的欄位名稱還沒逐一實際查證，實作時要對照各平台的真實回應再確認。

- 職缺**類型不明**時保留，並標記 `employment_type: "unknown"`，避免只有部分資料的來源被
  整批濾掉。可以用 `strict_employment_type` 開關改成直接丟掉。
- **遠端範圍：** 很多遠端職缺只限某個國家。讀取來源的地區欄位（Remotive
  `candidate_required_location`、Himalayas `locationRestrictions`、Jobicy `jobGeo`），
  比對 `remote_scope`。沿用現有的地點子字串比對，再加上別名（「anywhere」、「worldwide」、
  「global」）。

### 6.2 新的 `ats_apply` 探索來源（先只做 🟢 API）

| 來源名稱 | Endpoint | 類型欄位 | 遠端範圍欄位 |
|---|---|---|---|
| `himalayas` | `https://himalayas.app/jobs/api/search` | `employmentType` | `locationRestrictions` |
| `jobicy` | `https://jobicy.com/api/v2/remote-jobs` | `jobType`（請求時也能依類型篩選） | `jobGeo` |
| `arbeitnow` | `https://www.arbeitnow.com/api/job-board-api` | `job_types` | `remote` 標記 + `location` |
| `remotive`（已有） | 已經在呼叫 | `job_type` → 開始使用 | `candidate_required_location` |

每個來源都接上 `_board_jobs()`。有連到 ATS 的職缺交給 adapter；其餘變成 `manual[]` 名單，
附上回到原網站的連結（這些網站的條款有這個要求）。每個來源都加一個 HTTP **canary**，並在
`tests/unit/` 放一份裁剪過的真實回應當 fixture。

> 遵守各網站的條款：附上原站連結、壓低請求頻率，**不要把職缺轉貼到任何地方**。repo 只拿
> 它們來應徵。

### 6.3 打開平台本來就有的職務類型篩選

| 工具 | 現況 | 要加的 |
|---|---|---|
| `linkedin_apply_tool._search_url` | `f_AL=true`、`f_WT=2`（遠端） | **已完成，但不是靠 URL**，見下方 LinkedIn 說明 |
| `seek_apply_tool`／`ats_sources.seek_search` | 關鍵字 + 地點 | Seek 的工作類型篩選（full time／part time／contract／casual） |
| `tw104_apply_tool._search_url` | `ro=2`（兼職）、`remoteWork=1` | 已經完成。只要把 `employment_types: part_time` 對應過去 |

這些都只是小幅修改 URL 參數，真正的應徵程式不用動。

**LinkedIn：URL 篩選不會生效（2026 年 12 月實測）。** 新版 `/jobs/search-results/` 載入後會改寫
URL，只留下 `keywords`、`geoId`、`start`；`f_JT` 和 `f_WT` 都被丟掉，用
`job_types="part-time, contract"` 搜尋，結果全是全職。所以 `linkedin_apply` 仍會送出 `f_JT`
（無害，部分 A/B 分組可能有效），但自己執行 `job_types`：在相關性篩選之前，透過登入的 API
（`/voyager/api/jobs/jobPostings/{id}?decorationId=…WebFullJobPosting-65`，經由這次執行的瀏覽器
context，自動帶上 session cookie 和 JSESSIONID csrf-token）讀取每個職缺，`employmentStatus`
不符合就略過，原因寫成 `job type Full-time not in contract, part-time`。查詢失敗時保留職缺並加
一則警告（fail-open）。實際載入的 URL 掉了 `f_JT` 時會記錄一次；掉了 `f_WT` 時會警告（遠端篩選
此時沒有生效）。

**LinkedIn 沒有全球搜尋。** 沒有 `geoId`（或用舊的「Worldwide」geoId `92000000`，新版會忽略）
時，LinkedIn 會沿用帳號上次搜尋的地區（「Worldwide」搜尋回傳的是馬來西亞職缺）。因此地區留空，或
填 `worldwide`／`anywhere`／`global`／`remote`／`92000000`，都不會帶 geoId：dry-run 會警告，正式
執行會拒絕，與無法解析的地區相同。請填國家或城市（`United Kingdom`、`Singapore`…）或數字
geoId；要搜多個市場就各跑一次。

**外部應徵轉交（`include_external`，需手動開啟）。** 多數兼職／約聘職缺要到公司自己的網站應徵，
不是 Easy Apply。開啟 `include_external: true` 後搜尋不帶 `f_AL=true`；Easy Apply 職缺照舊走
Easy Apply 流程，外部職缺則從同一份職缺 JSON 讀出 `companyApplyUrl`（已關閉的略過），用
`ats_router.detect_ats` 判斷平台，放進 `external[]`（`job_id, title, company, location,
employment_type, linkedin_url, apply_url, ats, ats_supported`）。`linkedin_apply` 絕不會開啟或
送出這些外部網站。`ats_boards` 是以逗號串接、`ats_apply` 支援的職缺網址（排除 Workday／Personio／
BambooHR，`ats_apply` 只把它們列為手動應徵），可直接貼到 `ats_apply` 的 `boards`，或在 pipeline
中串接：`"boards": "{{steps.0.result.ats_boards}}"`。

**找出公司連結背後的 ATS。** 掃描結束、LinkedIn 瀏覽器關閉後，`tools/apply_target.py` 會檢查每筆
`external[]`：先看連結本身，再讀公司頁面（跟隨轉址，找出唯一的 ATS 職缺），最後用公司名稱找 ATS board，
職稱與國家都相符才採用。過程不會請求 LinkedIn。每筆會加上 `status`、`via`、`ref`、`reason`：

| `status` | 意義 | 彙整於 |
|---|---|---|
| `auto` | 可交給 `ats_apply` | `ats_boards` |
| `needs_account` | Workday，需要該公司的帳號 | `needs_account_boards` |
| `manual` | 找不到唯一的支援職缺，或需手動完成（Personio、BambooHR） | — |

同職稱有多個職缺且地點無法區分時，維持 `manual`。`ATS_RESOLVER_ENABLED=0` 可關閉公司名稱查詢。

**只收集外部應徵職缺（`external_only`）。** `external_only: true`（隱含 `include_external`）只列出
外部應徵職缺：Easy Apply 職缺（或讀不到職缺 JSON 的）在相關性判斷前就略過、絕不開啟，所以
LinkedIn 每日 Easy Apply 上限不會中斷掃描；`max_applications` 改為計算 ats_apply 支援的
`external[]` 筆數。完整的「LinkedIn → 公司網站應徵」可以做成一個 `pipeline` job：每個市場一個
`linkedin_apply` 步驟，最後接一個 `ats_apply`，其 `boards` 設為
`"{{steps.0.result.ats_boards}},{{steps.1.result.ats_boards}}"`。先用 `ats_apply` 的
`dry_run: true` 檢查 `applied[]`／`skipped[]`；確認後，另開一個獨立的 `ats_apply` job，`boards`
填 dry run 結果的 `ats_boards`、設 `dry_run: false` 送出——不要把整個 pipeline 以正式模式重跑，那會
重新搜尋 LinkedIn，可能挑到不同的職缺。只有指向單一職缺的網址才算支援（`ats_supported`）：指向整個
公司職缺板的連結會讓 `ats_apply` 自行挑選任一職缺，因此和不支援的平台一樣留在 `external[]` 供手動應徵。
若某個步驟出錯（例如某個市場的掃描失敗），pipeline 會在之後的應徵／送出步驟前停止，不會用不完整的結果繼續。

在 app 裡，結果含 `ats_boards` 的 `linkedin_apply` run，在 Result 分頁會出現 **🧭 Apply with ATS
Apply** 按鈕：點下去會開啟 ATS Apply 表單，`boards` 填好這些職缺網址，個人資料沿用你自己最近一次的
`ats_apply` job（清掉它的搜尋範圍：sources、keywords、location…），並預設勾選 dry-run；取消勾選
才會真的送出。

### 6.4 提案流程：`freelancer_bids` → 多個接案平台

接案平台的流程都長一樣：**搜尋 → 篩選（預算、類型、競爭程度）→ LLM 只依事實起草提案 →
可選、需主動開啟的送出 → 紀錄**。

- 把共用部分（篩選、提案 crew、紀錄、「SKIP: 原因」）從 `freelancer_tool.py`／
  `freelancer_bids_flow.py` 抽到一個小的 `proposal_common` 模組。
- 把 **Upwork** 加成第二個平台（在 job 上加 `platform` 欄位，或新增一個共用同一核心的
  `upwork_proposals` 工作類型）：
  - 搜尋：官方 GraphQL `marketplaceJobPostingsSearch`（OAuth 2.0、需審核的 API 金鑰；
    token 存在伺服器上，跟 `FREELANCER_OAUTH_TOKEN` 一樣）；
  - **預設只起草**。送出會花 Connects（要錢），所以需要明確的 `submit_proposals` 開關、
    `side_effects="external"` 和 `safe_overrides`；
  - 如果 API 金鑰不能送出提案，就維持**起草 + 直接連結**：使用者自己貼上提案。這樣還是能
    省下大部分時間。
- 只有網頁或需要登入的網站（Guru、PeoplePerHour、Lancers…）之後再做，而且只在條款允許時。

### 6.5 Email 與手動名單

`manual[]` 已經會收集徵才頁面和 Email 地址（光是 HN 就有約 30 % 附 Email）。下一步：

1. 排序手動名單（LLM 相關性判斷，`task_filter`）。
2. 有 Email 的名單：起草一封簡短、具體的應徵信 + 客製履歷（`resume_tailor`）。**存成
   草稿**。寄出仍由使用者操作，或透過 `email_sender` 上明確的 `send` 開關（已經是
   `external`）。
3. 其餘名單：產出整齊的 CSV／報表（重用 runs router 的 `leads.csv` 和 `report.pdf`），讓
   使用者手動應徵。

---

## 7. 推出計畫（每項一個 PR）

> **第一步已有詳細設計：** [remote-boards-apply-design.zh-TW.md](remote-boards-apply-design.zh-TW.md)
> 涵蓋 PR 1–2（遠端求職網 + 職務類型篩選），另外加上雇主解析器，能把大約四分之一的求職網
> 名單變成可自動應徵的職缺。

| # | PR | 規模 | 價值 |
|---|---|---|---|
| 1 | 在 `ats_common` 做 `employment_type` + `remote_scope` 正規化與篩選，接到 `ats_apply`／`greenhouse_apply`；使用 Remotive 的 `job_type` | S–M | 所有已支援的 ATS 求職頁都能篩約聘／兼職 |
| 2 | 新來源 `himalayas`、`jobicy`、`arbeitnow`（+ canary、fixture、eval） | M | 多出大量全球遠端職缺，全部走現有應徵流程 |
| 3 | LinkedIn `f_JT` + Seek／JobStreet 工作類型 + 對應到 104 `part_time` | S | 快速應徵平台也能找兼職／約聘 |
| 4 | 在 `ats_common` 加約聘問題的回答規則（費率、每週工時、時區重疊、承包者身分）+ 新的個人資料欄位（`hourly_rate`、`weekly_hours`、`timezone`） | M | 減少因約聘特有問題被跳過的職缺 |
| 5 | 把 `freelancer_bids` 重構出 `proposal_common`（行為不變） | M | 之後加更多接案平台的基礎 |
| 6 | Upwork 提案：搜尋 + 起草（只在 API 允許且開關打開時才送出） | M–L | 最大的接案市場 |
| 7 | 手動名單後續處理：排序、起草 Email + 客製履歷、匯出 CSV | M | 善用目前找到但沒有處理的名單 |

依照 PR 系列的命名慣例，標題可以是
`part-time/contract/remote - part <n> - <summary>`。

---

## 8. 風險與防護

- **服務條款。** 優先用官方 API 和 RSS。不要爬禁止爬取的網站（Indeed、Glassdoor、
  FlexJobs）。Upwork 這類平台會封鎖大量寄送制式提案的帳號：維持**只用事實、不適合就
  SKIP** 的起草方式，並壓低每日上限。
- **會花錢。** Upwork Connects 和 Freelancer 出價額度都要錢。送出一律需要主動開啟、有
  上限，並記錄在 ledger。
- **「遠端」≠「能雇用我」。** 用 `remote_scope` 篩選，並誠實回答工作許可問題
  （`authorized_countries`、`needs_sponsorship`）。對人不在當地的求職者來說，承包者職位
  通常才是實際可行的路。
- **詐騙。** 兼職和遠端職缺容易出現假職缺（先收費、「付費培訓」、只用通訊軟體聯絡）。
  在寄出 Email 應徵前，加一個簡單的黑名單／LLM 檢查。
- **網站改版。** 每個新來源都有唯讀的 canary，API 一變，隔天晚上就會發現，而不是默默
  變成零筆。
- **先 dry run。** 所有新的應徵／送出開關都是 `side_effects="external"` 並設定
  `safe_overrides`，所以 MCP／token 請求一律只能 dry run。

---

## 9. 待決定的問題

1. 最重要的是哪種：**約聘**、**兼職**，還是**接案專案**？這會決定先做 PR 2（來源）還是
   PR 6（Upwork）。
2. 個人資料欄位要填的目標**時薪／日薪**和**每週工時**？
3. 可以接受申請 Upwork 帳號和 API 金鑰嗎？（需要 Upwork 審核。）
4. 做完全球求職網之後，哪個地區值得做專屬來源：日本（業務委託）、歐洲（freelancermap／
   Malt），還是東南亞？

---

## 資料來源（2026 年 12 月查證）

- Himalayas 遠端職缺 API：<https://himalayas.app/docs/remote-jobs-api>、<https://himalayas.app/api>
- Jobicy API／RSS：<https://jobicy.com/jobs-rss-feed>
- Arbeitnow 求職板 API：<https://www.arbeitnow.com/blog/job-board-api>
- Upwork 開發者文件（GraphQL）：<https://www.upwork.com/developer/documentation/graphql>
- repo 內現有文件：[ats_apply.md](ats_apply.md)、[freelancer_bids.md](freelancer_bids.md)、
  [seek_apply.md](seek_apply.md)、`src/jobapply/tools/ats_sources.py`（2026 年 11 月實測）
