# MCP Server — 實作計畫（選項 A，縮小版 MVP）

> **狀態：** 計畫待審 · **日期：** 2026-11-28 · **修訂：** 2026-12-04
> **2026-12-04 修訂：** 範圍縮小為**只讀 + 僅安全模式的 MVP**（4 個 PR，約 5–6 天；原本是
> 5 個 PR / 約 10–12.5 天）。透過 API 的真實送出、確認機制、token UI 與 `custom_ui` schema
> 移到 [Phase 2](#phase-2-待辦)。DB 變更改走 Alembic。
> **English version:** [mcp-server-implementation.md](mcp-server-implementation.md)
> **設計：** [mcp-server-design.zh-TW.md](mcp-server-design.zh-TW.md) · **緣由：** [可行性評估](mcp-server-feasibility.zh-TW.md)

本計畫把[系統設計](mcp-server-design.zh-TW.md)拆成 **4 個可獨立審查的 PR**。每個 PR 都能單獨
merge、不影響 UI 運作，並附帶測試。文中「§4.4」之類的編號指的是設計文件的章節。

---

## 0. 總覽

**MVP 能做到的事：** 從 Claude Code / Claude Desktop 列出並描述自動化、啟動任何沒有對外副作用的
run、對投遞 / 投標類型啟動 **dry run**、等待並讀取經驗證的結果、列出與取消 run。**真實送出仍是
UI 操作**（在 dry-run job 上按一下）。

| PR | 標題 | 相依 | 估計（天） | 使用者可見成果 |
|---|---|---|---|---|
| 1 | API token（CLI）+ 稽核欄位 + `Job.source` | — | 1.5 | `create_api_token.py` 印出 token；REST 支援 `Authorization: Bearer` |
| 2 | Payload schema、驗證、run 摘要 | — | 1.5–2 | `/api/automations/{type}/schema`、`/api/runs/{id}/summary`；錯誤 payload → 422 |
| 3 | 副作用宣告 + 安全模式防護 + 速率限制 | 1 | 0.5–1 | 投遞 / 投標類型的 token 請求只能 dry run；`email_sender` / `google_form_fill` 直接拒絕 |
| 4 | `aas-mcp` server 套件（8 個工具） | 1、2、3 | 1.5 | `claude mcp add …` 端對端可用 |
| | **MVP 合計** | | **約 5–6** | |

PR 1 和 PR 2 可以平行開發。每個 PR 都在各自的 sibling git worktree
（`../agent_auto_system-mcp-<pr>`）中進行。

原計畫中被拿掉的部分與原因，見 [Phase 2 待辦](#phase-2-待辦)。

---

## PR 1 — API token、稽核欄位、`Job.source`

### 檔案

| 檔案 | 變更 |
|---|---|
| `src/models.py` | `ApiToken` 表（§5）；`Run.trigger: str = "manual"`、`Run.api_token_id: int \| None`；`Job.source: str = "ui"` |
| `src/migrations/versions/0002_api_tokens.py` *(新)* | `uv run alembic revision --autogenerate -m "api tokens" --rev-id 0002_api_tokens`，再人工檢查：建立 `apitoken`、加上三個欄位（SQLite 用 batch mode）。**不**改 `init_db()` 或 `baseline.py` |
| `src/api_tokens.py` *(新)* | `generate() -> (plain, hash, prefix)`、`hash_token()`、`lookup(session, plain) -> ApiToken \| None`、`has_scope(token, scope)`、`SCOPES = ("read", "run")`（`run:external` 保留給 Phase 2，會被拒絕） |
| `scripts/create_api_token.py` *(新)* | `--user`、`--name`、`--scopes read,run`、`--expires-days`；寫入雜湊後的資料列，明文 token 只印**一次** |
| `src/auth.py` | `current_user`：先看 Bearer（無效 ⇒ 401，不退回 cookie 或 `DESKTOP_MODE`）；設定 `request.state.api_token`；新增 `require_scope(scope)` dependency 與 `token_scopes(request)` helper（session ⇒ 所有 scope） |
| `src/routers/tokens.py` *(新)* | `GET /api/tokens`、`DELETE /api/tokens/{id}`；admin 可列出 / 撤銷任何人的 token；**需要 session**（`request.state.api_token` 有值時拒絕） |
| `src/main.py` | `include_router(tokens.router, prefix="/api", dependencies=_gated)` |
| `src/automation/launcher.py` | `launch_run(..., trigger, api_token_id=None)` 現在會把兩者**寫進** `Run` row（目前 `trigger` 只寫進 log） |
| `src/routers/runs.py` | `trigger_run`：`trigger="api" if token else "manual"`，並傳入 `api_token_id`；token 請求的 `cancel_run` / `delete` 需要 scope `run` |
| `src/routers/jobs.py` | token 請求的 `create_job` / `update_job` / `delete_job` 需要 scope `run`；token 建立的 job 設為 `source="api"`，且 token 的 `POST /jobs` 若 `(user, job_type, 標準化 payload 雜湊)` 與既有 API job 相同，就回傳那個 job（200），不建立重複的 job（§4.7）；`GET /jobs` 與 overview 端點預設隱藏 `source="api"`，除非帶 `include_api=1` |
| `src/logging_setup.py` | 遮蔽任何 log record 中 `Authorization` / `aas_…` 的 filter；在 log context 綁定 `token_prefix` |
| `ui/js/runs.js`（+ 有列出 job 的 `jobs.js` / `overview.js`） | `trigger="api"` 的 run 顯示「API」標籤；「Show API jobs」開關（帶上 `include_api=1`） |

### 關鍵程式碼

```python
# src/api_tokens.py
PREFIX = "aas_"
SCOPES = ("read", "run")          # "run:external" is Phase 2

def generate() -> tuple[str, str, str]:
    plain = PREFIX + secrets.token_urlsafe(32)
    return plain, hash_token(plain), plain[:8]

def hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode()).hexdigest()

def lookup(session: Session, plain: str) -> ApiToken | None:
    if not plain.startswith(PREFIX):
        return None
    tok = session.exec(select(ApiToken).where(ApiToken.token_hash == hash_token(plain))).first()
    now = datetime.now(UTC)
    if tok is None or tok.revoked_at or (tok.expires_at and tok.expires_at < now):
        return None
    return tok
```

```python
# src/auth.py — current_user（草稿）；Bearer 分支在 cookie 與 DESKTOP_MODE 分支之前執行，
# 所以無效的 token 永遠不會被 desktop 自動 admin「救回來」。
auth = request.headers.get("authorization", "")
if auth.lower().startswith("bearer "):
    if os.getenv("API_TOKENS_ENABLED", "1") != "1":
        raise HTTPException(401, "API tokens are disabled")
    tok = api_tokens.lookup(session, auth[7:].strip())
    user = session.get(User, tok.user_id) if tok else None
    if not user or not user.is_active:
        raise HTTPException(401, "Invalid or revoked API token")
    request.state.api_token = tok
    api_tokens.touch(session, tok)          # last_used_at, at most once a minute
    return user
# … 既有的 session cookie / DESKTOP_MODE 路徑不變
```

`require_user` / `require_admin` 建立在 `current_user` 之上，所以不用改。

### 測試

- `tests/unit/test_api_tokens.py`：generate / hash / prefix；lookup 拒絕已撤銷、已過期、前綴錯誤的
  token；`has_scope`；腳本拒絕 `run:external`。
- `tests/unit/test_migrations.py`（既有）：加入 `0002_api_tokens` 後
  `test_models_match_migration_head` 仍然通過；從 `0001` 的 DB 升級會保留既有資料列
  （`trigger="manual"`、`source="ui"`）。
- `tests/integration/test_api_token_auth.py`：Bearer 呼叫 `GET /api/runs` ✓；無效 Bearer
  即使帶有效 cookie、**以及**在 `DESKTOP_MODE=1` 下都 ⇒ 401；停用的使用者 ⇒ 401；只有 `read`
  的 token 呼叫 `POST /api/jobs` ⇒ 403；token 不能呼叫 `/api/tokens`；觸發的 run 帶有
  `trigger="api"` + `api_token_id`；token 建立的 job 為 `source="api"`，且除非帶
  `include_api=1`，否則不會出現在 `GET /api/jobs`。
- `tests/integration/test_authz_consistency.py`：擴充成每個受保護路由也用 token 檢查一次
  （允許 / 拒絕結果要與 session 相同）。
- `tests/ui/runs.test.js`（以及列出 job 的模組測試）：API 標籤；開關會加上 `include_api=1`。
- Logging 測試：帶 `Authorization: Bearer aas_x…` 的請求絕不會以明文出現。

---

## PR 2 — Payload schema、驗證、run 摘要

### 檔案

| 檔案 | 變更 |
|---|---|
| `src/automation/spec.py` | `payload_schema(job_type) -> dict \| None`（Field → JSON Schema 對照表，§4.2），一律把保留 key（`payload_validation.RESERVED_PAYLOAD_KEYS`：`llm_provider`、`llm_model`、`max_retries`）加成選填；`AutomationSpec.payload_model: type[BaseModel] \| None = None`（Phase 2 的掛鉤）；`AutomationSpec.summarize: Callable \| None = None` |
| `src/automation/payload_validation.py` *(新)* | `validate_payload(job_type, payload, *, strict) -> list[{path, message}]`，使用 `jsonschema`（Draft 2020-12）；strict ⇒ `additionalProperties: false`；schema 為 `None` ⇒ 不驗證（與現在相同） |
| `src/custom_automations.py` | `payload_schema_for(slug)`，依宣告的輸入產生 |
| `src/routers/jobs.py` | `create_job` / `update_job`：驗證；`strict = request.state.api_token is not None`；錯誤 ⇒ `422 {"detail": {"code": "invalid_payload", "errors": [...]}}`；寬鬆模式的未知 key ⇒ `logger.warning` |
| `src/routers/system.py` | `GET /api/automations/{job_type}/schema`（不存在 / 已停用 / 不允許時回 404） |
| `src/run_summary.py` *(新)* | `summarize(run, job, *, log_tail, items) -> dict`，採用通用裁切規則（§4.6），大小預算 `SUMMARY_MAX_BYTES = 8000`；spec 有設定 `spec.summarize` 時改用它 |
| `src/automation/tools/ats_common.py`（或新的 `apply_summary.py`） | `summarize_apply(result)`：依結果類別統計筆數；`items` 依 `applied`/`would_apply` → `failed` → `skipped`（標題 + 原因）排序。設定為六個投遞 spec 的 `summarize=`；`freelancer_bids` 另有一個小的 |
| `src/routers/runs.py` | `GET /api/runs/{run_id}/summary` |
| `pyproject.toml` | 釘住 `jsonschema>=4`（4.26 已經以間接相依安裝） |

### 裁切規則（`run_summary.summarize`，通用路徑）

1. `result = _parse_result(run.result)`；若有 `error`，原樣保留（截到 1000 字元）。
2. `counts` = 每個頂層 list 的 `{key: len(v)}`，加上每個頂層 int。
3. `items` = **最大**頂層 list 的前 `items` 筆；每個字串值截到 300 字元；巢狀 list 換成它的長度。
4. `log_tail` = `run.log` 的最後 `log_tail` 筆。
5. JSON 仍超出預算時，先把 `items` 減半，再丟掉 `log_tail`，直到放得下；並設 `truncated: true`。

### 測試

- `tests/unit/test_payload_schema.py`：每種 `Field.type`；required / default / min / max / enum；
  每個已註冊的非 `custom_ui` spec 都產生合法的 Draft 2020-12 schema
  （`jsonschema.Draft202012Validator.check_schema`）；每個 spec 的**預設值**都能通過自己的 schema；
  每個 spec 在嚴格驗證下都接受 `llm_provider` / `llm_model`。
- `tests/unit/test_payload_validation.py`：嚴格模式拒絕未知 key；寬鬆模式接受；錯誤路徑易讀；
  schema 為 `None` ⇒ 沒有錯誤。
- `tests/integration/test_jobs_api.py`：token + 錯誤 payload ⇒ 422 並附錯誤；session + 額外 key
  ⇒ 201（寬鬆）；既有的 UI payload fixture 仍然通過。
- `tests/unit/test_run_summary.py`：大型結果（5 000 筆名單）仍 < 8 KB；筆數正確；錯誤的 run 保留
  `error`；驗證失敗會帶出 `validation_reason`；有 200 筆 skipped + 3 筆 applied 的投遞結果，會先
  列出那 3 筆 applied。
- `tests/ui/*`：預期不需變更。跑完整 UI 測試確認。

---

## PR 3 — 副作用宣告、安全模式防護、速率限制

### 檔案

| 檔案 | 變更 |
|---|---|
| `src/automation/spec.py` | `side_effects: Literal["none","external"] = "none"`、`safe_overrides: dict \| None = None`；依 §4.3 的表設定（**含 `seek_apply`**）；兩者都放進 `manifest()` 與 schema 端點；`effective_side_effects(job_type, payload)` 依步驟推導 `pipeline` |
| `src/side_effects.py` *(新)* | `is_safe(spec, payload)`（只看明確寫出的值）、`decide(request, job_type, payload) -> Decision(allowed, code, reason)`（§4.4.1 的決策表，對 `pipeline` 步驟遞迴檢查） |
| `src/routers/jobs.py`、`src/routers/runs.py` | `create_job` / `update_job` / `trigger_run`：請求帶 token 時呼叫 `side_effects.decide`；拒絕 ⇒ `403 {"code": "safe_mode_required" \| "not_available_over_api"}` |
| `src/automation/pipeline.py` | `repeat_safe()` 另外要求 `side_effects == "none"`（§4.3） |
| `src/rate_limit.py` *(新)* | 針對 `POST /jobs/{id}/run`，以 `api_token_id` 為單位的記憶體內滑動視窗（`API_RUN_RATE_LIMIT`，預設 `30/h`）⇒ 429 + `Retry-After`。目前單一行程就夠用；註明 Postgres / 多 worker 的限制 |
| `tests/unit/test_spec_registry.py` | `external ⇒ not resumable`；`safe_overrides` 的 key ⊆ flow state 欄位或 spec `fields`；啟發式檢查：state / fields 含 `dry_run`/`submit_*` ⇒ spec 為 `external` |

沒有確認 token 表、沒有 `/confirm` 端點、沒有 `run:external`：這些都是 Phase 2。

### 防護決策表（參數化測試）

| 驗證方式 | side_effects | payload | ⇒ |
|---|---|---|---|
| session（含 `DESKTOP_MODE`） | 任意 | 任意 | 允許（UI 不變） |
| token | none | 任意 | 允許（scope `run`） |
| token | external | 明確寫出安全值 | 允許（scope `run`） |
| token | external | 缺少安全 key | 403 `safe_mode_required` |
| token | external | `dry_run: false` / `submit_bids: true` | 403 `safe_mode_required` |
| token | external，沒有安全模式（`email_sender`、`google_form_fill`） | 任意 | 403 `not_available_over_api` |
| token | `pipeline` 中有一個不安全的 external 步驟 | — | 403 `safe_mode_required` |

### 測試

- `tests/unit/test_side_effects.py`：上表，加上 `pipeline` 推導，以及每種 external 類型的 `repeat_safe`。
- `tests/integration/test_side_effect_guard.py`：create、update **與** trigger 都有防護（session 建立的
  真實 job 用 token 觸發 ⇒ 403）；session 請求不受影響。
- 速率限制：一小時內第 31 次觸發 ⇒ 429。

---

## PR 4 — `aas-mcp` server

### 目錄結構

```
src/mcp_server/
  __init__.py
  __main__.py     # `python -m src.mcp_server` → server.main()
  server.py       # FastMCP("agent-auto-system"), registers tools, stdio transport
  client.py       # AasClient: httpx.AsyncClient(base_url, Bearer, timeouts); typed methods per endpoint
  tools.py        # the 8 tools (design §6); pure logic over AasClient — easy to unit-test
  errors.py       # HTTP status / body → MCP tool error text (design §6.1)
```

這個套件**不得 import** `src.automation.flows`、`crews`、`tools`、`database` 或 `models`。可以
import 純 helper（目前沒有）。有單元測試會在全新的直譯器中 import `src.mcp_server`，並檢查
`sys.modules` 來強制這點。

### 關鍵程式碼

```python
# src/mcp_server/server.py
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

mcp = FastMCP("agent-auto-system")
client = AasClient.from_env()          # AAS_BASE_URL, AAS_API_TOKEN (required), AAS_TIMEOUT_S

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def list_automations() -> list[dict]:
    """Automations you may run. side_effects='external' ones always run as dry runs over
    MCP; a real submit is done by the user in the web UI."""
    return await tools.list_automations(client)

@mcp.tool()
async def run_automation(job_type: str, payload: dict, name: str | None = None) -> dict:
    """Start a run. Always SAFE: for external automations the safe values (e.g. dry_run=true)
    are forced. Returns run_id. A run only counts as good when quality.validation_passed is
    true. For browser/apply automations do not loop on wait_for_run: report the run_id and
    check back with get_run later."""
    return await tools.run_automation(client, job_type, payload, name)

# … describe_automation、run_job、get_run、wait_for_run、cancel_run、list_runs

def main() -> None:
    mcp.run()          # stdio
```

```python
# src/mcp_server/tools.py — 客戶端的安全模式合併（只是便利性；
# 真正的控制在 REST 防護）
async def run_automation(c, job_type, payload, name):
    meta = await c.schema(job_type)                       # 404 ⇒ "unknown or not permitted"
    if meta["side_effects"] == "external":
        if meta["safe_overrides"] is None:
            raise ToolError(f"{job_type} has no dry-run mode; run it from the web UI.")
        payload = {**payload, **meta["safe_overrides"]}
    job = await c.create_job(name or f"mcp: {job_type}", job_type, payload)   # server reuses
    run = await c.trigger(job["id"])                                            # a matching API job
    out = {"run_id": run["run_id"], "job_id": job["id"], "status": run["status"],
           "safe_mode": meta["side_effects"] == "external"}
    if out["safe_mode"]:
        out["next_step"] = (f"Dry run only. To submit for real, open job #{job['id']} "
                            "in the web UI, untick Dry run and run it.")
    return out

async def wait_for_run(c, run_id, timeout_s=120):
    deadline = time.monotonic() + min(timeout_s, WAIT_MAX_S)
    started, delay = time.monotonic(), 2.0
    while True:
        s = await c.summary(run_id)
        if s["status"] not in ACTIVE or time.monotonic() >= deadline:
            return {**s, "timed_out": s["status"] in ACTIVE}
        await asyncio.sleep(delay)
        delay = 15.0 if time.monotonic() - started > 120 else min(delay * 1.5, 5.0)
```

注意事項：

- **stdout 屬於 MCP 協定。** 在任何輸出之前，就把 `logging` 設定成寫到 stderr；套件內絕不使用 `print()`。
- 工具名稱、描述與回傳的 JSON，就是 LLM 看到的「prompt」。保持簡短精確，並用 snapshot 測試涵蓋，
  讓每次修改都是有意為之。
- `ACTIVE = {"pending", "queued", "running"}` 是從 `concurrency.ACTIVE_STATUSES` 複製的字面值，
  以避免 import app。有測試斷言兩者相等。

### 相依與進入點

```toml
# pyproject.toml
dependencies = [ …, "mcp>=1.26,<2" ]        # currently only transitive via crewai

[project.scripts]
aas-mcp = "src.mcp_server.__main__:main"
```

在 repo 中 `uv run` 會同步整個專案環境（crewai、playwright……），即使 MCP 行程從不 import 它們。
v1 可以接受（同一台機器，環境本來就在）。日後若想要更輕量的安裝，可以把 `src/mcp_server`
拆成只依賴 `mcp` + `httpx` 的 uv workspace 成員。

### 客戶端設定

Claude Code：

```bash
claude mcp add agent-auto-system \
  -e AAS_BASE_URL=http://127.0.0.1:8000 \
  -e AAS_API_TOKEN=aas_xxxxxxxx \
  -- uv --directory /path/to/agent_auto_system run python -m src.mcp_server
```

Claude Desktop（`claude_desktop_config.json`）：

```json
{
  "mcpServers": {
    "agent-auto-system": {
      "command": "uv",
      "args": ["--directory", "/path/to/agent_auto_system", "run", "python", "-m", "src.mcp_server"],
      "env": { "AAS_BASE_URL": "http://127.0.0.1:8000", "AAS_API_TOKEN": "aas_xxxxxxxx" }
    }
  }
}
```

### 測試

- `tests/unit/test_mcp_tools.py`：以假的 `AasClient` 測 `tools.*`（安全 overrides 已合併；沒有安全
  模式的類型被拒絕；dry run 帶有 `next_step`；`wait_for_run` 逾時回傳 `timed_out: true`；§6.1 的每種
  錯誤對應）。
- `tests/unit/test_mcp_isolation.py`：import `src.mcp_server` 不會載入任何 `src.automation.*` /
  `src.database` / `crewai`。
- `tests/integration/test_mcp_e2e.py`：in-memory MCP client session ↔ server，`AasClient` 使用指向
  `src.main.app` 的 `httpx.ASGITransport`，並把 `launch_run` 換成寫入固定結果的假 flow。涵蓋
  list → describe → run（安全）→ wait → get_run，以及 401/403/422 路徑。
- `scripts/mcp_smoke.py`：對執行中的 server 做實際冒煙測試（一次 `hacker_news_digest`、一次
  `greenhouse_apply` dry run）。與 `smoke_test.py` 一樣有 `--no-run` 旗標。
- `tools/list` 回應的 snapshot（名稱、描述、輸入 schema）。

### 文件

- `doc/mcp-server.md`（使用指南）：用 `scripts/create_api_token.py` 建立 token、`claude mcp add`、
  範例 prompt、5 行說明安全模型，以及 §8.1 的注意事項：*MCP host 有 shell 權限時，請以
  `DESKTOP_MODE=0` 執行 app。*
- `CLAUDE.md`：在分層表加一列 `MCP`、加入指令（`uv run python -m src.mcp_server`、
  `scripts/create_api_token.py`、`scripts/mcp_smoke.py`），以及一條不變式：
  *「MCP server 只是 REST client——安全與權限都在 REST server；`external` 類型的 token 請求只能 dry run。」*
- `README.md`：一行指引。

---

## 上線步驟

1. 以 `API_TOKENS_ENABLED=1` merge PR 1–3。UI 使用者不會察覺任何變化。觀察 log 中寬鬆模式的
   「unknown payload key」warning。
2. Merge PR 4。替自己建立一個 `read,run` token，連接 Claude Code，執行 `scripts/mcp_smoke.py`。
3. 使用 2–4 週。在 History 與 Analytics 檢視 `trigger="api"` 的 run，並記錄 dry run 之後在 UI
   做真實送出的頻率。這個數字決定 Phase 2 的確認機制值不值得做。

**緊急開關：** `API_TOKENS_ENABLED=0` 會停用所有 token 請求（401），讓 MCP server 失效，不需重新部署。
撤銷單一 token 在下一個請求就生效。

## 驗收清單（MVP = PR 1–4）

- [ ] 從 Claude Code：「列出我的自動化」→ 只出現已啟用且被允許的類型。
- [ ] 「幫我 dry-run Greenhouse 投遞……」→ 建立帶 `dry_run: true`、`trigger="api"` 的 run，在 UI
      歷史中顯示 API 標籤；開啟「Show API jobs」前，該 job 不會出現在 Jobs 列表；結果會告訴使用者
      如何從 UI 送出。
- [ ] 同樣的請求跑兩次，會重用同一個 API job。
- [ ] `wait_for_run` 回傳品質欄位；1 000 筆名單的 run 摘要 < 8 KB；投遞摘要先列出 applied /
      would-apply 項目，再列 skipped。
- [ ] 用 token 直接 `curl` 並帶 `dry_run:false` ⇒ 403 `safe_mode_required`（create 與 trigger 皆然）；
      `seek_apply` 也一樣。
- [ ] 用 token 執行 `email_sender` ⇒ 403 `not_available_over_api`。
- [ ] 帶 `llm_provider` / `llm_model` 的 payload 通過嚴格驗證。
- [ ] 已停用的自動化 / 不被允許的使用者 ⇒「unknown or not permitted」。
- [ ] `API_TOKENS_ENABLED=0` ⇒ 每個 MCP 工具都回報認證錯誤。
- [ ] 在線上 DB 的副本上 `alembic upgrade head` 成功；`test_migrations.py` 通過。
- [ ] `uv run pytest tests/unit tests/integration -v` 與 `cd tests/ui && npm test` 全部通過。

---

## Phase 2 待辦

未排程。每一項都只在 v1 使用後確認有需要時才進行。

| 項目 | 估計（天） | 備註 |
|---|---|---|
| 經確認的真實送出：`run:external`、`ConfirmationToken` 表 + revision、`POST /api/runs/{id}/confirm`、`confirm_and_submit` 工具 | 2–3 | **另加**每個投遞 flow 的目標綁定（`only_targets`，設計 §4.4.2），讓真實 run 只處理 dry run 顯示過的項目 |
| 9 個 `custom_ui` 類型的嚴格 schema（`payload_model`，每個 flow 一個 `XInput` base model），含能處理模板的 `pipeline` 驗證 | 3–5 | 之後再把 session 請求切成嚴格模式 |
| Token UI 面板 + `POST /api/tokens` | 0.5–1 | |
| `DESKTOP_MODE` 的 `DESKTOP_SECRET` 強化（設計 §8.1） | 0.5 | |
| 來自 run log 的 MCP progress 通知；MCP resources | 1–2 | |
| 選項 B：遠端 MCP（Streamable HTTP + OAuth） | 3–4 | 只在需要託管多使用者時 |
