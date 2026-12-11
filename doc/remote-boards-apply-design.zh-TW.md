# 全球遠端求職網：設計與實作計畫

[English](remote-boards-apply-design.md) · **繁體中文**

> **狀態：** 設計完成，可以開始實作。本 PR 不改程式碼。
> **上層文件：** [part-time-contract-remote-jobs.zh-TW.md](part-time-contract-remote-jobs.zh-TW.md)，
> 本文是其中的第一步（§3.1「遠端求職網」，即該文 §7 的 PR 1–2）。
> **目標：** 從全球遠端求職網找出**遠端、兼職、約聘**職缺，並**透過現有的 `ats_apply` 流程**
> 盡量自動應徵。

---

## 1. 為什麼從這裡開始

- **容易讀取。** 範圍內每個網站都有免費的公開 JSON API，不用金鑰、不用登入。
- **新程式很少。** `ats_apply` 已經有探索來源的插入點（`tools/ats_sources.py`）和負責應徵
  的 adapter。新增一個網站就是一個函式。
- **三種職務類型都涵蓋。** 這些網站會標示每個職缺是全職、兼職、約聘或接案，所以兼職／
  約聘篩選幾乎是免費得到的。
- **全球適用。** 不像 104、Seek、JobStreet 只綁一個國家。

---

## 2. 各網站實際回傳什麼（2026-12-11 實測）

| 網站 | Endpoint | 分頁 | 職務類型欄位（實際看到的值） | 可雇用地區欄位 | 應徵連結 |
|---|---|---|---|---|---|
| **Himalayas**（新） | `GET himalayas.app/jobs/api/search?q=…&employment_type=…&worldwide=…` | `page=`（每頁 20 筆） | `employmentType`：`Full Time`、`Part Time`、`Contractor`、`Temporary`、`Intern`、`Volunteer`、`Other` | `locationRestrictions`（國家）、`timezoneRestrictions`（UTC 時差） | 只連回 Himalayas。職缺頁面對程式回 **403** |
| **Jobicy**（新） | `GET jobicy.com/api/jobs?count=…&tag=…&geo=…`（`/api/v2/remote-jobs` 已標為「legacy」） | `nextCursor` | `jobType`／`jobTypeSlugs`：`full-time`、`part-time`、`contract`、`freelance`、`internship` | `jobGeo`（`UK`、`Anywhere`…） | 連回 Jobicy |
| **Arbeitnow**（新） | `GET arbeitnow.com/api/job-board-api?page=…` | `page=`（每頁 300 筆，每小時更新） | `job_types`：英／德／法文的自由文字（見 §4.2） | `remote`（true／false）、`location` | 連回 Arbeitnow。只有 **約 2 %** 的內文提到 ATS |
| **Working Nomads**（新，之後做） | `GET workingnomads.com/api/exposed_jobs/` | 無（最新約 40 筆） | 無 | `location`（自由文字） | `/job/go/<id>` 會 **302 轉址到雇主**：40 筆中 0 筆是 ATS，大多是人力派遣公司 |
| **Remotive**（已有） | `GET remotive.com/api/remote-jobs?search=…` | 無 | `job_type`：`full_time`、`part_time`、`contract`、`freelance`…（**目前沒用到**） | `candidate_required_location`（`Worldwide`…） | 連回 Remotive |
| **Remote OK**（已有） | `GET remoteok.com/api` | 無 | 無（沒看到類型標籤） | `location` | `apply_url` 連回 Remote OK |

**這代表什麼：** 遠端求職網很擅長**找到**職缺、**標示類型**，但幾乎從不給雇主的應徵連結。
目前這些職缺全都變成 `manual[]` 名單。§5 加上「找出雇主」的機制，讓其中很多變成可以
自動應徵的職缺。

**各網站的使用條款**（寫在 API 回應裡）：

- 要附上原職缺連結，並註明來源網站（所有網站）；
- 不要把職缺轉貼到其他求職網（Remotive、Himalayas）；
- Jobicy：應徵按鈕應該指向原始職缺網址；
- Arbeitnow：免費 API，「請勿濫用」；商業用途需付費協議。

