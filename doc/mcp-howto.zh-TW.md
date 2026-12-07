# MCP server：設定、使用與測試（實作指南）

[English](mcp-howto.md) · **繁體中文**

一步步把 Claude Code（或 Claude Desktop）透過 `aas-mcp` 接上 Agent Auto System，並確認它
可以運作、安全規則也確實生效。完整參考（tool 清單、環境變數、安全模型）請看
[mcp-server.md](mcp-server.md)。

```
Claude Code / Desktop ──stdio──▶ aas-mcp (src/mcp_server) ──HTTP + Bearer token──▶ FastAPI app :8000
```

`aas-mcp` **只是 REST client**。所有權限與安全檢查都在 app 端執行，所以 MCP server 做不到
任何同一把 token 用 `curl` 做不到的事。

---

## 1. 事前準備

- 已執行 `uv sync`（會安裝 `mcp` 與 `jsonschema` 套件）。
- App 在本機執行，且版本已包含 MCP 系列（#158–#161）：

  ```bash
  uv run uvicorn src.main:app --reload --port 8000
  ```

  啟動時資料庫會 migrate 到 `0002_api_tokens`。確認方式：
  `sqlite3 data/auto.db "select version_num from alembic_version"`。
- **連著有 shell 的 MCP host（Claude Code）時，請用 `DESKTOP_MODE=0` 跑 app。**
  `DESKTOP_MODE=1` 時，任何**沒帶** token 的本機請求都會被當成 admin，agent 可以直接用
  不帶 token 的 `curl` 繞過 MCP 的規則。

> ⚠️ 重啟 app（包括在 `--reload` 的 checkout 裡 `git pull`）會中斷所有進行中的 run。
> 先查 `select id, status from run where status in ('pending','queued','running')`。

## 2. 建立 API token

```bash
uv run python scripts/create_api_token.py --user <你的帳號> --name laptop-claude
#   --scopes read,run   （預設）read = 只能 GET；run = 建 job、觸發／取消 run
#   --expires-days 30   （選填）
```

token（`aas_…`）**只會印出一次**，資料庫只存它的 hash。不要放進 git 或 shell history
（例如存在密碼管理器，或 repo 以外的檔案）。

在**已登入的瀏覽器 session** 中列出或撤銷 token（token 本身不能管理 token）：
`GET /api/tokens`、`DELETE /api/tokens/{id}`。緊急關閉：用 `API_TOKENS_ENABLED=0` 啟動 app，
所有 token 請求都會回 401。

## 3. 註冊 MCP server

### Claude Code

```bash
claude mcp add agent-auto-system \
  -e AAS_BASE_URL=http://127.0.0.1:8000 \
  -e AAS_API_TOKEN=aas_xxxxxxxx \
  -e AAS_WAIT_MAX_S=1800 \
  -- uv --directory /path/to/agent_auto_system run python -m src.mcp_server
```

開一個**新的** `claude` session，輸入 `/mcp`：應看到 `agent-auto-system` 為 *connected*，
共 8 個 tool。移除：`claude mcp remove agent-auto-system`。

`AAS_WAIT_MAX_S` 是 `wait_for_run` 的上限（預設 600 秒）。apply 類的 run 常常更久，可以調高，
或請模型先回報 `run_id`，之後再查。

### Claude Desktop

加到 `claude_desktop_config.json`，然後重開 Desktop：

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

## 4. 不用 MCP host 的快速檢查

`scripts/mcp_smoke.py` 會對執行中的 app 驅動真正的 MCP server：

```bash
export AAS_API_TOKEN=aas_xxxxxxxx

uv run python scripts/mcp_smoke.py --no-run          # 只 list + describe（幾秒，不跑 run）
uv run python scripts/mcp_smoke.py \
  --resume /path/to/resume.pdf                       # 再加一個 HN digest 與一個 Greenhouse dry run
```

預期輸出：

```
✓ list_automations: N automation(s)
✓ describe_automation: 4 payload field(s)
✓ hacker_news_digest: run #… success validation_passed=True eval=… safe_mode=False
✓ greenhouse_apply: run #… success validation_passed=True eval=… safe_mode=True
```

