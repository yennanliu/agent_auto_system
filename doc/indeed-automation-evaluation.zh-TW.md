# Indeed 自動化可行性評估

> **狀態：** 評估文件，不含程式碼變更。
> **問題：** 能不能仿照 `linkedin_apply`，為 [Indeed 台灣](https://tw.indeed.com/) 做一個自動找職缺、自動應徵的 `indeed_apply`？
> **查證日期：** 2026-12-23

## 1. 結論

**不建議做。** 主要障礙是使用條款，不是技術。

| 功能 | 技術上 | 條款上 | 建議 |
|---|---|---|---|
| 自動應徵（Indeed Apply） | 未驗證 | **明文禁止** | ❌ 不做 |
| 自動搜尋、擷取職缺 | 搜尋頁第一頁可行 | **未經書面許可即禁止** | ❌ 不做 |
| 自己逛 Indeed，把雇主的 ATS 網址交給 `ats_apply` | 現在就能用 | 程式不接觸 Indeed | ✅ 採用 |

如果 Indeed 日後提供書面授權，或開放適用的官方工具，再重新評估（見 §6）。

## 2. 條款怎麼說

以下引自 [Indeed 服務條款](https://tw.indeed.com/legal?hl=en)（2026-09-29 更新）。

**自動應徵**，求職者條款「Limits」：

> Use of any automation, scripting, or bots to automate the Indeed Apply process outside of Indeed's official vendors and tooling is prohibited.

**自動存取與送出內容**，第 21 節 Site Rules 的禁止事項：

> Use any automated system (bots, scrapers, spiders, AI or Agentic AI) to access, data-mine, or submit content to the Site, in bulk or otherwise, without Indeed's express written permission (we conditionally grant permission to crawl the Site solely as outlined in our robots.txt file).

> Submit job applications or other User Content by automated means, in bulk or otherwise, other than by automated tools that the Site explicitly offers or that have been otherwise agreed to in writing with Indeed;

三個重點：

- 「in bulk or otherwise」表示**少量也算**，降低頻率或限制每日筆數都不能解決。
- 同一節也禁止繞過安全措施（"Bypass any security measures or Site limitations"），所以不能靠破解 Cloudflare 驗證來做。
- Indeed 可停用帳號。使用者會失去的是自己真正在用的求職帳號。

[robots.txt](https://tw.indeed.com/robots.txt) 對一般程式的規則也不夠用：它禁止職缺頁 `/viewjob`、應徵入口 `/applystart`，以及帶 `&start=` 的網址（搜尋翻頁）。

## 3. 實測結果

只做了少量唯讀測試：沒有登入、沒有送出任何應徵、沒有繞過驗證。讀到上述條款後即停止對 Indeed 的自動測試。

| 測試 | 結果 |
|---|---|
| 用 `curl` 讀首頁 | **403**，Cloudflare 回傳「Blocked」頁 |
| 用真實 Chrome 開搜尋頁（未登入，`software engineer`／台北市） | 可讀，第一頁 15 筆職缺 |
| 職缺資料格式 | 頁面內嵌 JSON，含 `jobkey`、`title`、`company`、`indeedApplyEnabled` |
| 可用 Indeed Apply 的比例 | **15 筆中 4 筆**，其餘 11 筆不支援 |

**尚未驗證：** 登入流程、應徵表單、每日上限，以及持續使用時觸發驗證的頻率。

比例只來自一次搜尋的第一頁，不能代表整個網站。但在這個樣本裡，即使做出自動應徵，也只能處理約四分之一的職缺。

## 4. 與現有自動化比較

| | LinkedIn | Seek | Indeed |
|---|---|---|---|
| 現況 | ✅ `linkedin_apply` | ✅ `seek_apply` | 無 |
| 找職缺 | 瀏覽器 + 登入 session | 公開搜尋 API | 瀏覽器 |
| 機器人防護 | 會使 session 失效 | 職缺頁有 Cloudflare | 首頁即擋下純 HTTP |
| 站內應徵 | Easy Apply | Quick Apply | Indeed Apply |
| 應徵工具規模 | 約 1,500 行 | 約 1,200 行 | 預估同一量級 |

### LinkedIn 都做了，為什麼 Indeed 不做？

[LinkedIn 的使用者協議](https://www.linkedin.com/legal/user-agreement)同樣限制自動化（本次未重新查證條文），`linkedin_apply` 本來就帶有帳號風險。這是既有的取捨，不是再增加一個風險的理由。Indeed 的條款還直接點名自動化應徵流程，沒有模糊空間。

### 如果條款不是問題，能重用多少？

大部分骨架可以沿用：`browser_session.py` 的登入、`ats_common.py` 的回答規則與已應徵紀錄、`ats_router.py` 的外部連結分流。需要新寫的是搜尋頁解析與應徵表單操作，後者也是最容易因改版而壞掉的部分。

## 5. 替代方案

| 方案 | 做法 | 限制 |
|---|---|---|
| **A. 手動挑選 + `ats_apply`**（建議） | 自己逛 Indeed，點到雇主官網後，把 ATS 職缺網址貼到 `boards` | 要手動點選；只適用支援的 ATS |
| **B. 加強現有來源** | 台灣職缺用 `tw104_apply`，外商用 `linkedin_apply`、`ats_apply` | 不會涵蓋只刊在 Indeed 的職缺 |
| **C. Indeed「Apply For Me」** | Indeed 官方的自動應徵工具（Beta） | 條款列明僅限**美國、加拿大**使用者，且須年滿 18 歲 |
| **D. 官方 API** | 目前查到的 API 是給雇主與 ATS 廠商用 | 沒有找到給求職者搜尋或應徵的 API |

**方案 A 為什麼要手動貼網址？** 我們拿 §3 的 15 筆職缺（12 家公司）測試現有的雇主解析器 `ats_resolver.py`，只給公司名與職稱，**只自動對到 1 筆**（Appier，Greenhouse）。單靠公司名自動找雇主職缺頁，目前不足以取代 Indeed。

## 6. 何時重新評估

符合任一項即可重啟：

- 取得 Indeed 的**書面許可**；
- 「Apply For Me」開放台灣使用；
- Indeed 開放適用於本專案的官方連接方式。條款已提到「Permitted AI Connector」（Beta），但使用時仍須遵守全部條款，**不等於允許自動應徵**。

屆時第一步應是確認授權範圍，再用 `dry_run` 驗證登入與應徵表單，最後才討論自動送出。

## 7. 需要決定的事

1. 是否同意**不做** `indeed_apply`，改採方案 A + B？
2. 只刊在 Indeed 的職缺對你有多重要？如果很重要，下一步是向 Indeed 詢問書面許可，而不是先寫程式。

## 相關文件

- [兼職、約聘與遠端工作規劃](part-time-contract-remote-jobs.zh-TW.md)
- [ATS Apply](ats_apply.md)
- [Seek Quick Apply](seek_apply.md)
