# TokenCost

[![CI](https://github.com/jeff841117/TokenCost/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jeff841117/TokenCost/actions/workflows/ci.yml)

**繁體中文** | [English](README.en.md)

把 Claude Code、Codex、Gemini CLI 等 AI 開發工具留下的執行紀錄，換算成「如果改用 API 付費，要花多少錢」的命令列工具；
也能**並排比較**兩個工具跑同一個任務的花費、**找出浪費**（快取失效、Context 膨脹、疑似死循環），以及**即時監控**訂閱額度視窗。

![HTML 報表預覽（示範資料）](docs/images/report-preview.png)

## 專案定位

用 AI 寫程式時，訂閱方案看不出每個專案、每天、每個模型實際用掉多少。TokenCost 直接讀本機紀錄，不連網、不改任何檔案，
依你可以自己修改的價目表換算成 API 牌價。它是事後檢查：可以發現超過上限，但擋不住已經送出的請求。適合用來：

- **比較 AI 開發的成本**：同一個需求交給不同工具或流程做，各花多少 token、多少錢、燒得多快（`tokencost compare`）
- **找出額度殺手**：哪幾次快取失效、哪些 session 的脈絡過長、哪裡疑似卡在死循環，各浪費多少（`tokencost audit`）
- **盯住訂閱額度**：目前 5 小時區塊已經用了多少、照這個速度什麼時候用完（`tokencost watch`）
- **追蹤花費與快取效益**：哪個專案、哪個月份、哪個模型最燒錢，快取命中率多高、因快取省了多少
- **評估要不要改用 API**：把訂閱期間的實際用量，換算成 API 計價的金額（美元或新台幣）

特點：

- **多種紀錄格式**：Claude Code、Codex（含 `.jsonl.zst` 壓縮檔）、Gemini CLI 的本機紀錄，以及代理工具記下的
  API 回應（Anthropic／OpenAI／DeepSeek／Gemini）與 CSV 用量表；`--input` 指定的檔案會自動偵測格式
- **完整計價**：輸入、輸出、推理（thinking）、快取寫入 5 分鐘／1 小時、快取讀取分開計價；超過門檻整筆改套長上下文費率；
  Fast、Ultrafast、Batch、Flex、Priority、指定美國區依官方倍率計價；調過價的模型依每筆用量的時間選價
- **快取指標**：快取命中率、因快取省下的金額、快取節省率
- **內建價目表**涵蓋 Claude、OpenAI／Codex、Gemini、DeepSeek 主流模型（附官方來源與查價日期），可以分層覆寫
- **幣別**：USD、TWD（匯率有預設值，可以設定或用參數覆寫）
- **輸出**：終端機表格、JSON、CSV，以及**離線的深色 HTML 報表**（單一檔案，不載入任何外部資源）
- **快又省記憶體**：逐行串流解析、多行程平行處理；沒有變動的紀錄檔沿用解析快取（實際使用紀錄第二次執行快約 7 倍，見 [BENCHMARK.md](BENCHMARK.md)）
- **接進自動化**：花費超過上限時回傳固定的結束代碼（`--fail-over`）、超過預算時執行指定指令（`--on-alert`）、
  JSON 有版本號與[正式定義](#json-的正式定義)、可以遮蔽專案名稱（`--redact`）；排程與 CI 的做法見[維運手冊](docs/operations.md)
- 自動去除重複紀錄；壞掉的行、截斷的壓縮檔、解開後異常巨大的壓縮檔、亂碼、超大單行都不會讓程式中止，最後告訴你略過了什麼
  （以 1,700 多個隨機破壞的檔案做模糊測試，並用獨立寫的程式核對 100 萬次請求的金額）
- 只用 Python 標準函式庫，沒有必要的第三方套件

## 安裝

需要 **Python 3.11 以上**。

從 GitHub 安裝成全域指令（任選一種）：

```powershell
uv tool install git+https://github.com/jeff841117/TokenCost
```

```powershell
pipx install git+https://github.com/jeff841117/TokenCost
```

要升級，執行 `uv tool install --force` 或 `pipx install --force` 加上同一個網址（[維運手冊](docs/operations.md)第 10 節）。

要固定版本，在網址後面加上版本標籤（例如 `git+https://github.com/jeff841117/TokenCost@v2.2.0`）；
也可以從 [Releases](https://github.com/jeff841117/TokenCost/releases) 下載 wheel 檔，再用 `uv tool install` 或 `pipx install` 安裝那個檔案。

> PyPI 上的 `tokencost` 是另一個不相關的套件，請不要用 `pip install tokencost` 安裝。

開發時先取得原始碼，再用可編輯安裝（改了程式碼立刻生效）：

```powershell
git clone https://github.com/jeff841117/TokenCost.git
cd TokenCost
pip install -e ".[dev]"
```

裝好之後，檢查這台電腦能不能正常統計：

```powershell
tokencost doctor
```

不想安裝也可以在專案資料夾裡直接執行 `python -m tokencost`。執行期不需要任何第三方套件。

### 讀取壓縮紀錄（`.zst`）

Codex 會把舊的 session 壓縮成 `.jsonl.zst`。TokenCost 依序找下面任一種解壓方式，有就用，**不需要特別安裝**：

1. Python 3.14 以上內建的 `compression.zstd`
2. 已經裝好的 `zstandard` 套件（安裝時加上 `[zst]` 會一併安裝，例如 `uv tool install "tokencost[zst] @ git+https://github.com/jeff841117/TokenCost"`）
3. 系統 PATH 上的 `zstd` 命令列工具

三種都沒有時，壓縮檔會被略過，報表最後會告訴你略過了幾個。

## 快速開始

用專案附的範例紀錄試跑。範例只在原始碼裡，先下載：

```powershell
git clone https://github.com/jeff841117/TokenCost.git
cd TokenCost
tokencost --input examples/sample-logs
```

只會讀這個資料夾，不會讀你的真實紀錄：

```text
日期        專案   模型               請求數  長上下文    輸入   輸出  快取寫入  快取讀取  命中率  費用(USD)  快取省下
----------  -----  -----------------  ------  --------  ------  -----  --------  --------  ------  ---------  --------
2026-12-01  alpha  claude-opus-5-5         1         0   1,000  2,000    30,000   100,000   76.3%       0.27      0.29
2026-12-02  alpha  claude-future-9         1         0     100    100         0         0    0.0%     未定價         —
2026-12-02  alpha  claude-sonnet-5-5       1         1     500  1,000         0   300,000   99.8%       0.04      0.57
2026-12-02  beta   gpt-6.2-sol             2         0  60,000  3,000         0   240,000   80.0%       0.17      0.46
----------  -----  -----------------  ------  --------  ------  -----  --------  --------  ------  ---------  --------
合計                                       5         1  61,600  6,100    30,000   640,000   87.5%      0.49*      1.32
掃描 3 個檔案（Claude Code 2、Codex 1），5 次請求（已合併 3 筆重複紀錄），耗時 0.0 秒。
費率表：(內建預設費率表)；金額以 USD 計；長上下文門檻：單次輸入（含快取讀寫）> 200,000 token（模型另有設定者除外）；日期以 UTC+08:00 切日。
注意：以下模型在費率表找不到費率，金額沒有算進去（標「未定價」或 *）：claude-future-9（1 次）
注意：略過 1 行無法解析的紀錄（1 個檔案，例如 examples\sample-logs\claude\projects\D--demo-alpha\session-1.jsonl（1 行））。
```

- **命中率**：快取讀取 ÷ 全部輸入（輸入＋快取寫入＋快取讀取）
- **快取省下**：快取讀寫的 token 若都當一般輸入計價要花的錢 − 實際花的錢（快取寫入比一般輸入貴，所以可能是負的）
- 費用後面的 `*`：有部分請求找不到費率，金額只包含有費率的部分；「未定價」：全部找不到費率
- 表格與 JSON/CSV 印在**標準輸出**，掃描摘要與提醒印在**標準錯誤**，導向檔案或其他程式時資料不會混進提醒

統計自己的真實紀錄，什麼參數都不用加：

```powershell
tokencost
```

## 使用範例

```powershell
tokencost --by model --sort cost                  # 依模型，花最多的排前面
tokencost --by month,source --currency TWD        # 每月各工具花多少（新台幣，預設 1 USD = 33 TWD）
tokencost --currency TWD --exchange-rate 32.5     # 指定匯率
tokencost --by project --sort cost --limit 10     # 最花錢的 10 個專案（合計仍包含全部）
tokencost --by session --sort cost --limit 5      # 最花錢的 5 個 session
tokencost --since 2026-12-01 --until 2026-12-31   # 只看 12 月（含頭尾兩天）
tokencost --project MyApp --by date               # 某個專案每天的花費
tokencost --model opus --source claude            # 只看 Claude Code 的 Opus 系列

tokencost --input D:\logs                         # 統計指定資料夾（自動偵測每個檔案的格式）
tokencost --input proxy.log --adapter api         # 偵測不到時指定格式
tokencost formats                                 # 列出支援的格式

tokencost html                                    # 產生 tokencost-report.html
tokencost html -o 12月.html --since 2026-12-01 --currency TWD --top 20

tokencost --format json --output usage.json       # 匯出 JSON
tokencost --format csv  --output usage.csv        # 匯出 CSV（含 BOM，Excel 直接開）
tokencost --by date,project --csv usage.csv       # 畫面照樣印表格，另存一份 CSV
tokencost --format json -q | jq ".total"          # 交給其他程式處理（-q 關掉提醒）

tokencost compare runs\claude runs\codex           # 並排比較兩份紀錄
tokencost audit                                   # 找出快取失效、Context 膨脹、疑似死循環
tokencost watch --budget 20                       # 即時監控目前 5 小時區塊的消耗

tokencost --by tier,model                         # 依計價方案（標準、Fast、Batch…）與模型
tokencost --since 2026-12-01 --fail-over 50       # 超過 50 美元時結束代碼為 3
tokencost compare 上一版 新版 --fail-over 10       # 新版貴超過 10% 時結束代碼為 3
tokencost html --redact                           # 專案、session 與路徑換成代號，可以交給別人

tokencost doctor                                  # 檢查這台電腦能不能正常統計
tokencost cache                                   # 看解析快取的位置與大小（--clear 清除）
tokencost schema report                           # 印出 report --format json 的正式定義
tokencost rates                                   # 看疊好之後的價目表、每個模型的價格與來源
tokencost init-rates                              # 產生 ~/.tokencost/rates.toml，在裡面改價格
```

> PowerShell 會依主控台編碼重新轉碼指令的輸出，中文可能變亂碼，JSON 也可能因此解析失敗。
> 要存檔請用 `--output`，不要用 `>`；要用管線交給其他程式時，先執行 `[Console]::OutputEncoding = [Text.Encoding]::UTF8`。

## HTML 報表

`tokencost html` 產生單一 HTML 檔，雙擊就能用瀏覽器開啟，也可以直接寄給別人：

- **總覽 KPI**：總費用、總 Token、快取命中率、快取節省率（含省下的金額）、統計期間
- **費用趨勢**：每日費用折線圖（超過 120 天自動改成每月）；滑鼠移上去或用鍵盤左右鍵看每一天的金額
- **依模型、依專案（、依工具）的費用長條圖**：前 10 名，其餘合併成「其他」
- **高消耗 Session 排行**：依費用排序，列出專案、主要模型、開始時間、時長、請求數、Token、命中率
- 每張圖都附資料表；深色主題；所有 CSS、SVG、JS 都內嵌在檔案裡，並以 Content-Security-Policy 禁止載入外部資源
- 紀錄裡的專案路徑、模型名稱會經過 HTML 跳脫，報表裡不會執行任何來自紀錄的內容

上面的預覽圖是用壓測腳本產生的**示範資料**（`benchmarks/bench.py` 的產生器），不是真實用量。

## 並排比較（`compare`）

把兩份紀錄（檔案或資料夾，格式自動偵測）放在一起比，例如同一個 Benchmark 任務交給兩個 AI 工具各跑一次：

```powershell
tokencost compare runs\claude runs\codex --label-a Claude --label-b Codex
tokencost compare runs\a runs\b --format markdown -o 比較.md     # Markdown 表格，直接貼進筆記
tokencost compare runs\a runs\b --format html                    # 深色並排 HTML（預設 tokencost-compare.html）
tokencost compare runs\a runs\b --format json                    # 給其他程式
```

```text
Codex 比 Claude 便宜 $0.14，少 44.8%（$0.17 對 $0.32）。

指標               A：Claude  B：Codex  差額（B−A）      變化
-----------------  ---------  --------  -----------  --------
總費用                 $0.32     $0.17       -$0.14    -44.8%
請求數                     3         2           -1    -33.3%
總 Token              434.7K    303.0K      -131.7K    -30.3%
快取命中率             92.7%     80.0%     -12.7 pp         —
因快取省下             $0.86     $0.46       -$0.40    -47.0%
…（以上是節錄；另有 Session 數、輸入、輸出、快取讀寫、快取節省率、實際工作時間、每分鐘燃燒率、單筆金額 P50/P90/P99、
　　前 10% 請求佔費用、依模型的費用、金額分佈等）
```

指標：

| 指標 | 定義 |
|---|---|
| 總費用差額 | B − A，以及 (B − A) ÷ A 的百分比 |
| 快取命中率差異 | 兩邊命中率相差幾個百分點（pp） |
| 實際工作時間 | 所有請求依時間排序，相鄰間隔加總；超過 `--idle-gap`（預設 5 分鐘）的停頓不算，同時進行的 session 不重複計算 |
| 每分鐘燃燒率 | 總費用 ÷ 實際工作分鐘數 |
| 高消耗分佈 | 單筆請求金額的 P50／P90／P99／最高、最貴的 10% 請求佔總費用的比例，以及各金額區間的次數與金額 |

HTML 版另外有**累積費用燃燒曲線**（x 軸是自第一筆請求起經過的時間，線越陡代表花得越快）、依模型與依金額區間的分組長條圖，
以及兩邊最花錢的 Session。A 用藍色、B 用橙色，每張圖都有圖例與直接標註的數值。

![比較報表預覽（示範資料）](docs/images/compare-preview.png)

## 浪費與異常診斷（`audit`）

```powershell
tokencost audit                                  # 本機全部紀錄
tokencost audit runs\codex --since 2026-12-01
tokencost audit --context-threshold 150000 --top 20
tokencost audit --format markdown -o 稽核.md
```

```text
稽核範圍：5 次請求、2 個 session、總費用 $0.49（2026-12-01 – 2026-12-02），其中 1 次沒有費率

類型                        件數  涉及請求  估算浪費  佔總費用
--------------------------  ----  --------  --------  --------
快取失效                       0         0     $0.00      0.0%
Context 膨脹                   2         2     $0.03      7.0%
疑似死循環                     0         0     $0.00      0.0%
合計（同一次請求只算一次）                     $0.03      7.0%

== Context 膨脹（共 2 件，列出估算浪費最多的 2 件）==
期間                       專案   主要模型           Session       次數  最高輸入  涉及費用  估算浪費
-------------------------  -----  -----------------  ------------  ----  --------  --------  --------
2026-12-02 10:00 ～ 10:00  beta   gpt-6.2-sol        demo             1    250.0K     $0.14     $0.02
…
建議：
  • 脈絡過長時用壓縮（例如 /compact）或開新的 session，只帶需要的摘要過去。
  …
```

（上面是用 `--context-threshold 200000` 跑範例紀錄的結果，「…」是省略的部分。）三類問題都在同一個 session 裡依時間順序判斷：

| 類型 | 怎麼判斷 | 估算浪費 |
|---|---|---|
| **快取失效** | 上一回合已經快取了至少 2 萬 token（`--cache-min`），這一回合的快取讀取卻低於預期的一半（`--cache-drop`），而送出的內容並沒有變短。原因分成「閒置超過快取有效時間（Claude 5 分鐘或 1 小時，OpenAI 約 30 分鐘或 12 小時）」與「前面的內容、工具或模型有變動」 | 實際金額 − 假設那些 token 都命中快取時的金額 |
| **Context 膨脹** | 單次輸入（含快取）超過門檻（`--context-threshold`，預設 10 萬）；依 session 彙總 | 實際金額 − 把輸入壓在門檻以內時的金額（含長上下文加價） |
| **疑似死循環** | 連續 3 次以上輸出 token 數完全相同（`--repeat`，輸出至少 20 token）；或 60 秒內 15 次以上（`--loop-window`、`--loop-requests`）且平均輸出不超過 150 token（`--loop-max-output`） | 這一段除了第一次以外所有請求的金額 |

- 估算浪費都是**上限估計**：Context 膨脹假設超過門檻的部分都可以省掉，實際上有些脈絡是必要的
- 同一次請求被不同規則抓到時，合計只算一次，而且不超過那次請求本身的金額
- 死循環的預設門檻以實際使用紀錄校準（請求間隔中位數約 10 秒、輸出中位數約 420 token）；一般的工具呼叫本來就密集而且輸出很短，
  門檻太鬆會把正常工作當成死循環

## 即時監控（`watch`）

```powershell
tokencost watch --budget 20                          # 5 小時區塊、預算 20 美元，每 10 秒刷新
tokencost watch --window 5h --budget 600 --currency TWD
tokencost watch runs\codex --mode rolling --window 1h
tokencost watch --budget 20 --once                   # 只算一次就結束（超過預算時結束代碼為 3，資料不完整時為 4）
tokencost watch --budget 20 --once --at 2026-12-13T18:00
```

用範例紀錄執行 `tokencost watch examples/sample-logs --once --at 2026-12-02T12:00 --budget 0.5`：

```text
TokenCost watch · 5 小時區塊（對齊訂閱額度重置） · 2026-12-02 12:00:00
區塊：09:00 開始 → 14:00 重置（還有 2 小時）
費用：$0.17* ／ 預算 $0.50  ████████░░░░░░░░░░░░░░░░  34.8%
請求：3 次 · Token 303.2K（輸入 60.1K · 輸出 3.1K · 快取讀取 240.0K） · 快取命中率 80.0%
燃燒率：每分鐘 $0.0010（視窗內第一筆請求以來的平均）
預估：照目前速度，重置時約 $0.29；重置前不會達到預算
注意：1 次請求沒有費率，金額未計入（標 *）。
依模型：gpt-6.2-sol $0.17 · claude-future-9 未定價
注意：1 行紀錄無法解析，例如 examples\sample-logs\claude\projects\D--demo-alpha\session-1.jsonl。
預算檢查：無法判定。資料不完整，實際金額可能更高：1 次請求的模型沒有費率（claude-future-9）；1 行紀錄無法解析，例如 …。確定可以接受時加上 --allow-incomplete。
```

最後一行印在標準錯誤，結束代碼是 4：範例紀錄故意放了一個沒有費率的模型和一行壞掉的紀錄。

- **`block` 模式**（預設）：對齊訂閱制「每 5 小時重置」的額度。依時間順序看請求，目前區塊結束後的第一筆請求開始新的區塊，
  開始時間取那一筆所在的整點；目前時間落在區塊內就顯示這個區塊，否則顯示「目前沒有進行中的區塊」
- **`rolling` 模式**：最近 N 小時
- 用掉預算的 80%（`--warn`）以上顯示黃色警告，超過預算顯示紅色 ⛔；不是終端機或設了 `NO_COLOR` 時不使用顏色
- 每次刷新只重新解析有變動的檔案（記憶體裡的快取），而且只看最近修改過的檔案；結束時才把快取存檔
- `--on-alert 指令`：達到警告門檻、超過預算時各執行一次，用環境變數取得目前花費；在門檻附近來回不會重複通知。
  做法與變數見[維運手冊](docs/operations.md#5-超過預算時通知)
- `--once` 適合排程或 CI：只算一次，超過 `--budget` 時結束代碼 3；沒超過、但資料不完整時 4（原因和下一節的上限相同，
  一個紀錄檔都找不到也算），確定可以接受時加 `--allow-incomplete`；其餘是 0。加上 `--format json` 取得完整數字

## 上限與自動化

`report`、`audit`、`compare` 都可以加 `--fail-over`，讓排程或 CI 用結束代碼判斷花費有沒有超過：

```powershell
tokencost report --since 2026-12-01 --fail-over 50     # 總費用超過 50（以 --currency 計）
tokencost audit --fail-over 5                          # 估算浪費的合計超過 5
tokencost compare runs\baseline runs\new --fail-over 10  # B 的總費用比 A 多出的部分超過 10%
```

| 結果 | 結束代碼 |
|---|---|
| 沒有超過（剛好等於也算） | 0 |
| 超過 | 3 |
| 沒有超過，但資料不完整：模型沒有費率、計價方案沒有倍率、檔案或資料夾讀不到、有壞行、認不出格式或找不到用量 | 4 |

資料不完整時算出來的金額偏低，所以不當作通過，並在標準錯誤逐項列出原因；確定可以接受時加 `--allow-incomplete`。
報表照樣完整輸出，JSON 的 `gate` 欄位也有判斷結果。

### 遮蔽專案名稱

`report`、`html`、`compare`、`audit` 加上 `--redact`，專案、session 與檔案路徑會換成 `project-1a2b3c4d5e` 這樣的代號，
金額、token、模型與日期不變。預設每次執行的代號都不同；設定環境變數 `TOKENCOST_REDACT_KEY`（一段隨機文字）後，同一個專案每次的代號都相同。
自己指定的 `--label-a`、`--title` 與輸出檔名會照原樣輸出。

## 支援的紀錄格式

| 名稱 | 來源 | 格式 | 預設位置 |
|---|---|---|---|
| `claude` | Claude Code | JSONL | `~/.claude/projects/**`（或 `$CLAUDE_CONFIG_DIR`） |
| `codex` | Codex | JSONL、JSONL.zst | `~/.codex/sessions/**`、`~/.codex/archived_sessions/**`（或 `$CODEX_HOME`） |
| `gemini` | Gemini CLI | JSONL、JSON | `~/.gemini/tmp/*/chats/**` |
| `api` | 代理工具、閘道或自己的程式記下的 API 回應 | JSONL、JSON | 用 `--input` 指定 |
| `csv` | 用量明細表（例如 API 後台匯出） | CSV | 用 `--input` 指定 |

- **沒有 `--input` 時**統計本機三種工具的預設資料夾（不存在就略過）；有 `--input` 時只統計指定的檔案或資料夾，
  每個檔案自動偵測格式（看檔案開頭的內容），偵測不到的會列在提醒裡，可以用 `--adapter` 指定
- **指定 `.claude`、`.codex`、`.gemini` 這幾個資料夾時**（例如從別台機器複製過來的），只讀裡面放紀錄的子資料夾，
  不讀設定、登入資料、輸入歷史與附屬檔。是看資料夾名稱判斷的，所以複製時請保留原本的名稱
- **API 回應紀錄**：每行一個回應（或包在 `response`／`data`／`body`／`result`／`message` 欄位裡），認得 Anthropic、
  OpenAI（Chat Completions、Responses、嵌入）、DeepSeek、Gemini 的用量欄位；時間取 `timestamp`／`created_at`／`created` 等欄位
- **批次 API 的結果檔**：OpenAI、Anthropic、Gemini 下載回來的 `.jsonl` 可以直接讀，以批次方案計價；失敗的項目不計。
  檔案裡沒有時間時用檔案的修改時間，並在最後提醒有幾次
- **CSV**：每一列要是一次請求（彙總過的報表會誤套長上下文加價），第一列是欄位名稱，需要時間、模型與至少一個 token 欄位；`input_tokens` 是不含快取的輸入，
  `prompt_tokens` 視為含快取（會扣掉快取讀取）；選填的 `service_tier` 欄寫計價方案（`batch`、`flex`、`fast` 等）。
  完整欄位別名見 [`tokencost/adapters/csv_logs.py`](tokencost/adapters/csv_logs.py)

## 指令與參數

省略指令時等同 `report`，所以 `tokencost --by model` 就是 `tokencost report --by model`。

| 指令 | 用途 |
|---|---|
| `report`（預設） | 統計並輸出表格、JSON 或 CSV |
| `html` | 產生離線 HTML 報表 |
| `compare PATH_A PATH_B` | 並排比較兩份紀錄（表格、Markdown、JSON、HTML） |
| `audit [PATH ...]` | 找出快取失效、Context 膨脹、疑似死循環與估算浪費 |
| `watch [PATH ...]` | 即時監控目前視窗（5 小時區塊或滾動視窗）的消耗與預算 |
| `rates` | 顯示疊好之後的價目表（同時檢查格式）；可以加 `--rates`、`--format json` |
| `formats` | 列出支援的紀錄格式 |
| `doctor` | 檢查費率表、紀錄資料夾、解壓方式、快取與子行程；有錯誤時結束代碼為 1；可以加 `--rates`、`--claude-dir`、`--codex-dir`、`--gemini-dir`、`--format json` |
| `cache [--clear]` | 顯示或刪除解析快取 |
| `schema NAME` | 印出各指令 JSON 輸出的正式定義 |
| `init-rates [FILE] [--force]` | 產生可以修改的價目表（預設 `~/.tokencost/rates.toml`） |

### 共用的參數

`report`、`html`、`compare`、`audit`、`watch` 都可以用下面的參數（`--input` 與各工具資料夾只有 `report`、`html` 有；其他指令用位置參數指定路徑，不給時用本機紀錄）。

| 參數 | 預設 | 說明 |
|---|---|---|
| `-i`, `--input PATH` | 本機工具的預設資料夾 | 改統計這些檔案或資料夾（可重複） |
| `--adapter NAME` | `auto` | `--input` 檔案的格式：`auto`、`claude`、`codex`、`gemini`、`api`、`csv` |
| `--claude-dir`、`--codex-dir`、`--gemini-dir DIR` | 見上表 | 本機工具的資料夾（用參數指定的資料夾不存在時會報錯；不能和 `--input` 一起用） |
| `--rates FILE` | — | 再疊一層價目表（可重複，見下方「價目表」） |
| `--jobs N` | CPU 核心數（最多 8） | 平行解析的行程數 |
| `--no-cache` | — | 不使用也不更新解析快取 |
| `--since DATE`、`--until DATE` | — | 日期範圍（含頭尾），`YYYY-MM-DD`，依 `--utc-offset` 的當地日期 |
| `--project TEXT`、`--model TEXT` | — | 只算路徑／模型名稱包含這段文字的（不分大小寫） |
| `--source NAME` | `all` | 只算一種來源：`claude`、`codex`、`gemini`、`api`、`csv` |
| `--utc-offset OFFSET` | `+08:00` | 用哪個時區切日：`+08:00`、`+8`、`-05:00`、`-5`、`+05:30`、`UTC+8`，範圍 ±14 小時 |
| `--currency CODE` | 價目表幣別（USD） | 金額換成這個幣別，例如 `TWD` |
| `--exchange-rate RATE` | 價目表的 `[exchange_rates]` | 1 單位價目表幣別 = 多少 `--currency` |

`report`、`html`、`compare`、`audit` 另有：

| 參數 | 說明 |
|---|---|
| `--redact` | 專案、session 與檔案路徑換成代號，見「[遮蔽專案名稱](#遮蔽專案名稱)」 |
| `--fail-over LIMIT` | 超過上限時結束代碼為 3，見「[上限與自動化](#上限與自動化)」（`html` 沒有） |
| `--allow-incomplete` | 搭配 `--fail-over`：資料不完整時也照算出來的金額判斷（`html` 沒有） |

### `report` 專用

| 參數 | 預設 | 說明 |
|---|---|---|
| `--by FIELDS` | `date,project,model` | 分組欄位，用逗號組合：`date`、`month`、`project`、`model`、`source`、`session`、`tier`（計價方案） |
| `--sort KEY` | `key` | `key` 依分組欄位由小到大；`cost`、`tokens`、`requests` 由大到小 |
| `--limit N` | 全部 | 只列出前 N 列；合計仍包含全部（對表格、JSON、CSV 都有效） |
| `--format FORMAT` | `table` | `table`、`json`、`csv` |
| `-o`, `--output FILE` | 畫面 | 寫到檔案。CSV 檔含 BOM（Excel 用），印在畫面上的 CSV 不含 |
| `--csv FILE` | — | 畫面輸出不變，另外存一份 CSV |
| `-q`, `--quiet` | — | 不印掃描摘要與提醒 |

### `html` 專用

| 參數 | 預設 | 說明 |
|---|---|---|
| `-o`, `--output FILE` | `tokencost-report.html` | 報表檔名 |
| `--top N` | 10 | Session 排行列出前幾名 |
| `--title TEXT` | `TokenCost 用量報表` | 報表標題 |
| `-q`, `--quiet` | — | 不印掃描摘要與提醒 |

### `compare` 專用

| 參數 | 預設 | 說明 |
|---|---|---|
| `PATH_A`、`PATH_B` | — | 兩份紀錄（檔案或資料夾） |
| `--label-a`、`--label-b TEXT` | 路徑的名稱 | 兩邊的名稱 |
| `--format FORMAT` | `table` | `table`、`markdown`、`json`、`html` |
| `-o`, `--output FILE` | 畫面（html 為 `tokencost-compare.html`） | 寫到檔案 |
| `--title TEXT` | `TokenCost 比較報表` | HTML 標題 |
| `--idle-gap MINUTES` | 5 | 超過幾分鐘的停頓不算進實際工作時間 |
| `-q`, `--quiet` | — | 不印掃描摘要與提醒 |

### `audit` 專用

| 參數 | 預設 | 說明 |
|---|---|---|
| `PATH ...` | 本機紀錄 | 紀錄檔或資料夾 |
| `--context-threshold TOKENS` | 100,000 | 單次輸入超過多少算 Context 膨脹 |
| `--cache-min TOKENS` | 20,000 | 上一回合至少快取多少才判斷快取失效 |
| `--cache-drop RATIO` | 0.5 | 快取讀取低於預期的多少比例算失效 |
| `--loop-window SECONDS` | 60 | 疑似死循環：多少秒內 |
| `--loop-requests N` | 15 | 疑似死循環：至少幾次請求 |
| `--loop-max-output TOKENS` | 150 | 疑似死循環：平均輸出不超過多少算低產出 |
| `--repeat N` | 3 | 輸出完全相同的請求連續幾次算疑似死循環 |
| `--format FORMAT` | `table` | `table`、`markdown`、`json` |
| `-o`, `--output FILE` | 畫面 | 寫到檔案 |
| `--top N` | 10 | 每一類列出前幾件 |
| `-q`, `--quiet` | — | 不印掃描摘要與提醒 |

### `watch` 專用

| 參數 | 預設 | 說明 |
|---|---|---|
| `PATH ...` | 本機紀錄 | 紀錄檔或資料夾 |
| `--window DURATION` | `5h` | 視窗長度，例如 `5h`、`90m`（沒寫單位時是小時；1 分鐘到 30 天） |
| `--mode MODE` | `block` | `block`：對齊訂閱額度重置的區塊；`rolling`：最近 N 小時 |
| `--budget AMOUNT` | — | 視窗的預算（以 `--currency` 計） |
| `--warn RATIO` | 0.8 | 用掉預算的多少比例開始警告 |
| `--interval DURATION` | `10s` | 更新間隔（至少 1 秒） |
| `--once` | — | 只算一次就結束；超過 `--budget` 時結束代碼為 3，沒超過但資料不完整時為 4 |
| `--allow-incomplete` | — | 搭配 `--once` 與 `--budget`：資料不完整時也照算出來的金額判斷 |
| `--format FORMAT` | `table` | `table`、`json`；`json` 要和 `--once` 一起用 |
| `--on-alert COMMAND` | — | 達到警告門檻、超過預算時各執行一次（需要 `--budget`） |
| `--at DATETIME` | 現在 | 改看某個時間點，例如 `2026-12-13T18:00`（沒寫時區時依 `--utc-offset`） |
| `--no-color` | — | 不使用顏色 |

### 環境變數

| 變數 | 說明 |
|---|---|
| `TOKENCOST_RATES` | 再疊一層價目表（在 `~/.tokencost/rates.toml` 之後、`--rates` 之前） |
| `TOKENCOST_CACHE_DIR` | 解析快取的位置（預設 Windows `%LOCALAPPDATA%\tokencost\Cache`、macOS `~/Library/Caches/tokencost`、其他 `~/.cache/tokencost`） |
| `CLAUDE_CONFIG_DIR`、`CODEX_HOME` | Claude Code、Codex 的資料夾（與工具本身用的變數相同） |
| `TOKENCOST_ZSTD` | 指定解壓方式：`stdlib`、`zstandard`、`cli`，或 `none` 不讀壓縮檔 |
| `TOKENCOST_REDACT_KEY` | `--redact` 用的金鑰：設定後同一個名稱每次的代號都相同 |
| `TOKENCOST_DEBUG` | 設成 `1` 時，內部錯誤顯示完整的 traceback |
| `NO_COLOR` | 設定任何值時，`watch` 不使用顏色 |

### 結束代碼

| 代碼 | 意思 |
|---|---|
| 0 | 成功（篩選後沒有任何用量也算成功） |
| 1 | 執行失敗：找不到任何紀錄檔（`watch` 除外）、無法寫入輸出檔、`init-rates` 的目標已存在、`doctor` 發現錯誤、內部錯誤 |
| 2 | 用法或設定錯誤：參數不合法、價目表有問題、匯率缺漏、指定的路徑不存在 |
| 3 | 超過上限：`--fail-over`，或 `watch --once` 視窗內的消耗超過 `--budget` |
| 4 | 有 `--fail-over`（或 `watch --once` 有 `--budget`）、沒有超過，但資料不完整，不能當作通過 |
| 130 | 按 Ctrl+C 中斷（`watch` 用 Ctrl+C 結束時是 0） |

## 價目表

價目表是 TOML 文字檔，**一層一層疊上去**，後面的覆寫前面的（以模型名稱為單位，沒寫到的模型照用前面的）：

1. 內建價目表（[`tokencost/data/default_rates.toml`](tokencost/data/default_rates.toml)，附官方來源與查價日期）
2. `~/.tokencost/rates.toml`（`tokencost init-rates` 產生；可以只留下要改的模型）
3. 環境變數 `TOKENCOST_RATES` 指定的檔案
4. `--rates FILE`（可以重複，依序疊上去）

某一層寫 `replace_defaults = true` 時，捨棄前面所有層的模型，只用這一層以後的。指定了卻讀不到的檔案會直接報錯，不會悄悄略過。
`tokencost rates` 會列出每個模型的價格來自哪一層。

```toml
currency = "USD"                 # 價目表的幣別
long_context_threshold = 200000  # 單次請求輸入「超過」這個數字就套長上下文費率（剛好等於不算）

[exchange_rates]
TWD = 33.0                       # --currency TWD 時：1 USD = 33 TWD

[models."claude-opus-5-5"]       # 名稱和紀錄裡的模型名稱一樣
input = 4                        # 單位：每 100 萬 token 的金額
output = 20
cache_write_5m = 5
cache_write_1h = 8
cache_read = 0.20
service_tiers = { batch = 0.5, fast = 2, us = 1.1 }  # 選填：其他計價方案是牌價的幾倍
# reasoning 不寫 = 推理 token 照 output 計價；long_context 不寫 = 沒有長上下文加價

[models."gemini-4-carbon"]
input = 4.00
output = 20.00
cache_write = 4.00               # 5 分鐘與 1 小時同價時寫這一個就好
cache_read = 0.20

[models."gemini-3.8-flash"]      # 調價前的價格
input = 0.75
output = 3.75
cache_write = 0.75
cache_read = 0.075

[[models."gemini-3.8-flash".price_changes]]  # 選填：之後每次調價加一段（兩層中括號）
effective_from = 2027-01-01      # 從這個時間起用下面的價格；不加引號，沒寫時區時以 UTC 為準
input = 1.50
output = 7.50
cache_write = 1.50
cache_read = 0.15

[models."gpt-6.2-sol"]
input = 2.00
output = 10.00
cache_write_5m = 2.50
cache_write_1h = 5.00
cache_read = 0.10
long_context_threshold = 272000  # 選填：這個模型自己的門檻

[models."gpt-6.2-sol".long_context]
input = 4.00
output = 15.00
cache_write_5m = 5.00
cache_write_1h = 10.00
cache_read = 0.20
```

規則：

- 每個模型必填 `input`、`output`、`cache_read`，以及快取寫入（`cache_write`，或 `cache_write_5m` 與 `cache_write_1h`）；`reasoning` 選填
- 模型名稱可以用萬用字元（`* ? [ ]`）；完全相同的名稱優先，其次是**最長**的萬用字元規則；大小寫有分
- 少寫、拼錯欄位名稱、負數、`nan`／`inf`、文字等不合法的值，會在**開始掃描前**拒絕，並指出是哪個模型的哪一項
- 不同幣別的價目表不能混在一起；要整份改用別的幣別，寫 `currency = "TWD"` 加上 `replace_defaults = true`
- 紀錄裡有、價目表沒有的模型：token 照算，金額顯示「未定價」、不算進合計，並在最後列出模型名稱。
  帶日期的名稱（`gpt-5.1-2025-11-13`、`claude-opus-4-5-20251101`）找不到時，改用不帶日期的名稱找
- `prices_checked = 2027-01-01` 記錄查價日期；超過 90 天沒有重新核對時，報表、比較、稽核與 `doctor` 都會提醒
- `tokencost rates` 會印出整份費率的**指紋**：兩份報表的 `rates_fingerprint` 相同，表示計價方式完全一樣
- 內建價格會過時，請以官方價格頁為準（內建檔案的註解寫了各家的來源網址與注意事項，例如 DeepSeek 用尖峰價）

### 計價方案

紀錄裡寫明的方案，依模型的 `service_tiers` 倍率計價：

| 方案 | 從哪裡判斷 |
|---|---|
| `fast` | Claude 的 `usage.speed` |
| `batch`、`flex`、`priority`、`ultrafast` | `usage.service_tier`、OpenAI 回應的 `service_tier`、批次 API 的結果檔、CSV 的 `service_tier` 欄 |
| `us` | Claude 的 `usage.inference_geo`（指定美國區） |

- 同時適用兩種時倍率相乘，例如 `fast+us`。有的價格倍率不同時逐項寫：`flex = { default = 0.5, cache_read = 1 }`
- 模型沒有寫倍率的方案**以牌價計**，並在最後提醒是哪個模型的哪個方案
- `--by tier` 依方案分組

### 依日期生效的價格

同一個模型可以有多段價格：模型區段本身是最早的價格，之後每次調價加一個 `[[models."模型".price_changes]]`。
沒寫 `price_changes` 的模型（包含既有的自訂價目表）不分日期，都用同一個價格。

- **依每筆用量的時間選價**：早於 `effective_from` 用前一段，**剛好等於就用新價**。報表橫跨調價日時，前後各用當時的價格，再加總
- **時區以 UTC 為準**：只寫日期是那一天的 UTC 00:00（台灣時間早上 8 點）。要照其他時區，就連時間一起寫，例如 `2027-01-01T00:00:00-08:00`
- **`--utc-offset` 不影響價格**，只決定報表怎麼切日。所以用台灣時間看，調價當天早上 8 點以前的用量仍是舊價
- **每一段都要寫齊價格**，不會沿用前一段；只有 `long_context_threshold` 沒寫時沿用模型原本的。
  原本有 `long_context` 加價的模型，調價那段也要寫（不再加價就寫 `long_context = "same"`）
- **覆寫以整個模型為單位**：自訂價目表裡寫了某個模型，內建的調價、長上下文門檻與方案倍率都不會套用到它，
  需要時請自己加上 `price_changes`、`long_context_threshold`、`service_tiers`。
  用 `init-rates` 複製過整份價目表的人要特別留意
- 沒有時間的紀錄算成無法解析的行，並在報表最後列出行數；例外是批次 API 的結果檔（用檔案的修改時間）。CSV 只有日期時當作那天中午（UTC）

內建價目表已填入的調價（查價日期 2027-01-01，依各家的公告與當時的官方價格頁）：

| 模型 | 生效時間（UTC） | 調價 |
|---|---|---|
| `gpt-5.6-terra`、`gpt-5.6-luna` | 2026-07-30 | 分別降價 20% 與 80% |
| `gemini-3.6-flash` | 2026-08-13 | 全部減半 |
| `deepseek-v4-pro`、`deepseek-v4-flash` | 2026-08-16 16:00 | 漲價，並改為分尖峰與離峰（這裡用尖峰價） |
| `gpt-5.6-sol` | 2026-08-21 到 11-30 | 促銷價：輸入 5 → 4、輸出 30 → 20、快取讀取 0.50 → 0.40 |
| `deepseek-v4-flash` | 2026-09-10 04:00 | 降價，改照 `deepseek-flash` 計費 |
| `claude-sonnet-5-5` | 2026-10-07 | 快取讀取 0.20 → 0.10，其他不變 |
| `gemini-4-carbon`、`gemini-4-argon` | 2026-12-01 | 上市優惠結束，全部加倍 |
| `gemini-3.8-flash`、`gemini-3.6-flash` | 2027-01-01 | 全部加倍：輸入 1.50、輸出 7.50、快取讀取 0.15 |
| Gemini 4（`gemini-4-*`、`gemini-helium`） | 2027-01-12 | 快取寫入改為輸入價 × 1.25（Batch 除外），其他不變 |
| `gpt-6.2-astra`、`gpt-6.2-sol` | 2027-03-01 08:00 | Ultrafast 由牌價的 3 倍改為 6 倍，其他不變 |

更早的用量以最早的那一段價格計算。公告只寫日期、沒寫時區的，一律以 UTC 為準；
如果實際上是照太平洋時間，生效時間會晚 7～8 小時，那幾個小時會提早用到調價後的價格。

## 計算方式

| | Claude Code | Codex | Gemini CLI |
|---|---|---|---|
| 一次請求 | `assistant` 行的 `message.usage`；有 `iterations` 時逐次計（自動壓縮、顧問模型、拒答後改由其他模型回答） | `token_usage_record`（含壓縮請求）與 `token_count` 事件的 `last_token_usage`，同一次請求只算一次 | `type: "gemini"` 訊息的 `tokens` |
| 重複紀錄 | `message.id` + `requestId` 跨檔去重，各欄取最大值 | 累計數字沒變的事件略過；分叉與子代理複製過來的歷史不再算一次；同一份 session 的多個副本只讀一份 | 以訊息 `id` 合併（含 `$patch` 修改） |
| 輸入 | `input_tokens` | `input_tokens` − 快取讀取 − 快取寫入 | `input` + `tool` − `cached` |
| 輸出／推理 | `output_tokens`（含推理）／`output_tokens_details.thinking_tokens` | `output_tokens`（含推理）／`reasoning_output_tokens` | `output` + `thoughts`／`thoughts` |
| 快取寫入 | 5 分鐘、1 小時分開計；舊紀錄只有總數時算 5 分鐘 | `cache_write_input_tokens`（算 5 分鐘） | 無 |
| 快取讀取 | `cache_read_input_tokens` | `cached_input_tokens` | `cached` |
| 專案 | `cwd`；沒有時用 `projects/` 底下的資料夾名稱 | `cwd` | `tmp/` 底下的專案資料夾名稱 |
| Session | `sessionId`（沒有時用檔名） | `session_meta` 的 `id` | `sessionId` |

- **拒答**：Claude 還沒輸出就拒答的請求官方不收費，不計入；`bio`、`frontier_llm`、`reasoning_extraction` 這三類例外，仍會收費，照常計入
- **推理 token** 是輸出的一部分：輸出裡屬於推理的部分改用 `reasoning` 價格（預設等於輸出價）
- **長上下文**：單次請求的「輸入 + 快取寫入 + 快取讀取」超過門檻時，這筆請求**整筆**（含輸出）改用 `long_context` 費率；
  內建價目表照官方門檻：Claude Haiku 5.5 為 10 萬、OpenAI gpt 模型為 27.2 萬，其他模型用預設的 20 萬
- **快取節省率**：因快取省下的金額 ÷ 完全不用快取時的金額
- **日期**：每筆請求的時間依 `--utc-offset` 換成當地日期
- **壞行**：看起來是用量紀錄、卻無法解析的行會略過並計數；與用量無關的行不檢查
- **壞檔**：讀不到的檔、截斷或損毀的壓縮檔、解開後超過 8 GB 的壓縮檔：讀得到的部分照算，並列出檔名與原因。
  解析行程被系統中止（例如記憶體不足）時自動重跑，只有真正造成問題的檔案會被略過
- **解析快取**：每個檔案的解析結果以「路徑＋大小＋修改時間」記住，沒變的檔案下次直接沿用（只存數字與名稱，不存紀錄內容）；
  tokencost 版本不同時整份作廢
- 只讀紀錄，不會修改或刪除任何紀錄檔

## 輸出格式

**表格**：專案欄只顯示資料夾名稱；不同路徑的資料夾名稱相同時改顯示完整路徑。過長的欄位會保留尾端，前面以「…」代替。

**JSON**（節錄）：

```jsonc
{
  "tool": "tokencost", "version": "2.2.0", "schema_version": 1, "command": "report", "generated_at": "2026-12-24T12:01:50+00:00",
  "currency": "TWD", "rates_currency": "USD", "exchange_rate": 33.0,
  "rates_sources": ["(內建預設費率表)"], "rates_fingerprint": "205cbf6d4bd1a870", "long_context_threshold": 200000, "utc_offset": "+08:00",
  "filters": { "since": null, "until": null, "project": null, "model": null, "source": "all" },
  "redacted": false, "inputs": null,
  "scan": {
    "files": 3, "files_by_source": { "claude": 2, "codex": 1 }, "requests": 5, "duplicates_merged": 3,
    "undated": 0, "unmetered_compactions": 0, "bad_lines": 1, "bad_line_files": [ ... ], "file_errors": [], "unrecognized_files": [],
    "skipped_zst": [], "shadowed_copies": [], "elapsed_seconds": 0.005,
    "cache": { "enabled": true, "hits": 0, "misses": 3 }
  },
  "gate": { "metric": "cost_total", "limit": 1.0, "actual": 16.137, "status": "exceeded",   // 沒有 --fail-over 時是 null
            "allow_incomplete": false, "problems": [ ... ] },
  "group_by": ["model"], "sort": "key", "limit": null,
  "rows": [ { "model": "gpt-6.2-sol", "requests": 2, "...": "（欄位同 CSV）" } ],
  "omitted_rows": 0,
  "total": { "requests": 5, "...": "..." },
  "savings_rate": 0.729086,
  "unpriced_models": { "claude-future-9": 1 }, "unknown_tiers": [],
  "top_sessions": [ { "source": "codex", "session": "...", "project": "...", "models": { "gpt-6.2-sol": 2 },
                      "first_at": "...", "last_at": "...", "duration_seconds": 3600.0, "cost_total": 0.174 } ]
}
```

### JSON 的正式定義

`report`、`compare`、`audit`、`watch`、`rates`、`doctor` 的 JSON 都有 `schema_version`，完整定義（JSON Schema 2020-12）用指令印出：

```powershell
tokencost schema report
```

新增欄位時版本不變，讀取的程式要忽略不認得的欄位；刪除、改名或改意思時版本加 1，並寫進[變更紀錄](CHANGELOG.md)。

### CSV

每列一個分組，不含合計列。欄位依序是分組欄位，再接：

`requests`、`long_context_requests`、`unpriced_requests`、`input_tokens`、`output_tokens`、`reasoning_tokens`、
`cache_write_5m_tokens`、`cache_write_1h_tokens`、`cache_read_tokens`、`cost_input`、`cost_output`、`cost_reasoning`、
`cost_cache_write_5m`、`cost_cache_write_1h`、`cost_cache_read`、`cost_total`、`cache_hit_rate`、`cache_savings`、`cost_without_cache`

`output_tokens` 含推理；`cost_output` 不含推理（推理的金額在 `cost_reasoning`）。JSON 與 CSV 的專案欄都是完整路徑；
金額只包含有費率的部分，要判斷是否完整請看 `unpriced_requests`。
以 `=`、`+`、`-`、`@` 開頭的名稱前面會加上單引號，避免 Excel 把它當成公式執行。

## 架構

```text
tokencost/
├── cli.py            命令列：參數解析與驗證、子指令、輸出到畫面或檔案、提醒訊息、結束代碼
├── discovery.py      找紀錄檔：本機工具的預設資料夾，或 --input 指定的檔案／資料夾
├── adapters/         解析器（Adapter）：每種紀錄格式一個
│   ├── base.py       共同介面（sniff 偵測、parse 解析、find_logs 找檔）與取樣工具
│   ├── claude.py     Claude Code
│   ├── anthropic_usage.py  Anthropic 的 usage 物件（方案、推理、多次推論），claude 與 api 共用
│   ├── codex.py      Codex（含副本去重）
│   ├── gemini.py     Gemini CLI（JSONL 修改紀錄、舊版 JSON）
│   ├── api.py        API 回應紀錄（Anthropic／OpenAI／DeepSeek／Gemini 用量欄位）
│   ├── csv_logs.py   CSV 用量表（欄位別名）
│   └── __init__.py   註冊表、自動偵測、平行處理的進入點
├── zstd.py           .zst 解壓（Python 3.14 內建／zstandard／zstd 指令），偵測截斷
├── usage.py          正規化後的單次請求用量（Usage）與共用解析工具
├── scanner.py        平行解析（行程池，失敗時退回單一行程）＋跨檔去重＋快取
├── cache.py          解析結果快取（JSON，版本與檔案變動時自動作廢）
├── output.py         寫檔：先寫暫存檔再整份換上去
├── rates.py          價目表：分層疊加、嚴格驗證、模型比對、計價、計價方案、快取節省、匯率、指紋
├── report.py         套費率、篩選、時區切日、分組、排序、幣別換算、快取指標、session 統計
├── formatters.py     表格（中文寬度對齊）、JSON、CSV
├── html_report.py    離線 HTML 報表（內嵌 CSS／SVG／JS）
├── metrics.py        共用指標：單筆金額、實際工作時間、燃燒率、金額分佈、累積曲線
├── compare.py        並排比較：指標與差額、終端機表格、Markdown、JSON
├── html_compare.py   並排比較的 HTML 報表（燃燒曲線、分組長條）
├── audit.py          浪費與異常診斷：快取失效、Context 膨脹、疑似死循環、估算浪費與建議
├── watch.py          即時監控：區塊與滾動視窗、預算與預估、通知、刷新迴圈
├── gate.py           上限檢查（--fail-over）與資料完整性
├── redact.py         把專案、session 與路徑換成代號
├── schemas.py        各指令 JSON 輸出的正式定義
├── doctor.py         健檢
└── data/default_rates.toml   內建價目表
```

資料流：

```text
discovery ──▶ scanner ──(快取命中)──────────────┐
  找檔          │                                ▼
                └──(行程池)──▶ adapters ◀── zstd   去重
                               偵測＋解析           │
                                                    ▼
             rates ──▶ report ──▶ formatters／html_report ──▶ cli（stdout／檔案；提醒到 stderr）
            價目表      彙總        表格／JSON／CSV／HTML
                          │
                          ├──▶ metrics ──▶ compare／html_compare   並排比較
                          ├──▶ audit                                 浪費與異常
                          └──▶ watch                                 即時監控
```

設計重點：

- **解析與計價分開**：解析器只產生正規化的 token 數與 UTC 時間（`Usage`），時區、篩選、價格、幣別都在彙總時才套用
- **新增格式只要寫一個 Adapter**：實作 `sniff`（看檔案開頭判斷是不是自己的格式）與 `parse`（串流解析），加進註冊表即可
- **大檔也快**：以位元組逐行讀取，先用位元組比對篩掉與用量無關的行再解析 JSON；多檔平行處理，大檔優先排程；
  沒變的檔案沿用快取
- **錯誤不中止**：單行或單檔的問題只記錄下來，最後統一回報；只有設定錯誤（參數、價目表、匯率）才在掃描前就停止
- **髒資料防線**：單行最多讀 64 MB（再長就切段並計為壞行，沒有換行的巨大檔案不會整個讀進記憶體）；數字溢位、過深的巢狀 JSON、不合理的 token 數（超過 100 億）都只算壞行；整份解析的 JSON 檔最大 256 MB（壓縮檔以解壓後的大小計）；任何意外最後都只記成該檔案的錯誤
- **所有指令共用同一套篩選與計價**：`report`、`html`、`compare`、`audit`、`watch` 用同一個 `iter_filtered` 與 `RateTable`，數字一定對得起來

## 開發

```powershell
pip install -e ".[dev]"          # pytest、ruff、mypy、build

python -m pytest                 # 單元與整合測試（警告一律視為失敗）
python -m ruff check .           # lint
python -m ruff format --check .  # 排版
mypy                             # 型別檢查（strict）
python benchmarks/bench.py       # 速度測試（20 萬行模擬紀錄，跑完自動刪除），見 BENCHMARK.md
python benchmarks/stress.py ledger      # 正確性壓測：用獨立寫的帳本逐組核對金額
python benchmarks/stress.py concurrent  # 紀錄持續寫入時，多個 tokencost 同時執行
python benchmarks/stress.py watch       # watch 長時間執行的記憶體
python -m build                  # 建置 sdist 與 wheel（不應有任何警告）
```

測試涵蓋各解析器、模糊測試（5 種格式各 150 組隨機破壞、加上隨機亂碼檔，確認任何髒資料都不會讓程式中止）、
截斷與超大單行、跨時區時間、費率與快取、比較與稽核的算法、監控迴圈（以假的時鐘與 sleep 測試，不會卡住），
以及每個指令的整合測試與錯誤輸入。

GitHub Actions（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）在 Ubuntu、Windows、macOS 與 Python 3.11–3.14 上跑 lint、
型別檢查與測試，另外跑一次 zstandard 解壓方式的測試、10 萬行壓力測試（峰值記憶體不得超過 200 MB）、10 萬次請求的金額核對與同時執行測試，
以及打包（建置 sdist 與 wheel、檢查沒有警告、安裝 wheel 並執行指令）。

## 已知限制

- 算的是 **token 的公開牌價**，不等於帳單：網頁搜尋等工具費、Gemini 快取存放的每小時費用、折扣與稅沒有計入
- 紀錄裡看不到的，金額會偏低：Codex 紀錄沒有寫是否用 Fast；OpenAI 指定地區處理與 FedRAMP 的 10% 加價、Private Inference 的 40% 加價；
  Google Cloud 指定區域的 10% 加價；Gemini 3 Flash Preview、3.1 Flash-Lite、2.5 Flash-Lite 較貴的音訊輸入；
  Claude Code 壓縮對話時不寫那次請求的用量（報表最後會提醒有幾次）；較舊的 Codex 偶爾漏寫某次請求的用量
- 價目表沒有的模型顯示「未定價」、不計入總計：官方沒有公布價格的（例如 `codex-auto-review`），以及部分較舊的模型
  （例如 `gpt-5`、`gemini-2.5-pro`、`gemini-2.5-flash`）；可以自己在價目表補上
- 內建價目表只收錄 2026 年 7 月以後的調價，更早的用量可能和當時的牌價不同；需要時可以自己用 `price_changes` 寫出各段價格
- OpenAI 背景請求選 2 小時或 8 小時完成的折扣（7 折、6 折）沒有寫在回應裡，Gemini 邀請制的 Contributor 方案（半價）也看不出來，金額會偏高
- Claude Haiku 5.5 一次請求包含多次推論時，是否超過長上下文門檻以合計判斷，可能高估
- 不支援依時段計價（DeepSeek 的離峰半價）：內建價目表用尖峰價，請自行調整。依日期生效的價格有支援，見「[依日期生效的價格](#依日期生效的價格)」
- Gemini CLI 與 Gemini API 的用量紀錄沒有快取寫入的 token 數，所以算不出 Gemini 4 自 2027-01-12 起的快取寫入加價，
  金額會低估（沒命中快取的輸入，最多少算兩成）；另外記下快取寫入的紀錄（例如 CSV）會正確套用
- Codex、Gemini 紀錄不分快取寫入的有效時間，一律以 5 分鐘那欄計價
- Gemini CLI 的紀錄只有專案的雜湊資料夾名稱，沒有完整路徑
- `audit` 的估算浪費是上限估計；死循環只能從 token 數判斷，看不到實際內容，難免有漏判或誤判
- `watch` 的區塊模式最多往回看 24 小時（或 4 個視窗）來推算區塊的接續；連續使用超過這段時間時，區塊邊界可能和官方不同。官方的實際重置規則也可能改變

## 授權

[MIT](LICENSE)。設計決策與取捨見 [ASSUMPTIONS.md](ASSUMPTIONS.md)，效能數據見 [BENCHMARK.md](BENCHMARK.md)。
