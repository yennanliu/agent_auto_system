# MCP Server — 系統設計（選項 A：架在 REST API 之上的薄層 server）

> **狀態：** 方向已定，設計待審 · **日期：** 2026-11-28 · **修訂：** 2026-12-04
> **2026-12-04 修訂：** v1 範圍縮小為**只讀 + 安全模式**。透過 API 的真實送出（非 dry run）
> 移到 Phase 2（§4.4.2、§12）。另外：改用 Alembic migration（§4.5、§5）、副作用表補上
> `seek_apply`（§4.3）、嚴格驗證允許 `llm_*` key（§4.2）、`DESKTOP_MODE` 注意事項（§8.1）、
> `Job.source`（§4.7）、投遞類型的專屬摘要（§4.6）、`wait_for_run` 的長時間 run 指引（§6）。
> **2026-12-07 修訂（review 後）：** `ats_apply` 的安全模式另外要求
> `create_workday_accounts: false`（§4.3）；`max_retries` 列為保留 key（§4.2）。
> 實作指南：[mcp-howto.zh-TW.md](mcp-howto.zh-TW.md)。
> **English version:** [mcp-server-design.md](mcp-server-design.md)
> **相關文件：** [可行性評估](mcp-server-feasibility.zh-TW.md) ·
> [實作計畫](mcp-server-implementation.zh-TW.md)

---

## 1. 背景

[可行性評估](mcp-server-feasibility.zh-TW.md)選定**選項 A**：一個獨立的 MCP server 行程，
透過 HTTP 以個人 API token 呼叫既有的 FastAPI app。它**不會** import flow、crew、tool，也不碰資料庫。

本文件定義元件、介面契約、資料模型、安全模型與失敗行為。
[實作計畫](mcp-server-implementation.zh-TW.md)再把它拆成多個 PR。

## 2. 目標與非目標

**目標**

| # | 目標 |
|---|---|
| G1 | MCP host（Claude Code、Claude Desktop 等）可以探索、描述、執行、觀察、取消並檢視自動化。 |
| G2 | 每個由 MCP 觸發的 run 都走與 UI 點擊**完全相同的執行路徑**：`launch_run` → 併發閘門 → executor → validator → evaluator。 |
| G3 | 套用相同權限：每位使用者的 allowlist、全域停用的自動化、run / job 擁有權。 |
| G4 | **v1：完全無法透過 API 執行對外副作用（投遞 / 寄送 / 送出）。** 這些類型的 token 請求一律由 REST server 強制改為安全模式（dry run）；真實送出仍是 UI 操作。Phase 2 可能加入經確認的途徑（§4.4.2）。 |
| G5 | LLM 讀到的結果一律帶有品質訊號（`validation_passed`、`eval_score`……），而且精簡到放得進 context window。 |
| G6 | 新增自動化**不需要改 MCP 程式碼**：工具對 `job_type` 是通用的，呼叫時才讀取目錄。 |

**非目標（v1）：** **透過 API 的真實送出（非 dry run）**（Phase 2）、遠端多使用者 MCP 託管
（選項 B）、編輯 cron 排程、admin 設定、檔案上傳（`profit_health_check`）、瀏覽器 session 登入、
自訂自動化編寫、串流 progress 通知、token 管理 UI（v1 改用 CLI 腳本，§4.1）、`custom_ui` 類型的
嚴格 schema（Phase 2）。

## 3. 架構

### 3.1 元件圖

