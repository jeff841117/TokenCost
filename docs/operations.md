# 維運手冊

把 TokenCost 放進排程、CI 或團隊流程時要知道的事。指令與參數的完整說明見 [README](../README.md)，版本差異見 [CHANGELOG](../CHANGELOG.md)。

## 1. 安裝與第一次檢查

```powershell
uv tool install "tokencost[zst] @ git+https://github.com/jeff841117/TokenCost"
```

```powershell
tokencost doctor
```

`doctor` 檢查費率表、各工具的紀錄資料夾、壓縮檔能不能讀、快取能不能寫、能不能開子行程。
有 `[錯誤]` 時結束代碼為 1，要先處理，否則金額會不準。`[注意]` 不會讓結束代碼變成 1，但提到價目表的會影響金額，請照箭頭後面的說明處理。
排程機器上建議每次升級後跑一次。

TokenCost 只讀紀錄檔，不連網，也不會修改紀錄。會寫入的只有：指定的輸出檔、解析快取、`init-rates` 產生的費率表。

## 2. 結束代碼

| 代碼 | 意思 | 排程與 CI 該怎麼做 |
|---|---|---|
| 0 | 成功；有設上限時表示沒有超過 | 繼續 |
| 1 | 執行失敗：找不到紀錄（`watch` 除外）、寫不進輸出檔、內部錯誤 | 看標準錯誤，通知維護者 |
| 2 | 參數或費率表有問題 | 修設定；重試沒有用 |
| 3 | 超過上限（`--fail-over`，或 `watch --once` 的 `--budget`） | 通知負責花費的人 |
| 4 | 沒有超過上限，但資料不完整，不能當作通過 | 看標準錯誤列出的原因 |
| 130 | 被 Ctrl+C 中斷 | — |

代碼 4 的原因會逐項列出（檔案的問題會舉一個例子）：模型沒有費率、計價方案沒有倍率、檔案讀不到、資料夾列不出內容（沒有權限或路徑太長）、有壞行、
認不出格式或有模型回覆卻找不到用量（可能是工具改了紀錄格式）、壓縮檔沒有解壓方式。
這些情況算出來的金額都偏低，所以不算通過。確定可以接受時加 `--allow-incomplete`，這時只看金額。
已經超過上限時一律是 3，不管資料完不完整。

- 偶爾出現一次、下次就恢復，通常是紀錄剛好寫到一半，不用處理
- 程式當掉留下的半行紀錄不會自己恢復，要等那個檔案離開統計範圍（`--since` 之前，或 `watch` 往回看的時間以外）；看過檔案、確定沒有影響時可以先加 `--allow-incomplete`
- 「找不到用量」要整個檔案一筆用量都讀不到才會檢查，而且主要看開頭 40 行。同一個檔案後半段才改格式的，查不出來

`watch --once --budget` 用同樣的規則，另外有三點不同：

- 一個紀錄檔都找不到（例如排程用錯帳號）也是 4，不是 1
- 剛好用完預算就算超過（3）；`--fail-over` 則是剛好等於上限算通過
- 只看最近動過的檔案（區塊模式往回 24 小時或 4 個視窗，取較長的；滾動模式就是視窗長度），更舊的 `.zst` 不影響結果

沒有設 `--budget` 時沒有東西要判斷，一律是 0。

有加 `--since` 時，確定在起始日之前就沒再動過的檔案不影響這段期間的金額，它們的壞行、讀取失敗與認不出格式不會讓結果變成 4。
三種例外不管多舊都算資料不完整：讀不到修改時間的檔案、沒有解壓方式的 `.zst`、列不出內容的資料夾。

## 3. 每日排程

### Windows 工作排程器

把下面存成 `C:\Tools\tokencost-daily.ps1`：

```powershell
$day = (Get-Date).AddDays(-1).ToString('yyyy-MM-dd')
$out = "$env:USERPROFILE\TokenCostReports"
New-Item -ItemType Directory -Force $out | Out-Null
cmd /c "tokencost report --since $day --until $day --format json --output ""$out\$day.json"" --fail-over 50 2> ""$out\$day.log"""
$code = $LASTEXITCODE
if ($code -ne 0) { Add-Content "$out\alerts.log" "$day exit code $code" }
exit $code
```