我們只拿這些職缺幫一位使用者應徵，絕不重新發布。每筆手動名單都保留指向原網站的
`source_url`。

---

## 3. 範圍

**包含：**

1. 新的探索來源 `himalayas`、`jobicy`、`arbeitnow`（之後再加 `workingnomads`）。
2. 每筆來源職缺都有正規化的**職務類型**與**遠端範圍**。
3. `ats_apply` 新增兩個篩選：`employment_types` 與 `remote_scope`。
4. **雇主解析器（employer resolver）**：把求職網上的職缺對應到雇主 ATS 上的同一個職缺。

**不包含（上層文件的後續步驟）：** LinkedIn `f_JT`、Seek 工作類型、Upwork 提案流程、
約聘專用的篩選問題回答、起草 Email 應徵。

**不新增工作類型。** 全部放進 `ats_apply`。它已經是 `side_effects="external"`，並設定
`safe_overrides={"dry_run": True, …}`，所以 MCP／token 執行一律只能 dry run。

---

## 4. 設計

### 4.1 放在哪裡

```
ats_apply payload: sources="himalayas, jobicy, remotive"  employment_types="contract, part_time"
                   remote_scope="worldwide, asia"          keywords / location（不變）
        │
        ▼
ats_sources.collect()                               ← 既有
  ├─ himalayas_source / jobicy_source / arbeitnow_source / remotive_source / …
  │     └─ 解析 → Listing{title, company, company_slug, location, url, html,
  │                        apply_url, employment_types[], remote_scope[]}
  ├─ _board_jobs()：關鍵字 + 地點比對               ← 既有
  │                + employment_types + remote_scope   ← 新增（§4.3）
  │                + 把內文中的 ATS 連結導向 adapter   ← 既有
  └─ resolve_employers(手動名單)                    ← 新增（§5）
        ├─ 命中 → BoardRef(platform, token, job_id) → refs（自動應徵）
        └─ 沒中 → 留在 manual[]（附類型與範圍）
        │
        ▼
ats_apply_tool._discover() → adapters → 規劃 → 填表 → 送出（預設 dry_run）   ← 既有
```

### 4.2 正規化的職務類型

一組統一的值，定義在 `ats_common.py`，跟 `ROLE_ALIASES` 放一起：

```
full_time | part_time | contract | freelance | internship | temporary | other
```

| 網站的值（實測看到） | → |
|---|---|
| Himalayas `Full Time` · Jobicy `full-time` · Remotive `full_time` · Arbeitnow `Full Time`、`Full-time`、`fulltime permanent`、`Perm - Full-time`、`Employee / Full-Time`、`Unbefristeter arbeitsvertrag`、`Cdi - …` | `full_time` |
| Himalayas `Part Time` · Jobicy `part-time` · Remotive `part_time` · Arbeitnow `Part Time`、`parttime permanent`、`parttime fixed term`、`Werkstudent`、`working student` | `part_time` |
| Himalayas `Contractor` · Jobicy `contract` · Remotive `contract` · Arbeitnow `Contract`、`fulltime fixed term`、`parttime fixed term` | `contract` |
| Jobicy `freelance` · Remotive `freelance` · Arbeitnow `freelance`、`Selbstständiger / freelancer` | `freelance` |
| Himalayas `Intern` · Jobicy `internship` · Arbeitnow `internship`、`Intern`、`apprenticeship` | `internship` |
| Himalayas `Temporary` | `temporary` |
| Arbeitnow 只表示資歷的標籤（`Entry`、`Experienced`、`berufserfahren`、`Mid`、`Manager`、`teamleitung`、`Student college`） | 忽略（不是類型） |

規則：

- 一筆職缺可以有**多個**類型（Arbeitnow 的 `parttime fixed term` = 兼職 + 約聘）。
- 網站沒給類型或給錯時，**職稱裡的字會補上類型**：職稱中有 `Contract`、`Contractor`、
  `Freelance`、`Part-time`、`Part Time`、`Internship`。（Remotive 把「Inside Sales
  Contractor」標成 `full_time`。）