```
┌──────────────────────────┐
│ MCP host                 │  Claude Code / Claude Desktop / 任何 MCP 客戶端
│ （LLM + 使用者核准介面） │
└────────────┬─────────────┘
             │ MCP over stdio（JSON-RPC）
┌────────────▼─────────────────────────────────────────────┐
│ aas-mcp（新行程：`python -m src.mcp_server`）            │
│  ├─ server.py   FastMCP app，註冊工具                    │
│  ├─ tools.py    8 個工具；參數檢查；預設 dry-run         │
│  ├─ client.py   httpx.AsyncClient（Bearer、逾時設定）    │
│  └─ format.py   錯誤 → 工具錯誤對應、文字呈現            │
│  無狀態 · 不連 DB · 不 import flow/crew                  │
└────────────┬─────────────────────────────────────────────┘
             │ HTTPS/HTTP + `Authorization: Bearer aas_…`
┌────────────▼─────────────────────────────────────────────┐
│ FastAPI app（既有，擴充）                                │
│  auth.current_user  ← 新增：Bearer token 路徑 + scope    │
│  /api/jobs, /api/jobs/{id}/run  ← 新增：payload 驗證     │
│                                  + 副作用防護            │
│  /api/automations/{type}/schema ← 新增                   │
│  /api/runs/{id}/summary         ← 新增（裁切後的檢視）   │
│  /api/tokens                    ← 新增（列出/撤銷）      │
│  （/api/runs/{id}/confirm       ← 僅 Phase 2）           │
│            │                                             │
│            ▼                                             │
│  launcher.launch_run(trigger="api") → 併發閘門 → executor│
│            → Flow → Crew → Tools → validator → evaluator │
└──────────────────────────────────────────────────────────┘
```

**規則：** 所有安全與權限判斷都放在 **REST server**。MCP server 只提供便利性（安全預設值、
等待、格式化）。用同一個 token 直接 `curl`，得到的保護完全相同。這點只適用於 **token** 請求；
它涵蓋不到的情況（`DESKTOP_MODE`、有 shell 的 agent）見 §8.1。

### 3.2 部署方式

| 情境 | MCP server 執行位置 | `AAS_BASE_URL` | 備註 |
|---|---|---|---|
| 本機開發（主要） | 開發者筆電，由 host 以 stdio 啟動 | `http://127.0.0.1:8000` | 與需要瀏覽器 session 的自動化在同一台機器 |
| 筆電 → 託管中的 app | 開發者筆電 | `https://<host>` | token 只能走 TLS；瀏覽器類自動化仍需在 host 上有 session |

MCP 行程本身不需在伺服器端部署任何東西。FastAPI 的修改隨一般 app 一起上線。

## 4. REST API 變更

### 4.1 個人 API token

- 格式：`aas_` + 32 bytes URL-safe 隨機字串（約 43 字元）。只在建立時顯示**一次**。
- 以 `sha256(token)` 儲存；明文不落地也不寫進 log。（高熵隨機 token 不需要 bcrypt；
  sha256 可以用索引做 O(1) 查詢。）
- `auth.current_user` 的判斷順序：**先看 Bearer header**，再看 session cookie，最後才是
  desktop mode。帶了 Bearer 但無效 → **401**，不能退回改用 cookie。
- 驗證成功後：設定 `request.state.api_token = <ApiToken>`，並更新 `last_used_at`（每分鐘最多一次）。
- 擁有者必須是啟用中的帳號；token 繼承擁有者的角色與 allowlist。**token 的權限永遠不會超過它的使用者。**

**Scope** 可以把 token 的權限縮到比使用者更小：

| Scope | 允許的操作 |
|---|---|
| `read` | 使用者本來就看得到的所有 `GET` 端點 |
| `run` | 建立 job、觸發 run、取消 run；`side_effects="external"` 類型**只能用安全模式** |
| `run:external` | **保留給 Phase 2**（§4.4.2）。v1 不發放；`create_api_token.py` 會拒絕。 |

Session（cookie）請求維持現狀：視為擁有所有 scope，也不經過副作用防護。UI 不受影響。

**v1 用 CLI 建立 token**，不做 UI 面板：`uv run python scripts/create_api_token.py
--user <username> --name laptop-claude --scopes read,run [--expires-days 90]` 只印出一次明文
token。它在 server 主機上直接存取 DB，所以不需要額外認證。
REST：`GET /api/tokens`（自己的 token：前綴、名稱、scope、最後使用時間）與
`DELETE /api/tokens/{id}`（撤銷）；admin 可以列出、撤銷任何人的 token。兩者都**需要
session**（token 不能列出或撤銷 token）。`POST /api/tokens` 端點與「API tokens」UI 面板
留到 Phase 2。

### 4.2 Payload 驗證與 schema 端點

`spec.payload_schema(job_type) -> dict | None` 產生 JSON Schema（draft 2020-12）：