透過 `cmd /c` 執行，是因為 Windows PowerShell 5.1 自己用 `2>` 存標準錯誤時會重新轉碼，中文變成亂碼。
腳本裡刻意只用英文：5.1 會把沒有 BOM 的 UTF-8 腳本當成系統編碼來讀；要寫中文時，請把檔案存成「UTF-8（含 BOM）」。

登記成每天早上 9 點執行：

```powershell
Register-ScheduledTask -TaskName "TokenCost 每日報表" -Trigger (New-ScheduledTaskTrigger -Daily -At 9am) -Action (New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File C:\Tools\tokencost-daily.ps1")
```

要用**產生紀錄的那個帳號**執行，否則會找不到 `~/.claude` 與 `~/.codex`。

### Linux、macOS（cron）

先建立放報表的資料夾。沒有這個資料夾時，下面那一行什麼都不會執行，也不會留下紀錄：

```bash
mkdir -p ~/tokencost
```

```bash
0 9 * * * d=$(date -d yesterday +\%F) && ~/.local/bin/tokencost report --since "$d" --until "$d" --format json -o ~/tokencost/"$d".json --fail-over 50 2>> ~/tokencost/cron.log || echo "$d 需要處理" >> ~/tokencost/alerts.log
```

（macOS 的 `date` 用 `date -v-1d +\%F`。）

### 排程要注意的事

- **紀錄會被清掉**：Claude Code 預設會刪除 30 天前的紀錄（`cleanupPeriodDays`）。要保留長期數字，請每天存一份 JSON，不要等到月底才算
- **同一天的數字之後可能變多**：工作還在進行時，當天的紀錄還沒寫完。排程算「昨天」比較穩定
- **時區**：日期預設用 UTC+08:00 切日。排程機器在別的時區時明確指定 `--utc-offset`
- **輸出檔是整份換上去的**：讀取的程式不會讀到寫一半的內容。Windows 上目標檔案被別的程式開著時會重試約 2 秒，仍然不行就回傳 1，原本的檔案不變
- **可以同時執行**：多個 tokencost 同時跑不會互相影響，快取最多是少沿用一些結果

## 4. CI 閘門

讓一次自動化任務的花費超過 5 美元時失敗：

```yaml
- name: 檢查這次任務的 API 費用
  run: tokencost report --input ./agent-logs --fail-over 5 --redact --format json --output cost.json
```

和上一版比較，貴超過 10% 時失敗：

```yaml
- run: tokencost compare baseline-logs new-logs --fail-over 10
```

- `report --fail-over 金額`：比總費用；`audit --fail-over 金額`：比估算浪費的合計；`compare --fail-over 百分比`：比 B 的總費用比 A 多出多少
- 金額以 `--currency` 計
- 剛好等於上限算通過。`compare` 的 A 是 0 元時算不出百分比，回傳 4
- 判斷結果也寫在 JSON 的 `gate` 欄位：`status` 是 `pass`、`exceeded` 或 `incomplete`，`problems` 是資料不完整的原因

## 5. 超過預算時通知

```powershell
tokencost watch --budget 20 --on-alert "powershell -NoProfile -ExecutionPolicy Bypass -File C:\Tools\notify.ps1"
```

達到警告門檻（`--warn`，預設 80%）與超過預算時各執行一次。花費要降到門檻的 90% 以下（例如進入新的區塊）才會再次通知，
在門檻附近來回不會重複。指令失敗（結束代碼不是 0）時下一次更新會再試；超過 30 秒沒有結束就算失敗。
通知指令自己的輸出不會顯示，看到「通知指令執行失敗」時，先在終端機單獨執行一次那個指令，才看得到原因。

指令可以讀這些環境變數：

| 變數 | 內容 |
|---|---|
| `TOKENCOST_LEVEL` | `warn` 或 `over` |
| `TOKENCOST_COST`、`TOKENCOST_BUDGET`、`TOKENCOST_CURRENCY` | 目前花費、預算、幣別 |
| `TOKENCOST_USED_PERCENT` | 用掉預算的百分比 |
| `TOKENCOST_REQUESTS`、`TOKENCOST_MODE` | 請求數、視窗模式 |
| `TOKENCOST_WINDOW_START`、`TOKENCOST_WINDOW_END` | 視窗的開始與重置時間（UTC）；滾動視窗沒有結束時間 |

`notify.ps1` 的例子（送到自己的 webhook；要寫中文時請存成「UTF-8（含 BOM）」）：