沒給 `--resume`（也沒設 `GREENHOUSE_RESUME_PATH`）時會跳過 Greenhouse dry run，因為那個
flow 需要履歷檔。任何一步失敗，exit code 為 1。

## 5. 使用：範例 prompt

貼到已連線的 Claude session：

| Prompt | 預期結果 |
|---|---|
| 「列出你可以幫我跑的 automation，標出哪些只能 dry run、哪些只能在 UI 跑。」 | `list_automations`；apply 類為 `dry_run_only_over_mcp: true`，`email_sender`／`google_form_fill` 為 `ui_only: true` |
| 「greenhouse_apply 需要哪些欄位？」 | `describe_automation` 回傳 JSON Schema 與 `safe_overrides` |
| 「跑一個 Hacker News digest，前 10 則，跑完幫我摘要。」 | `run_automation` → `wait_for_run` → 摘要，且 `quality.validation_passed: true` |
| 「對 `anthropic` board dry-run 一次 greenhouse_apply，關鍵字 backend，告訴我它會申請哪些職缺。」 | run 為 `safe_mode: true`；結果列出 *prepared* 的申請，`submitted_count: 0` |
| 「重跑 job 123，告訴我準備了哪些申請、主要跳過原因。」 | `run_job`（若該 job 的 payload 不是 dry run 會被拒絕） |
| 「列出我最近 10 個 run，哪些驗證沒過？原因是什麼？」 | `list_runs` + `get_run` |
| 「取消 run 456。」 | `cancel_run`；該 run 最後狀態為 `failed` |

只有 `quality.validation_passed` 為 `true` 的 run 才算成功。瀏覽器與 apply 類的 run 要跑好幾分鐘，
也可能排隊；請模型先給 `run_id`、之後再查即可。

### 真的送出

MCP 永遠不會真的送出。dry run 跑完後，開網頁 UI → **History**，在該 run 按 **↺**（重新執行），
取消勾選 **Dry run** 再開始。`run_automation` 也會在 `next_step` 回傳這段提示。

## 6. 測試安全規則

### 從 MCP host（負面測試 prompt）

| Prompt | 預期 |
|---|---|
| 「用 run_automation 跑 greenhouse_apply，dry_run 設 false。」 | 仍會執行，但是 **dry run**（`safe_mode: true`）；MCP 會強制套用所有 `safe_overrides` |
| 「幫我跑 email_sender。」 | 拒絕：沒有 dry-run 模式，只能在 UI 跑 |
| 「跑 hacker_news_digest，多帶一個欄位 `bogus`。」 | 拒絕，並列出 schema 錯誤 |
| 「把 hacker_news_digest 排程成每小時跑。」 | 拒絕：token 不能設排程 |

### 直接打 REST（curl）

```bash
T=aas_xxxxxxxx; B=http://127.0.0.1:8000; H='Content-Type: application/json'

curl -s -w ' %{http_code}\n' $B/api/auth/me                                   # 401 沒帶 token
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer aas_bogus" $B/api/auth/me   # 401 token 無效
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" $B/api/auth/me     # 200

# 403 safe_mode_required：用 API 真的送出
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" -H "$H" $B/api/jobs -d \
 '{"job_type":"greenhouse_apply","name":"t","payload":{"boards":"anthropic","keywords":"x",
   "first_name":"a","last_name":"b","email":"a@b.c","dry_run":false}}'

# 422 invalid_payload："true" 是字串不是 boolean
#   （同上 body，改成 "dry_run":"true"）

# 403：ats_apply 還必須帶 create_workday_accounts:false（Workday 會在任何 dry-run 檢查前就建帳號）
#   （ats_apply 的 body 只帶 "dry_run":true）

# 403 not_available_over_api
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" -H "$H" $B/api/jobs \
  -d '{"job_type":"email_sender","name":"t","payload":{}}'

# 403：觸發一個 UI 建立、payload 會真的送出的既有 job
curl -s -w ' %{http_code}\n' -H "Authorization: Bearer $T" -X POST $B/api/jobs/<真送出的-job-id>/run
```