| `Field.type` | JSON Schema |
|---|---|
| `text`、`textarea` | `string` |
| `url` | `string`，`format: uri` |
| `number` | `number`（依 `min`/`max` 加上 `minimum`/`maximum`） |
| `checkbox` | `boolean` |
| `select` | `string` + 由選項值組成的 `enum` |

`required` 來自 `Field.required`，預設值來自 `Field.default`，說明文字來自 `label` + `help`。
`custom_ui` 的 spec 則從選用的 `AutomationSpec.payload_model`（一個 Pydantic model，通常是
flow state model 的子集）取得 schema。spec 宣告之前，schema 為 `null`，payload 照舊接受。
自訂自動化（`custom:<slug>`）依它宣告的輸入建立 schema。

`POST /api/jobs` 與 `PATCH /api/jobs/{id}` 會用 schema 驗證 payload：

- **Token 請求：嚴格模式。** 型別、必填、範圍、enum 錯誤，**以及未知欄位**，都回 `422`，
  附上 `{path, message}` 清單，讓 LLM 能據此修正。
- **保留 key 一律允許。** UI 與 executor 都把模型選擇放在 payload 裡（`ui/js/jobs.js` 設定
  `payload.llm_provider` / `payload.llm_model`；`executor.py` 再把它們 pop 出來），executor 也會
  讀 payload 裡的 `max_retries`。因此 `payload_schema()` 會在**每個** schema 加上 `llm_provider`、
  `llm_model`（`string`）與 `max_retries`（`integer ≥ 0`），皆為選填，嚴格模式才不會拒絕它們。
  這份清單集中在一個常數 `payload_validation.RESERVED_PAYLOAD_KEYS`。
- **Pipeline 模板。** `pipeline` 步驟的值可能是 `{{steps.N.result…}}` 模板，要到執行時才解析。
  驗證步驟 payload 時，模板字串值不做型別檢查（Phase 2，與 `pipeline` schema 一起做）。
- **Session 請求：寬鬆模式（只記 warning）。** 所有 schema 錯誤（含未知欄位）都只記 warning，
  讓手寫的 UI 表單完全不受影響。等 log 顯示表單都乾淨後，session 才改成拒絕錯誤。
  *（依 #159 的實作；本稿原本連 session 的型別 / 範圍錯誤也回 `422`。）*

`GET /api/automations/{job_type}/schema` → `{job_type, name, desc, side_effects,
safe_overrides, schema, rubric, steps, browser}`。類型不存在、已停用或不在呼叫者的 allowlist
時一律回 `404`，避免透露有哪些類型存在。

### 4.3 副作用宣告（spec 為唯一事實來源）

`AutomationSpec` 新增欄位：

```python
side_effects: Literal["none", "external"] = "none"
# 讓 "external" run 變成無害（dry run）的 payload 值。None = 沒有安全模式。
safe_overrides: dict | None = None
```

| job_type | side_effects | safe_overrides |
|---|---|---|
| `linkedin_apply`、`tw104_apply`、`tasker_apply`、`greenhouse_apply`、`seek_apply` | external | `{"dry_run": true}` |
| `ats_apply` | external | `{"dry_run": true, "create_workday_accounts": false}`：Workday adapter 會在任何 dry-run 檢查**之前**就在每個雇主建立求職帳號 |
| `freelancer_bids` | external | `{"submit_bids": false}` |
| `email_sender`、`google_form_fill` | external | `None`（沒有安全模式，v1 無法透過 API 執行） |
| `pipeline` | *每次呼叫時推導*：任一步驟是 external 即為 external | 各步驟 overrides 的組合 |
| 其他所有類型、`custom:*` | none | — |

`email_collect` 維持 `none`。它的 SMTP `RCPT TO` 探測（`smtp_check`）會連到該網域的郵件伺服器，
但從不寄出信件，對商家而言是唯讀的。要知道的是，收件伺服器看得到這個探測；若在意，請設
`smtp_check=false`。

`test_spec_registry.py` 新增以下斷言：`external` ⇒ `resumable=False`；`safe_overrides` 的 key
存在於 flow 的 state model（非 `custom_ui` 類型如 `ats_apply` / `seek_apply` 則存在於 spec 的
`fields`）；任何 state 或 fields 含有 `dry_run` 或 `submit_*` 的 spec 都必須宣告為 `external`。
最後一項是 grep 層級的安全網（它本來就能抓到漏掉的 `seek_apply`）。