- **完全不知道類型**（Remote OK、Working Nomads、部分 Arbeitnow）：`employment_types=[]`，
  顯示為 `unknown`。

### 4.3 兩個新篩選

`ats_apply` 新增的 payload 欄位（在 `spec.py` 宣告成 `Field`，所以通用表單會自動顯示，
不用寫 UI 程式）：

| 欄位 | 範例 | 意思 |
|---|---|---|
| `employment_types` | `contract, part_time` | 職缺的類型**任一個**在清單中就保留。空白 = 不限類型。 |
| `remote_scope` | `worldwide, asia, taiwan` | 職缺能在這些地方雇用才保留（見下方）。**預設空白 = 不檢查**；範例只是欄位提示。 |
| `include_unknown_type` | 勾選框，預設**開** | 保留類型不明的職缺。關閉 = 丟掉。 |

**遠端範圍檢查。** 職缺的範圍取自 Himalayas `locationRestrictions`、Jobicy `jobGeo`、
Remotive `candidate_required_location`，以及 Remote OK／Arbeitnow／Working Nomads 的
`location`。符合的條件：

- 範圍是空的，或寫著 `Worldwide`、`Anywhere`、`Global`（一律符合），**或**
- 套用別名後，`remote_scope` 任一項是它的子字串：`asia` 對應 `APAC`、`Asia-Pacific`；
  `europe` 對應 `EU`、`EMEA`；`americas` 對應 `LATAM`、`North America`。

篩選放在 **`_board_jobs()` 裡面**，所以既有的所有來源也一起受惠。篩選**只套用在來源
職缺**。使用者自己貼上的求職頁或職缺網址不會依類型篩選（ATS 端的職務類型是之後的步驟）。

> **順便要修的問題。** `_board_jobs()` 比對時用的是 `j["location"] or "remote"`，所以地點
> 空白的職缺會被當成「遠端」。Arbeitnow 有很多地點空白的**實體辦公**職缺（300 筆中 287 筆
> `remote: false`）。Arbeitnow 的解析器必須自己設定地點：只有 `remote` 為 true 時才用
> `"Remote"`，否則用真實地點或 `"Germany"`。

### 4.4 新來源

每個大約 30 行加上解析器，註冊在 `SOURCES` 和 `_ALIASES`。

| 來源 | 每次執行的請求數 | 搜尋方式 |
|---|---|---|
| `himalayas` | ≤ 5 個關鍵字 × ≤ 2 頁（每頁 20 筆）。`employment_types` 只有一個值時，會以 `employment_type=` 送出 | `q=<關鍵字>`。沒有關鍵字 → 一頁不篩選的結果 |
| `jobicy` | ≤ 5 個關鍵字，每個 `count=50` | `tag=<關鍵字>`（`remote_scope` 指定單一地區時加 `geo=`） |
| `arbeitnow` | 第 1–2 頁（≤ 600 筆），沒有搜尋參數 | 只在本地比對關鍵字 |
| `workingnomads`（PR 4） | 1 次請求 | 本地比對。符合的職缺會讀取 `/job/go/` 的轉址（不跟隨）取得雇主網址，再交給 `detect_ats` |

全部沿用既有模式：來源失敗只變成警告，不會報錯；固定的小額請求預算；手動名單連回原網站。

### 4.5 結果的變化

- `manual[]` 每筆多了 `employment_types`、`remote_scope`，解析成功時再加
  `resolved: "greenhouse:6sense"`。
- 新的計數：`filtered_by_type`、`filtered_by_scope`、`resolved_count`。
- `summary` 多一句，例如「… 40 筆求職網名單中有 12 筆在雇主的 ATS 上找到」。

---

## 5. 雇主解析器

**問題：** 遠端求職網不給雇主的應徵連結，所以目前這些職缺無法自動應徵。