```powershell
$ErrorActionPreference = 'Stop'
$text = "TokenCost ${env:TOKENCOST_LEVEL}: $env:TOKENCOST_COST / $env:TOKENCOST_BUDGET $env:TOKENCOST_CURRENCY"
$body = [Text.Encoding]::UTF8.GetBytes((@{ text = $text } | ConvertTo-Json))
Invoke-RestMethod -Method Post -Uri $env:MY_WEBHOOK_URL -ContentType "application/json; charset=utf-8" -Body $body
```

第一行不能省略：沒有它的話，webhook 連不上時 PowerShell 仍然回報成功，`watch` 就不會再試。

不想讓 `watch` 一直開著時，用排程每隔幾分鐘執行 `tokencost watch --once --budget 20`，看結束代碼：3 是超過預算；
4 是讀不到完整的資料，不能當作沒超過。要拿數字就加 `--format json`，`problems` 是資料不完整的原因。

PowerShell 會依主控台編碼轉碼指令的輸出，JSON 裡有中文（專案路徑、`problems`）時常常解析失敗。接管線之前先執行：

```powershell
[Console]::OutputEncoding = [Text.Encoding]::UTF8
```

或是用 `report --output` 存檔，再用 `Get-Content 檔案 -Raw -Encoding UTF8 | ConvertFrom-Json` 讀。

## 6. 多人、多台機器彙整

- **要正確去重就要彙整原始紀錄**：把每台機器的紀錄資料夾複製到同一處，用 `--input` 一起算。同一次請求出現在好幾份檔案時只算一次
- 只要複製放紀錄的子資料夾，登入資料與設定不要跟著複製：`.claude/projects`、`.codex/sessions`、`.codex/archived_sessions`、`.gemini/tmp`。
  外層的 `.claude`、`.codex`、`.gemini` 保留原本的名稱，TokenCost 才分得出哪些是紀錄、哪些是工具的其他檔案
- 每台機器各用一個 `--input`：其中一台沒有任何紀錄檔（例如同步失敗）時會提醒。這只是提醒，結束代碼不變
- **只彙整 JSON 結果**比較省空間，但跨機器重複的紀錄（例如同步過的資料夾）會被重複加總。彙整前確認每份 JSON 的
  `rates_fingerprint`、`currency`、`utc_offset` 相同，否則是用不同的價格或切日方式算出來的
- 紀錄檔含有完整的對話內容；只需要金額時，請在各自的機器上算好，再用 `--redact` 輸出

## 7. 交給別人之前：遮蔽

`report`、`html`、`compare`、`audit` 加上 `--redact`，專案、session 與檔案路徑會換成 `project-1a2b3c4d5e` 這樣的代號；金額、token、模型與日期不變。

- 預設每次執行的代號都不同，只在同一份輸出裡一致
- 要跨月份比較同一個專案，設定環境變數 `TOKENCOST_REDACT_KEY`（任意一段夠長的隨機文字）。知道這把金鑰的人可以拿專案名稱去比對代號，所以要和報表分開保管
- `--label-a`、`--label-b`、`--title`、輸出檔名與模型名稱是照原樣輸出的，不要在裡面寫機密

## 8. 更新價格

內建價格超過 90 天沒有重新核對時，報表、比較、稽核與 `doctor` 都會提醒。處理方式：

1. 升級 tokencost（內建價格跟著版本更新），或
2. 自己核對：到費率表註解裡的官方網址查價，把有變的模型寫進 `~/.tokencost/rates.toml`，並寫上 `prices_checked = 查價日期`

```powershell
tokencost rates
```

改完用上面的指令確認：有錯會指出是哪個模型的哪一項；成功會列出每個模型用的是哪一份價格，以及整份費率的**指紋**。
指紋只和價格有關；兩份報表的指紋相同，表示計價方式完全一樣。

- 已經公布的調價用 `price_changes` 寫生效日，不要直接蓋掉舊價，否則歷史用量會用新價重算
- 團隊共用費率表：放在共用位置，用 `TOKENCOST_RATES` 指過去
- `init-rates` 會複製整份價目表。之後內建價格更新時，複製過的模型不會跟著變；只留下真正要改的模型就好

## 9. JSON 格式與相容性