**一個概念，不是兩個。** `pipeline.repeat_safe(step_type)` 目前用 `resumable` 推導「重啟後這個
步驟能不能再跑一次」。有了 `side_effects` 後，它改成
`step_type != "pipeline" and spec.side_effects == "none" and spec.is_resumable(step_type)`，
副作用的知識只存在 spec 上。

### 4.4 副作用防護

#### 4.4.1 v1：只允許安全模式

防護在 `trigger_run`（`POST /api/jobs/{id}/run`）**以及** `create_job` / `update_job` 執行
（token 請求永遠存不進不安全的 job），**只針對 token 驗證的請求**：

```
spec.side_effects == "none"                 → 需要 scope `run`  → 啟動
payload ⊇ safe_overrides（安全模式）        → 需要 scope `run`  → 啟動
safe_overrides is None（沒有安全模式）      → 403 {code:"not_available_over_api"}
其他情況（真正的副作用）                    → 403 {code:"safe_mode_required"}
```

「payload ⊇ safe_overrides」指安全值必須**明確出現**在 payload 中。防護不依賴 flow 的預設值，
因為預設值可能會改。`pipeline` 會對每個步驟做這項檢查（§4.3）。

v1 **無法用 token 做真實送出**。要真的送出，使用者在 UI 打開那個 dry-run job，取消勾選
「Dry run」，然後在 UI 執行；UI 的 session 路徑不變。這樣 token 的影響範圍只到「能跑 dry run、
能讀結果」。

#### 4.4.2 Phase 2（延後）：經確認的真實執行

只在確實需要從 MCP host 做真實送出時才做。以下是備忘草案：

- Scope `run:external`（由 admin 授予）加上一次性的**確認 token**，由
  `POST /api/runs/{run_id}/confirm` 發出；只發給同一使用者、成功、`validation_passed`、以安全模式
  執行的 run。
- **真實 run 要綁定 dry run 的目標，而不只是綁定 payload。** 只靠 payload 雜湊不夠：真實 run
  會重新跑一次 discovery，而職缺板會變動，所以它投遞的職缺可能不是使用者審閱過的那些。因此
  經確認的真實 payload 會帶上 dry run 選中的目標（例如 `only_targets: [dry run 結果中的職缺 URL/id]`），
  每個投遞 flow 都遵守這份清單、跳過其他項目，雜湊也涵蓋它。這需要每個投遞 flow 做小幅修改，
  是 Phase 2 的主要成本。
- 時間窗縮短：dry run 後 2 小時內確認、token 15 分鐘內使用、只能用一次。
- 真人把關的那一步，是 MCP host 對 `destructiveHint=true` 的 `confirm_and_submit` 工具顯示的
  核准提示；更嚴格的 `MCP_CONFIRM_MODE=ui`（改在網頁 UI 核准）也是選項。

### 4.5 Run 稽核欄位

`Run` 新增兩個欄位，透過 **Alembic revision** 加入（`src/migrations/versions/0002_api_tokens.py`，
以 `uv run alembic revision --autogenerate -m "api tokens" --rev-id 0002_api_tokens` 產生）。
依 repo 規則，不在 `init_db()` 加任何東西，也不動 `baseline.py`；
`test_models_match_migration_head` 會檢查 model 與 revision 是否一致。

| 欄位 | 值 |
|---|---|
| `trigger` | `manual` · `schedule` · `resume` · `api` |
| `api_token_id` | 指向 `ApiToken` 的 FK，或 `NULL` |

`launch_run` 已經有 `trigger` 參數，但目前只寫進 log；現在也會寫進 row。
`request.state.api_token` 有值時，`trigger_run` 傳入 `trigger="api"`。UI 歷史可以顯示「API」
標籤，Analytics 也能依觸發來源拆分成本。`get_stats()` 仍維持單次 SQL；除非日後加上依觸發來源的
統計，否則這部分不需要改。

### 4.6 Run 摘要端點

`GET /api/runs/{run_id}/summary?log_tail=20&items=10` 回傳**有上限**的檢視（目標 < 8 KB）：