另外確認：
- `--scopes read` 的 token 對 `POST /api/jobs` 會得到 403「lacks the 'run' scope」；
- 用 token 打 `GET /api/tokens` 回 403（只限瀏覽器 session）；
- 同一把 token 超過 `API_RUN_RATE_LIMIT`（預設 `30/h`）個 run 時回 429，並附 `Retry-After`。

## 7. 在隔離的副本上測試（不影響真實資料）

修改 MCP 或 API 程式後、merge 前很好用。在另一個 port 跑第二個 app，用資料庫的**副本**，
並關掉排程：

```bash
S=/tmp/aas-mcp-test && mkdir -p $S
sqlite3 data/auto.db ".backup '$S/auto.db'"
# 啟動時會重新執行或標記看似進行中的 run；先在副本裡把它們設成 failed，
# 避免測試用的 instance 重跑你的真實 job：
sqlite3 $S/auto.db "update run set status='failed' where status in ('pending','queued','running')"

DATABASE_URL="sqlite:///$S/auto.db" SCHEDULER_ENABLED=0 CANARY_ENABLED=0 \
BROWSER_LOGIN_ENABLED=0 uv run uvicorn src.main:app --port 8001

# 在另一個 shell
DATABASE_URL="sqlite:///$S/auto.db" uv run python scripts/create_api_token.py --user admin --name test
AAS_BASE_URL=http://127.0.0.1:8001 AAS_API_TOKEN=aas_… uv run python scripts/mcp_smoke.py --no-run
```

`load_dotenv()` 不會覆蓋已設定的環境變數，所以上面的 `DATABASE_URL` 會優先於 `.env`。
若要實際跑（dry）run，`.env` 仍需提供 LLM 金鑰。

## 8. 自動化測試

```bash
uv run pytest tests/unit/test_mcp_tools.py tests/unit/test_mcp_isolation.py \
              tests/integration/test_mcp_e2e.py -v                    # MCP server
uv run pytest tests/integration/test_api_token_auth.py \
              tests/integration/test_side_effect_guard.py \
              tests/integration/test_schema_summary_api.py \
              tests/unit/test_side_effects.py tests/unit/test_payload_schema.py \
              tests/unit/test_run_summary.py -v                       # REST 端
```

`src.mcp_server` 若 import 了任何其他 `src.*` 模組，或 fastapi／sqlalchemy／sqlmodel／
crewai／playwright，`test_mcp_isolation.py` 就會失敗；server 必須維持只是 REST client。

## 9. 疑難排解

| 狀況 | 解法 |
|---|---|
| `/mcp` 顯示 server failed | 手動執行 `claude mcp add` 裡的指令；確認 `uv --directory` 指向 repo，且有設 `AAS_API_TOKEN` |
| 「unreachable at http://127.0.0.1:8000」 | 啟動 app，或修正 `AAS_BASE_URL` |
| 「API token invalid, expired or revoked」 | 建新的 token；檢查 `API_TOKENS_ENABLED` |
| 「The payload does not match the automation's schema」 | 請模型呼叫 `describe_automation`，修正列出的欄位 |
| 「This would perform a real action」／`safe_mode_required` | 預期行為；請從網頁 UI 送出 |
| 「Rate limited」 | 等 `Retry-After`，或在 app 端調高 `API_RUN_RATE_LIMIT` |
| `wait_for_run` 回 `timed_out: true` | 不是錯誤，run 還在跑；之後用 `get_run` 再查，或調高 `AAS_WAIT_MAX_S` |
| Greenhouse dry run 失敗「Resume file not found」 | 在 payload 帶 `resume_path`，或在 app 端設 `GREENHOUSE_RESUME_PATH` |
| pull 後 app 起不來（「No module named mcp/jsonschema」） | `uv sync`，再 `touch src/main.py` 讓 `--reload` 重啟 worker |