- 每份 JSON 都有 `schema_version`（目前是 1）與 `command`。正式定義用 `tokencost schema report` 這樣的指令印出（`report`、`compare`、`audit`、`watch`、`rates`、`doctor`）
- 新增欄位時版本不變，讀取的程式要忽略不認得的欄位；刪除、改名、改意思時版本加 1，並寫進變更紀錄
- 給人看的文字（提醒、`headline`、錯誤訊息）可能調整，不要用程式解析

## 10. 升級與回復

```powershell
uv tool install --force git+https://github.com/jeff841117/TokenCost
```

- 用 pipx 裝的改用 `pipx install --force git+https://github.com/jeff841117/TokenCost`
- 安裝時網址後面有版本標籤（例如 `@v2.1.0`）的，`uv tool upgrade tokencost` 只會顯示「Nothing to upgrade」，不會換成新版；
  沒有標籤的才能用。升級後用 `tokencost --version` 確認
- `pipx upgrade` 遇到有標籤的安裝，可能建議執行 `pipx install --force tokencost`，不要照做：那會換成 PyPI 上不相關的套件
- 升級後第一次執行會重新解析全部紀錄（舊版的快取作廢），之後恢復正常速度
- 回到舊版：`uv tool install --force git+https://github.com/jeff841117/TokenCost@07970f4`（2.2.0 之前主分支的最後一版；
  不要用標籤 `v2.1.0`，它的長上下文門檻是錯的）。舊版的 Gemini 價格從 2027-01-01 起會過時，也不認得 `service_tiers`、`price_changes`、`prices_checked`，
  自訂費率表用了這些設定時會拒絕執行：刪掉 `service_tiers`、`prices_checked` 那幾行，以及每一段 `[[models."…".price_changes]]`
  （從這個標題到下一個標題之前，整段都要刪）。整份都是 2.2.0 的 `init-rates` 產生的，直接把檔案改名就好
- 要備份的只有 `~/.tokencost/rates.toml`。快取可以隨時刪除：`tokencost cache --clear`

## 11. 容量

用 [`benchmarks/stress.py`](../benchmarks/stress.py) 實測的數字（細節見 [BENCHMARK](../BENCHMARK.md)）：

- 100 萬次請求（280 個檔案、內容 1.6 GB，含壓縮檔）：約 10 秒，整個行程樹約 0.7 GB 記憶體；沿用快取約 7 秒
- 記憶體和請求數成正比，和檔案大小無關。記憶體不夠時用 `--jobs 2` 減少行程數，或用 `--input` 分批算
- 單一壓縮檔解開後最多讀 8 GB，單行最多 64 MB；超過的部分不讀，並回報是哪個檔案

## 12. 疑難排解

| 狀況 | 原因與處理 |
|---|---|
| 沒有找到任何紀錄 | 執行的帳號不對，或紀錄在別的資料夾：先跑 `tokencost doctor`，再用 `--claude-dir`／`--codex-dir` 指定 |
| 金額和官方帳單不同 | TokenCost 算的是牌價。帳單另有折扣、稅、網頁搜尋等工具費、快取存放費；也可能有別台機器的用量。README 的「已知限制」列出紀錄裡看不到的項目 |
| 模型顯示「未定價」 | 費率表沒有這個模型：升級 tokencost，或自己加進 `~/.tokencost/rates.toml` |
| 提醒「計價方案沒有倍率」 | 紀錄用了 Fast、Flex 之類的方案，但費率表沒寫倍率，先以牌價計：在模型的 `service_tiers` 補上 |
| 提醒「對話壓縮沒有留下用量」 | Claude Code 壓縮對話時不寫用量，這是紀錄格式的限制，實際花費會比報表多一些 |
| 解析行程被中止 | 多半是記憶體不足：用 `--jobs 1` 或 `--jobs 2` 重跑。只有列出的檔案沒有計入 |
| 每次都要重新解析、很慢 | 快取寫不進去：`tokencost cache` 看位置，`tokencost doctor` 看原因，或用 `TOKENCOST_CACHE_DIR` 改位置 |
| 改了費率但數字沒變 | 自訂的模型名稱沒有對上：`tokencost rates` 看每個模型用的是哪一份價格 |
| 內部錯誤 | 設定 `TOKENCOST_DEBUG=1` 重跑，取得完整的錯誤內容；內容可能含有檔案路徑，貼出去之前先檢查 |