```json
{
  "run_id": 812, "job_id": 301, "job_type": "greenhouse_apply", "status": "success",
  "trigger": "api", "started_at": "…", "finished_at": "…", "duration_secs": 412.3,
  "quality": {"validation_passed": true, "validation_reason": null,
              "eval_score": 82, "eval_confidence": 0.8},
  "model": {"requested": "…", "served": "…", "fallback_used": false},
  "cost": {"usd": 0.04, "tokens_in": 12034, "tokens_out": 2210},
  "log_tail": [{"ts": "…", "msg": "…"}],
  "result": {"counts": {"applied": 0, "would_apply": 7, "skipped": 3},
             "items": [/* 主要清單的前 N 筆，長字串截到 300 字元 */],
             "truncated": true, "error": null},
  "safe_mode": true,
  "links": {"full": "/api/runs/812", "csv": "/api/runs/812/leads.csv"}
}
```

預設裁切規則是通用的：計算結果中每個 list 的筆數，保留最大那個 list 的前 `items` 筆，截斷字串，
並丟掉超過大小預算的 key。這段邏輯放在伺服器端，方便單元測試，也能共用。

**投遞類型在 v1 就有專屬的 `summarize(result) -> dict`**，不留到以後。投遞結果中最大的 list
通常是 `skipped`，若用「最大 list 的前 N 筆」，LLM 會看到十筆被跳過的職缺，真正重要的一筆都沒有。
投遞摘要會依結果類別統計筆數，並依優先順序填入 `items`：`applied` / `would_apply` → `failed` →
`skipped`（只列標題 + 原因）。六種投遞類型的結果都是 `ats_common` 的格式，所以共用一個 helper；
`freelancer_bids` 另有一個小的。

### 4.7 由 API 建立的 job

每次呼叫 `run_automation` 都會建立一個 `Job`。若不處理，LLM 很快就會讓 Jobs 列表和 Overview
塞滿一次性的 `mcp: …` 列。因此：

- 新欄位 `Job.source`：`ui`（預設）· `api`，token 請求設為 `api`。與 §4.5 同一個 Alembic revision。
- 呼叫者已擁有同 `job_type`、同標準化 payload 雜湊的 API job 時，`run_automation` 會**重用**它，
  不再建立重複的 job。
- Jobs 列表與 Overview 預設隱藏 `source="api"` 的 job，以「Show API jobs」開關切換；它們的 run
  仍會出現在 History（帶「API」標籤）與 Analytics。

## 5. 資料模型

```
ApiToken                                   Job（+ source str 預設 "ui"）
─────────────────────────                  Run（+ trigger str 預設 "manual"、
id            int PK                            + api_token_id int | None）
user_id       int FK user.id（索引）
name          str                          ConfirmationToken — 僅 Phase 2（§4.4.2）
token_hash    str UNIQUE（索引）
prefix        str（"aas_AbC1"）
scopes        str JSON list
created_at    datetime
last_used_at  datetime | None
expires_at    datetime | None
revoked_at    datetime | None
```

所有 v1 schema 變更（`ApiToken` 表、`Job.source`、`Run.trigger`、`Run.api_token_id`）都放在
**同一個 Alembic revision** `0002_api_tokens`。`init_db()` 照常以 `alembic upgrade head` 套用。
SQLite 與 PostgreSQL 都適用（SQLite 的加欄位走 Alembic batch mode）。

## 6. MCP 工具契約

所有工具都回傳**結構化內容**（JSON），外加一段簡短文字。每次 REST 呼叫都帶使用者的 token，
所以所有權限都由 REST server 強制。**v1 有 8 個工具**；`confirm_and_submit` 屬於 Phase 2。