**想法：** 大多數雇主會在自己名下的公開 ATS 求職頁刊登同一個職缺。找到那個求職頁，再確認
它真的有**這個**職缺。

### 5.1 步驟（篩選後，對每筆手動名單）

1. **從公司產生候選 token**：用網站給的 `companySlug`（Himalayas、Jobicy），否則把公司名
   轉小寫並去掉非英數字（`Grafana Labs` → `grafanalabs`）。
2. **先查本地快取**：在掃描腳本已經產生的求職頁快取（`data/ats_boards.json`、
   `data/greenhouse_boards.json`）裡找這個 token。不用連網。
3. **快取沒有就即時探測**：用這個 token 依序呼叫既有 adapter 的 `discover()`：
   **Greenhouse、Lever、Ashby、Workable、Recruitee、Teamtailor**，找到第一個求職頁就停。
   每個 adapter 遇到 **404 = 沒有求職頁** 本來就會報錯；連線錯誤（不存在的
   `<token>.recruitee.com`／`.teamtailor.com` 子網域）也算沒中。不用寫新的 HTTP 程式：這些
   就是 `ats_apply` 本來就在用的唯讀呼叫。
4. **交叉確認**：只有當求職頁上有一個職缺的**正規化職稱完全相同**時才採用，然後產生
   **指定職缺**的 `BoardRef(platform, token, job_id)`。否則名單維持手動。
5. 這個 ref 以 `sourced` 身分加進 `refs`，所以仍會經過關鍵字與地點篩選、已應徵紀錄，以及
   「寧可跳過也不亂猜」的回答規則。

### 5.2 為什麼一定要比對職稱

光靠 token 可能對到**同名的另一家公司**。這跟 `email_collect` 要防的錯誤一樣：Maps 對查不
到的公司會回傳附近隨便一家。token 相符但職稱不同的，**絕對不**應徵。這條規則必須保留。

### 5.3 實測命中率（2026-12-11 即時測試）

| 步驟 | 結果 |
|---|---|
| 只用本地快取（Greenhouse + Workday），公司名完全相同，來自 5 個網站共 262 家公司 | 47 家對到快取中的求職頁（**18 %**） |
| 即時探測 Greenhouse／Lever／Ashby，45 家公司 | 13 家有求職頁（**29 %**） |
| … 而且求職頁上有**相同職稱** | **45 家中 11 家（24 %）** |

也就是說，**大約每四筆遠端求職網名單就有一筆變成可自動應徵的職缺**。目前這個數字趨近於零。

### 5.4 預算與快取

- 每次執行**最多探測 30 家公司**（6 個平台，≤ 180 次 GET），間隔 0.3 秒，遇到 429／403 就提早停止
  （那是限流，不是網站改版）。
- 結果存在一個小的**解析快取**（`data/ats_resolver.json`，已被 git 忽略）：命中保留 7 天，
  沒中保留 30 天。之後的執行不會重新探測已知沒中的公司。
- 關閉開關：payload 欄位 `resolve_employers`（勾選框，預設開），以及環境變數
  `ATS_RESOLVER_ENABLED=0`。
- 之後如果需要：SmartRecruiters／Workday（它們的 token 很少等於公司名），以及名稱變體
  （`-inc`、`hq`、`labs`）。

---

## 6. 安全

| 疑慮 | 處理方式 |
|---|---|
| 不小心真的送出 | 不變：`ats_apply` 仍是 `external`，預設 `dry_run=True`，MCP／token 強制 dry run |
| 對錯雇主 | §5.2 的職稱比對。解析出的職缺仍要遵守所有 ATS 回答規則 |
| 網站條款 | 只唯讀使用 API、預算很小、每筆名單都附原站連結、絕不重新發布 |
| 對雇主大量投遞 | 既有的紀錄 + `max_applications`／`max_per_board` 上限照常生效 |
| 限流 | 403／429 會讓該來源或解析器在本次執行停止，並給出警告 |

---

## 7. 測試

