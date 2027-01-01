# 變更紀錄

格式依 [Keep a Changelog](https://keepachangelog.com/zh-TW/1.1.0/)，版本號依[語意化版本](https://semver.org/lang/zh-TW/)。

## [2.2.0] - 2027-01-02

同一份紀錄用 2.2.0 重算，金額可能和 2.1.0 不同，原因列在「新增」與「修正」。影響最大的通常是長上下文門檻的更正。

### 新增

- **計價方案**：Fast、Ultrafast、Batch、Flex、Priority、指定美國區依官方倍率計價（費率表的 `service_tiers`），`--by tier` 可以分開看；沒有倍率的方案以牌價計並提醒
- **依日期生效的價格**：費率表的 `price_changes`；內建價目表已填入 2026 年 7 月以後的調價，以及已公布的 2027 年調價
- **批次 API 的結果檔**可以直接用 `--input` 讀（OpenAI、Anthropic、Gemini）
- **上限**：`report`、`audit`、`compare` 的 `--fail-over`；超過回傳 3，沒超過但資料不完整回傳 4（`--allow-incomplete` 可以放行）
- **通知**：`watch --on-alert` 在達到警告門檻與超過預算時執行指定指令；`watch --once --format json`
- **遮蔽**：`--redact` 把專案、session 與路徑換成代號
- **`tokencost doctor`** 健檢、**`tokencost cache`** 查看與清除快取、**`tokencost schema`** 印出 JSON 的正式定義
- JSON 增加 `schema_version`、`command`、`rates_fingerprint`、`redacted`、`gate`、`unknown_tiers`，以及 `scan` 的 `undated`、`unmetered_compactions`；原有欄位不變
- 內建價目表補上 Claude Opus 5.6、Sonnet 5.6、Gemini Helium，以及較舊的 Claude、OpenAI 模型與嵌入模型；超過 90 天沒有重新核對時會提醒
- [維運手冊](docs/operations.md)、正確性壓測 `benchmarks/stress.py`

### 修正

- **長上下文門檻**改照官方：OpenAI gpt 模型是 27.2 萬（以前當成 20 萬，會多算），Claude Haiku 5.5 是 10 萬（以前當成 20 萬，會少算）
- **Codex 少算**：新版 Codex 的壓縮請求只寫在 `token_usage_record`，以前沒有讀
- **Codex 多算**：分叉的 session 複製過來的歷史、子代理檔案開頭的來源累計，以前會再算一次
- **Claude 少算**：伺服器自動壓縮、顧問模型、被拒答後改由其他模型回答時的額外用量；不收費的拒答不再計入
- OpenAI 回應裡的快取寫入分開計價，以前當成一般輸入
- 用 `--input`、`audit` 的路徑或 `compare` 讀資料夾時，同一個 Codex session 的兩份副本（`.jsonl` 與 `.jsonl.zst`）只算一次
- 對話一開始就貼大張截圖的紀錄，用 `--input` 或資料夾路徑讀時不再整個漏掉
- 紀錄資料夾列不出內容（沒有權限、路徑太長）時會提醒，`--fail-over` 回傳 4；以前會悄悄少算
- 調過價的模型，以前舊用量也用最新的價格算；現在用當時的價格（例如 `gpt-5.6-sol` 在 2026-08-21 到 11-30 的促銷價、`claude-sonnet-5-5` 在 2026-10-07 之前的快取讀取）
- Claude 的推理 token 以前沒有顯示（金額不受影響，推理本來就以輸出價計）
- 同一筆紀錄出現在好幾個檔案時，日期取最早的那一筆
- 帶日期的模型名稱（例如 `gpt-5.1-2025-11-13`）會套用不帶日期的價格
- CSV 裡一列編碼錯誤不再讓整個檔案中斷
- 有模型回覆卻找不到用量（工具改了紀錄格式），或 `--adapter` 指定錯格式，以前當成 0 元；現在算「認不出格式」，`--fail-over` 回傳 4
- 用資料夾路徑讀 `.claude`、`.codex`、`.gemini` 時只讀放紀錄的子資料夾，設定、登入資料與附屬檔不再被當成認不出格式的紀錄
- `--since` 之前就沒再動過的檔案，它們的壞行與讀取失敗不再讓 `--fail-over` 回傳 4
- `watch`：有壞行、認不出格式或計價方案沒有倍率時會提醒；分叉的 Codex session 不再把很久以前的歷史算成現在的用量；剛好用完預算時算超過，不再因為小數誤差停在警告
- `watch --once --budget`：沒有超過、但資料不完整（或一個紀錄檔都找不到）時回傳 4，以前回傳 0，排程會當成沒超支；`--allow-incomplete` 可以放行
- 以前用 `init-rates` 產生的整份價目表會蓋掉內建的更正，現在報表與 `doctor` 會提醒
- `audit` 不再把顧問模型與自動壓縮的用量誤報成快取失效；快取失效的原因依各家的快取有效時間判斷，不再一律用 5 分鐘
- 比較報表：因為小數計算誤差而不是 0 的金額，不再出現天文數字的百分比；四捨五入後是 0 的數字不再顯示負號
- 負的時區可以寫成 `--utc-offset -05:00`
- 讀不了 `.zst` 時的提示，改成用 uv、pipx 安裝的人也適用的做法
- 輸出接到 `head` 這類會提早結束的程式時，不再顯示錯誤訊息

### 穩定性與安全

- 壓縮檔解開後的大小有上限（8 GB），一次最多解出約 1 MB；`zstd` 指令卡住 60 秒會中止
- 解析行程被中止（例如記憶體不足）時自動重跑，只有真正造成問題的檔案會被略過並列出
- 輸出檔先寫暫存檔再整份換上去；多個 tokencost 可以同時執行
- CSV 裡以公式字元開頭的名稱會加上單引號；終端機與 Markdown 輸出會過濾控制字元

### 相容性

- 舊版不認得費率表裡的 `service_tiers`、`price_changes`、`prices_checked`
- 解析快取的格式改變，升級後第一次執行會重新解析
- 用 `watch --once --budget` 的排程要多處理結束代碼 4（見上面的修正）
- 以前用萬用字元（例如 `claude-opus-4-*`）自訂價格的人：內建價目表這次多了一些模型，名稱比較完整的規則優先。要繼續用自己的價格，請改寫成和 `tokencost rates` 列出的名稱完全相同

## [2.1.0] - 2026-12-17

- 新增 `compare`、`audit`、`watch`，以及 Gemini CLI、API 回應、CSV 格式
- 任何髒資料都不會讓程式中止

## 2.0.0（沒有公開發布）

- 費率表改成分層疊加；JSON 的 `rates_source` 改名為 `rates_sources`（不相容）
- 解析快取、推理費率、快取指標、HTML 報表

## 1.0.0（沒有公開發布）

- 第一版：Claude Code 與 Codex 的費用統計

[2.2.0]: https://github.com/jeff841117/TokenCost/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/jeff841117/TokenCost/releases/tag/v2.1.0