| 工具 | 輸入 | 輸出 | 標註 |
|---|---|---|---|
| `list_automations` | — | `[{job_type, name, desc, side_effects, dry_run_only_over_mcp, ui_only, browser, has_schema}]`，只列出已啟用且被允許的類型 | readOnly |
| `describe_automation` | `job_type` | `/schema` 的回應 | readOnly |
| `run_automation` | `job_type`、`payload`、`name?` | `{run_id, job_id, status, safe_mode}` | —（僅安全模式） |
| `run_job` | `job_id` | 同上 | —（僅安全模式） |
| `get_run` | `run_id`、`log_tail?=20`、`items?=10` | `/summary` 的回應 | readOnly |
| `wait_for_run` | `run_id`、`timeout_s?=120`（上限 600） | `/summary` + `timed_out: bool` | readOnly |
| `cancel_run` | `run_id` | `{run_id, status}` | destructive（僅影響本地） |
| `list_runs` | `job_type?`、`status?`、`limit?=10`（上限 50） | `[{run_id, job_type, status, started_at, validation_passed, eval_score}]` | readOnly |
| *`confirm_and_submit`* | *`dry_run_run_id`* | *Phase 2（§4.4.2）* | *destructive、openWorld* |

行為說明：

- **v1 沒有任何工具會產生真實副作用。** 遇到 `external` 類型時，`run_automation` / `run_job`
  會在送出前**把 `safe_overrides` 合併進 payload**；沒有安全模式的類型（`email_sender`、
  `google_form_fill`）則直接拒絕。REST 防護（§4.4.1）強制同一規則，所以 MCP 端的合併只是便利功能。
- **從 dry run 結果到真實送出，是 UI 上的步驟。** 工具描述與 dry run 結果都會寫明：「要真的送出，
  請在網頁 UI 打開 job #N，取消勾選 Dry run 後執行。」結果中也附上該 job 的 UI 連結。
- **長時間的 run。** 投遞類 run 常要 10–30 分鐘，還可能先在 per-type 佇列中等待，比一次
  `wait_for_run`（上限 600 秒）還長。規則如下：
  - `run_automation` 在 run 建立後立即返回，附上 `status`（`pending` / `queued`）。
  - `wait_for_run` 每 2 秒輪詢一次 `/summary`（逐步放慢到 5 秒，2 分鐘後改為 15 秒），在 run
    進入終止狀態或超過 `timeout_s` 時返回。逾時**不算錯誤**：結果會帶 `timed_out: true`，以及最新
    進度（`log_tail`、部分筆數）。
  - `wait_for_run` 的描述會告訴模型：*瀏覽器 / 投遞類自動化不要一直重複呼叫 `wait_for_run`；
    把 `run_id` 回報給使用者，等使用者問起時再用 `get_run` 查詢。* 避免把回合與 token 花在輪詢上。
  - MCP progress 通知（來自 run log）仍是 Phase 2 項目。
- **工具描述**簡短，但一定涵蓋：「成功」的定義（`validation_passed`）、結果中的爬取文字是不可信
  資料、真實動作只能在 UI 執行。

### 6.1 錯誤對應

| REST 狀態 | MCP 結果（`isError: true`） | 訊息範例 |
|---|---|---|
| 401 | 認證錯誤 | 「API token 無效、過期或已撤銷：請用 scripts/create_api_token.py 建立新的」 |
| 403 `safe_mode_required` | 受防護 | 「透過 API 執行這個自動化只能是 dry run。真實送出請到網頁 UI。」 |
| 403 `not_available_over_api` | 受防護 | 「這個自動化沒有 dry-run 模式，只能從網頁 UI 執行。」 |
| 403 其他 / 404 | 無權限 | 「未知的自動化，或此使用者無權執行」（不洩漏細節） |
| 409 | 衝突 | 例如取消時「Run is not active」 |
| 422 | 驗證錯誤 | 原樣回傳 `{path, message}` 清單，讓模型修正 payload |
| 429 | 速率限制 | 「已達速率上限，請 N 秒後重試」 |
| 5xx / 連線錯誤 | 伺服器錯誤 | 「無法連線到 <base_url> 的 Agent Auto System：server 有在執行嗎？」 |

## 7. 關鍵流程

### 7.1 安全模式執行 → 等待 → 讀取

```
LLM          aas-mcp                    FastAPI                       executor
 │ run_automation(greenhouse_apply, P)  │                               │
 │───────────►│ P' = P ∪ {dry_run:true} │                               │
 │            │ POST /api/jobs (P')     │ schema 驗證（嚴格）           │
 │            │────────────────────────►│ assert_can_run、scope `run`   │
 │            │ POST /jobs/{id}/run     │ 防護：安全模式 ✓              │
 │            │────────────────────────►│ launch_run(trigger="api") ───►│ 排隊 → 執行
 │◄───────────│ {run_id, safe_mode:true}│                               │
 │ wait_for_run(run_id)                 │                               │
 │───────────►│ GET /runs/{id}/summary（輪詢）                          │
 │◄───────────│ status=success、quality{…}、result{counts, items}       │
```