- **Fixture：** 在 `tests/fixtures/ats/` 放裁剪過的**真實**回應（`himalayas_search.json`、
  `jobicy_jobs.json`、`arbeitnow_page1.json`、`workingnomads.json`），Email 改寫成
  `@example.com`，跟既有的做法一樣。
- **單元測試（`tests/unit/test_ats_sources.py`）：** 每個解析器；類型對照表（§4.2 的每個值）；
  從職稱推斷類型；遠端範圍比對與別名；Arbeitnow 實體辦公／地點空白的情況；來源請求預算。
- **解析器（新的 `tests/unit/test_ats_resolver.py`）：** 快取命中；即時命中且職稱相同 →
  指定職缺的 ref；即時命中但沒有相同職稱 → 維持手動；所有平台都 404 → 快取為沒中；429 →
  停止探測；`ATS_RESOLVER_ENABLED=0`。
- **用假 client 的端到端測試：** 一筆 Himalayas 約聘職缺 → 解析到 Lever 職缺 → 出現在
  `ats_apply` 候選中；一筆全職職缺被 `employment_types` 濾掉。
- **即時測試：** `scripts/ats_live_smoke.py` 新增 `--sources himalayas,jobicy` 的 dry-run
  案例（絕不送出）。
- **Canary（已決定：保持簡單）。** 這個系列不寫新的 canary 程式，既有的 `ats_apply` canary
  （Lever 應徵表單）維持不變。求職網 API 改版時會從三個地方看出來：(a) 執行結果出現
  `"<source>: source unavailable"` 警告；(b) 更新解析器時 fixture 測試會失敗；(c)
  `ats_live_smoke.py` 的 `--sources` 案例。只有在某個來源「默默壞掉」（回傳 0 筆卻沒有
  錯誤）時才重新考慮。

---

## 8. 實作計畫

PR 標題依照系列格式：`remote boards - part <n> - <summary>`。

| PR | 內容 | 完成條件 |
|---|---|---|
| **1. 來源** | `himalayas_source`、`jobicy_source`、`arbeitnow_source`（+ 別名、fixture、測試）；`Listing` 加上 `employment_types` 與 `remote_scope`（只解析，還不篩選）；修正 Arbeitnow 地點；更新 `sources` 說明文字與 `doc/ats_apply.md` | 用 `sources=himalayas,jobicy,arbeitnow` dry run 會回傳附類型與範圍的手動名單；所有測試通過 |
| **2. 篩選** | 在 `ats_common` 做類型對照 + 職稱推斷；新增 `employment_types`、`remote_scope`、`include_unknown_type` 欄位；篩選放進 `_board_jobs()`（Remotive／Remote OK／WWR／HN 也一起受惠）；使用 Remotive `job_type`；新的計數 | `employment_types=contract` 時，每個來源都只留下標為約聘的職缺 |
| **3. 雇主解析器** | `tools/ats_resolver.py`：快取 → 探測 → 職稱比對 → 指定職缺的 `BoardRef`；`resolve_employers` 欄位 + 環境變數開關；`data/ats_resolver.json`（git 忽略）；`resolved_count` | 即時 dry run 時，篩選後的名單 ≥ 15 % 變成候選，而且沒有任何一筆在職稱不完全相同時被解析 |
| **4. Working Nomads + 收尾** | `workingnomads_source`（讀取轉址）；即時測試案例；用真實資料調整地區別名；更新文件（英文 + 繁中） | 來源可用且有文件；smoke test 通過 |

如果 review 偏好，PR 1 和 PR 2 可以合併。PR 3 不依賴 PR 2。

---

## 9. 決定事項（2026-12-11）