### 7.2 Dry run → 真實送出（v1）

```
LLM ── run_automation(greenhouse_apply, P) ─► dry run 812，結果：would_apply 7
LLM ── 「找到 7 筆；要送出請在 UI 打開 job #301」 ─► 使用者
使用者 ── 網頁 UI：job #301 → 取消勾選 Dry run → Run（session 請求，不套用防護）
```

Phase 2 的經確認途徑（§4.4.2）會把最後一步換成 `confirm_and_submit`。

## 8. 安全模型

| 威脅 | 控制措施 |
|---|---|
| Token 外洩（shell 歷史、設定檔） | 有 scope、可撤銷、可設過期；v1 token 只能讀取與跑 dry run；明文只顯示一次；雜湊儲存；永不寫入 log（logging filter 遮蔽 `Authorization`） |
| 爬取內容中的 prompt injection 引導 LLM 投遞 / 寄信 | v1：無法透過 API 做到，因為 `external` 類型的 token run 只能是安全模式，沒有安全模式的類型一律拒絕（§4.4.1）。限制見 §8.1。 |
| LLM 陷入迴圈、大量觸發 run | 對 `POST /jobs/*/run` 做每個 token 的速率限制（預設每小時 30 次，`API_RUN_RATE_LIMIT`），加上既有的 per-type 佇列與全域上限；schema 的 `max` 限制 `limit` 類欄位 |
| 透過 token 提權 | token ⊆ 使用者：相同的 `assert_can_run` / 可見性檢查；token 不能列出 / 撤銷 token；使用者停用 ⇒ 其所有 token 失效 |
| 新端點的 CSRF | 瀏覽器不會自動送出 Bearer；token 管理需要 session，並沿用既有的 same-site cookie |
| 列舉自動化 | 不存在、已停用、未被允許的類型一律回 404 |

### 8.1 REST 防護涵蓋不到的情況

防護保護的是 **token** 請求。有兩種情境的邊界比較弱，文件必須直接講明：

1. **`DESKTOP_MODE=1`。** `auth.current_user` 會把*任何*沒帶 session cookie 的請求當成預設的
   admin（`auth.py`，`_desktop_admin`）。因此任何本機行程不帶 token 的 `curl
   http://127.0.0.1:8000/api/jobs/{id}/run`，都是完整的 admin session 請求：沒有 scope、沒有防護。
   MCP server 本身一定會帶 token，但有 shell 的 agent（Claude Code 的 Bash 工具）若被注入內容
   引導，可以完全繞過 MCP 工具。
2. **server 主機上任何有 shell 的 agent**，也可以直接 `uv run python …` 呼叫 flow 或操作 DB。
   REST 規則擋不了這個；這裡的邊界是 host 自己的權限確認提示。

v1 的緩解方式：

- `doc/mcp-server.md` 建議在連接有 shell 權限的 MCP host 時，以 `DESKTOP_MODE=0`（一般登入）執行
  app，並把 REST 防護定位為保護**沒有 shell 的 host**（Claude Desktop）與外洩的 token，而不是本機
  agent 的沙箱。
- **選用強化（Phase 2）：** 在 `DESKTOP_MODE` 下，只有帶著每次啟動產生的 secret（Electron shell
  以 cookie 注入，`DESKTOP_SECRET`，啟動時產生）的請求才自動當成 admin。單純的 `curl` 會得到 401。

## 9. 可靠度與維運

- **MCP server 是無狀態的。** host 重啟不會遺失任何東西，run 都存在 app 裡。若 MCP 行程在
  `wait_for_run` 途中掛掉，run 仍會繼續，之後用 `get_run` 就能接著查。
- **App 重啟**會中斷執行中的 run，與現在相同（`resume.py` 只會重新啟動 `resumable` 類型）。
  MCP 工具如實回報 `/summary` 的內容。