| # | 問題 | 決定 |
|---|---|---|
| 1 | `include_unknown_type` 預設值 | **開。** 類型不明的職缺保留，顯示為 `unknown`。 |
| 2 | PR 3 解析器支援的平台 | **Greenhouse、Lever、Ashby、Workable、Recruitee、Teamtailor**，全部透過既有 adapter 的 `discover()`（§5.1）。 |
| 3 | `remote_scope` 預設值 | **以容易實作為主：** 預設**空白**（不檢查）。比對只用子字串 + 一張小的內建別名表（§4.3：`worldwide`／`anywhere`／`global` 一律符合；`asia`↔`APAC`；`europe`↔`EU`／`EMEA`；`americas`↔`LATAM`／`North America`）。不做各國預設組合。表單提示文字顯示 `worldwide, asia, taiwan`。 |
| 4 | Canary | **不寫新的 canary 程式**（§7）。靠來源警告、fixture 測試和即時 smoke 案例。 |

---

## 10. 實作狀態（2026-12-11）

| 部分 | PR | 狀態 |
|---|---|---|
| 1. 來源：Himalayas、Jobicy、Arbeitnow | #167 | 已合併 |
| 2. 職務類型 + 遠端範圍篩選 | #168 | 已合併 |
| 3. 雇主解析器 | #169 | 已合併 |
| 4. Working Nomads | #170 | 已合併 |

四個 PR 已於 2026-12-11 依序合併進 `main`。每個都有單元測試，也有端對端整合測試
（`tests/integration/test_remote_boards.py`：用真的 executor 和 flow，只有網路是假的）。

**跟設計不同的地方與原因**（都是實際打 API 測試時發現的）：

| 項目 | 設計 | 實作 |
|---|---|---|
| Jobicy endpoint | `/api/v2/remote-jobs` | `/api/jobs`：v2 現在會回傳「legacy，請遷移」的通知 |
| 伺服器端類型篩選 | 只有 Himalayas、只送一種類型 | Himalayas（`employment_type=`，逗號分隔）**和** Jobicy（`type=`，每種類型一次請求）。Jobicy 對 `freelance`／`temporary` 回 HTTP 400，所以這兩種改用一次不篩選的請求，再在本地篩選。實測：Himalayas 的約聘／兼職名單從 19 筆變 75 筆，Jobicy 從 5 筆變 34 筆 |
| 名單內容 | `employment_types` | 同時保留網站原本的標籤（`job_types`，原文）與正規化的 `employment_types`（`[]` = 不明）。Seek／JobStreet 的 `workTypes` 和 HN 貼文標題也會判斷類型 |
| 解析器預算 | 30 家公司、180 次查詢 | 30 家公司、**120 次查詢**（最差約 2 分鐘），名單最多的公司先查 |
| 解析器探測方式 | 所有 token × 6 個平台 | Greenhouse／Lever／Ashby 試兩種拼法，Workable／Recruitee／Teamtailor 只試緊湊拼法（沒中時 9 次查詢，而不是 12 次） |
| 限流 | 整次執行停止探測 | 只在本次執行中**跳過該平台**。**每次實測 Workable 都會限流（HTTP 429）**，全部停止的話什麼都解析不到。沒中的結果會連同沒問到的平台（`unasked`）一起快取，下次只問那些平台 |
| Working Nomads | 讀取轉址 | 每次最多讀 20 筆符合的職缺。不是 ATS 的雇主頁面會變成名單的 `url` |
| 測試 | 解析器開啟 | 測試時**關閉解析器**（`tests/conftest.py`），所以沒有測試會連網或寫入 `data/` |

**實測結果：**

- **解析器：** 142 筆名單、114 家公司（Himalayas + Jobicy + Remotive + Remote OK，軟體類關鍵字）。第 1 次解析出 **21 筆（15 %）**；第 2 次沿用快取，**29 筆（20 %）**。找到的求職頁大多在 Greenhouse（光 Canonical 就解析了 7 筆）。
- **遠端約聘／兼職職缺大多只限一個國家**（通常是美國），所以 `remote_scope` 會大幅縮小結果。
- **Working Nomads：** 轉址導向的是人力派遣公司，不是 ATS（40 筆中 0 筆）。