- **逾時：** httpx 連線 5 秒，每次讀取 30 秒；`wait_for_run` 整體 ≤ 600 秒。
- **設定（MCP 行程的環境變數）：** `AAS_BASE_URL`（預設 `http://127.0.0.1:8000`）、
  `AAS_API_TOKEN`（必填）、`AAS_TIMEOUT_S`、`AAS_WAIT_MAX_S`。
- **設定（app 的環境變數）：** `API_TOKENS_ENABLED`（預設 `1`）、`API_RUN_RATE_LIMIT`。
  （`CONFIRMATION_TTL_S` 隨 Phase 2 加入。）
- **可觀測性：** run 帶有 `trigger="api"` 與 `api_token_id`，會出現在 History、Overview、
  Analytics 與 Langfuse。token 請求的每一行 app log 都帶 `token_prefix`。MCP server 只寫
  **stderr**，因為 stdout 是 MCP 通道。

## 10. 測試策略

| 層級 | 測試內容 |
|---|---|
| 單元 | token 雜湊 / 查詢 / scope；各 `Field` 型別的 `payload_schema`；嚴格 vs 寬鬆驗證；防護決策表（§4.4.1）做成參數化測試；嚴格模式接受保留的 `llm_*` key；payload 雜湊標準化（job 重用）；摘要裁切預算 + 投遞摘要的排序；spec registry 的副作用不變式；由 `side_effects` 推導 `repeat_safe` |
| 整合（FastAPI TestClient） | Bearer 401/403 路徑；token ⊆ 使用者；token + `dry_run:false` 在 create 與 trigger 都 ⇒ 403 `safe_mode_required`；token 執行 `email_sender` ⇒ 403 `not_available_over_api`；記錄 `Run.trigger` / `api_token_id` / `Job.source`；API job 重用；速率限制；Alembic head 與 model 一致 |
| MCP 端對端（同行程） | SDK 的 in-memory client session ↔ `aas-mcp`，透過 `httpx.ASGITransport` 指向 FastAPI app，並把 `launch_run` 換成假 flow；涵蓋 list → describe → run（安全）→ wait → get_run，以及每種錯誤對應 |
| 手動冒煙測試 | `scripts/mcp_smoke.py` 對執行中的 server 跑：一次 `hacker_news_digest`、一次 `greenhouse_apply` dry run |

## 11. 考慮過的替代方案

- **選項 B（MCP 掛在 FastAPI 內）：** 延後。若之後需要遠端託管，§6 的工具契約與 §4 的 REST
  變更都能原封不動沿用。
- **只在 MCP server 做防護：** 不採用。任何持有 token 的人都能用 `curl` 繞過。
- **以 flow 預設值當安全模式（`dry_run` 預設 `True`）：** 不採用。防護要求安全值必須明確寫出，
  這樣預設值改動時，API run 不會悄悄變成真實執行。
- **透過 MCP 開放排程：** v1 不採用。錯誤的排程會不斷重複副作用。
- **v1 就做經確認的真實送出（原本的計畫）：** 延後到 Phase 2。真實送出現在在 UI 按一下就能完成；
  確認流程是原計畫中最大、風險最高的部分，而且只綁定 payload 的 token 無法保證真實 run 投遞的就是
  使用者審閱過的職缺（§4.4.2）。

## 12. Phase 2 待辦

只在 v1 使用後確認有需要才會進行：

| 項目 | 延後原因 |
|---|---|
| 經確認的真實送出（`run:external`、`/runs/{id}/confirm`、`confirm_and_submit`、綁定目標的真實 run） | 每個投遞 flow 都要修改（§4.4.2）；UI 已能滿足需求 |
| 9 個 `custom_ui` 類型的嚴格 schema（`payload_model`），含能處理模板的 `pipeline` 驗證 | 3–5 天；在那之前這些類型照舊接受 payload |
| Token UI 面板 + `POST /api/tokens` | 單一使用者用 CLI 腳本就夠 |
| `DESKTOP_SECRET` 強化（§8.1） | v1 以文件 + `DESKTOP_MODE=0` 處理 |
| MCP progress 通知、resources | v1 以輪詢 + 「稍後再查」指引處理 |
| 選項 B（透過 Streamable HTTP + OAuth 的遠端 MCP） | 目前只做本機 stdio |