**過程中發現並修正的 bug（#168）：** `ats_common.py` 檔案後面本來就有一個模組層級的
`_ANYWHERE`（回答規則用的地區規則，包含 `apac|asia`），它蓋掉了遠端範圍比對自己的版本，
導致 Asia／APAC 的職缺符合任何 `remote_scope`。已改名為 `_SCOPE_ANYWHERE`，並用實測的
範圍字串加上回歸測試。

**合併前在 code review 中修正的問題**（CodeRabbit、coldtea-pr-lens 與 Claude Code review）：

| 部分 | 問題 | 修正 |
|---|---|---|
| 1 | Himalayas 一頁 20 筆裡只要有一筆沒網址，就不會抓下一頁 | 改用原始的每頁筆數判斷 |
| 1 | 部分 Arbeitnow 職缺描述是編碼過的 HTML（`&lt;a href=…&gt;`），讀不到裡面的申請連結 | 先解碼再找連結 |
| 2 | 地點只寫 `Remote` 時會變成 `remote_scope=["Remote"]`，任何範圍篩選都把它刪掉 | 只寫 remote 的地點視為「沒寫」 |
| 2 | Himalayas 只篩 `freelance` 會一筆都沒有：送出的是 `Contractor`，回來後又被本地篩選刪掉 | 網站沒有的類型就不在伺服器端篩，改在本地篩 |
| 2 | 要進辦公室的 HN 貼文和 Seek／JobStreet 職缺，反而通過了遠端範圍篩選 | HN 標題寫 onsite／hybrid、又沒寫 remote 的視為到場；Seek 職缺除非寫 remote／work from home，否則視為到場 |
| 2 | Arbeitnow 遠端職缺的公司所在城市被當成可受雇的地區 | 城市只放在地點文字裡 |
| 3 | 被解析到雇主頁面的職缺，如果雇主那邊沒選上（列表失敗或地點不符），會從結果裡整個消失 | 放回 `manual[]`，並寫明原因 |
| 3 | 快取裡一筆壞資料（`"at": null`）會讓整個 run 失敗；同一個 process 跑兩個 run 可能把快取檔寫壞 | 改成警告；暫存檔名加上 thread id |
| 3 | 探測期間完全沒有 log，按中止要等整個預算跑完 | 每查一間公司寫一行 log |
| 4 | 同一個雇主頁面（人力派遣公司）背後的多個職缺被合併成一筆 | 改用「連結 + 職稱」去重 |
| 4 | 轉址到雇主整個招募頁面時，會把上面所有符合的職缺都排進去申請 | 只申請轉址到單一職缺的情況 |

**合併後的實測（2026-12-11，dry run，沒有送出任何申請）：**

- `scripts/ats_live_smoke.py`：四個新來源都正常（Himalayas 40 筆、Jobicy 18 筆、Arbeitnow 100 筆、Working Nomads 11 筆）。Greenhouse、Lever、Ashby 的表單都能準備好。三個失敗在這次之前就存在：Workable 回 HTTP 429（HN 失敗也是因為它的職缺在 Workable 上），JobStreet SG 回 HTTP 403（被擋爬蟲）。
- **解析器端對端實測，用真的瀏覽器**（Himalayas + Jobicy + Remotive + Remote OK，軟體類關鍵字，`max_applications=3`）：
  - **192** 筆名單中有 **27** 筆（14 %）在雇主自己的 ATS 找到：Greenhouse（Canonical、Affirm、GitLab、Twilio、PubNub、Cloudbeds）、Lever（Xsolla）、Ashby（Fin）、Recruitee（Kodland）。共查詢 120 次，約 2 分鐘；Workable 回 429 後就跳過了。
  - 27 筆都走正常的申請流程。**用真的瀏覽器準備好 2 份申請**（都在 Ashby，Fin 的職缺），**沒有送出任何一份**。
  - 另外 25 筆被跳過。大多是因為有回答規則答不出來的必填題，這符合「答不出就跳過、不亂猜」的原則；另有 1 筆已經在 Greenhouse 的申請紀錄裡。
  - **結論：** 解析器可以用。現在限制自動申請數量的是「答得出多少題」，而不是找不找得到職缺。

