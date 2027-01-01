# TokenCost

[![CI](https://github.com/jeff841117/TokenCost/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jeff841117/TokenCost/actions/workflows/ci.yml)

[繁體中文](README.md) | **English**

A command-line tool that turns the local logs left by AI coding tools such as Claude Code, Codex and Gemini CLI into
"how much this would have cost at API prices". It can also **compare** what two tools spent on the same task,
**find waste** (cache breaks, context bloat, suspected loops), and **monitor** your subscription usage window live.

> **Language note:** the CLI's help text, tables and messages are currently in Traditional Chinese.
> Commands, options, environment variables and JSON/CSV field names are in English. Sample output below is shown as the tool prints it.

![HTML report preview (demo data)](docs/images/report-preview.png)

## Why TokenCost

When you code with AI on a subscription plan, you can't see how much each project, day or model actually uses.
TokenCost reads the local logs directly — no network access, no files modified — and prices them with a rate table you can edit.
It checks after the fact: it can tell you a limit was passed, but it cannot stop a request that was already sent. Use it to:

- **Compare the cost of AI-assisted development**: give the same task to different tools or workflows and see how many tokens, how much money, and how fast each one burns (`tokencost compare`)
- **Find what drains your quota**: which cache breaks, which sessions carry too much context, where a tool seems stuck in a loop, and how much each one wasted (`tokencost audit`)
- **Keep an eye on your subscription quota**: how much of the current 5-hour block is used, and when you'll run out at this pace (`tokencost watch`)
- **Track spending and cache efficiency**: which project, month or model costs the most, your cache hit rate, and how much caching saved
- **Decide whether to switch to the API**: price your actual subscription usage at API rates (USD or TWD)

Features:

- **Many log formats**: local logs from Claude Code, Codex (including `.jsonl.zst` archives) and Gemini CLI, plus API responses recorded by
  proxies or agents (Anthropic / OpenAI / DeepSeek / Gemini) and CSV usage exports; files given with `--input` are auto-detected
- **Complete pricing**: input, output, reasoning (thinking), 5-minute / 1-hour cache writes and cache reads are priced separately; requests over the threshold switch entirely to long-context rates;
  Fast, Ultrafast, Batch, Flex, Priority and US-only processing use the official multipliers; when a model's price has changed, each request uses the price at its own time
- **Cache metrics**: cache hit rate, money saved by caching, cache savings rate
- **Built-in rate table** for mainstream Claude, OpenAI / Codex, Gemini and DeepSeek models (with official sources and dates), overridable in layers
- **Currencies**: USD and TWD (with a default exchange rate you can configure or override per run)
- **Output**: terminal tables, JSON, CSV, and an **offline dark-themed HTML report** (a single file that loads nothing from the network)
- **Fast and lean**: line-by-line streaming, parallel processes; unchanged log files reuse a parse cache (about 7× faster on the second run over real logs, see [BENCHMARK.md](BENCHMARK.md))
- **Ready for automation**: a fixed exit code when spending exceeds a limit (`--fail-over`), a command to run when a budget is exceeded (`--on-alert`),
  versioned JSON with a [formal schema](#json-schema), and redacted project names (`--redact`). Scheduling and CI recipes are in the [operations guide](docs/operations.md) (Traditional Chinese)
- Duplicate records are merged automatically; broken lines, truncated archives, archives that expand to an abnormal size, garbage bytes and huge single lines never stop the run — you get a summary of what was skipped
  (fuzz-tested with 1,700+ randomly corrupted files, and checked against an independently written ledger of 1 million requests)
- Python standard library only; no required third-party packages

## Installation

Requires **Python 3.11 or later**.

Install as a global command from GitHub (pick one):

```sh
uv tool install git+https://github.com/jeff841117/TokenCost
```

```sh
pipx install git+https://github.com/jeff841117/TokenCost
```

To upgrade, run `uv tool install --force` or `pipx install --force` with the same URL. (`uv tool upgrade` does nothing if you pinned a tag.)

To pin a version, append a tag to the URL (for example `git+https://github.com/jeff841117/TokenCost@v2.2.0`),
or download the wheel from [Releases](https://github.com/jeff841117/TokenCost/releases) and install that file with `uv tool install` or `pipx install`.

> The `tokencost` package on PyPI is an unrelated project. Do not install this tool with `pip install tokencost`.

For development, get the source and do an editable install (code changes take effect immediately):

```sh
git clone https://github.com/jeff841117/TokenCost.git
cd TokenCost
pip install -e ".[dev]"
```

Then check that this machine can produce correct reports:

```sh
tokencost doctor
```

You can also run `python -m tokencost` inside the project folder without installing. No third-party packages are needed at runtime.

### Reading compressed logs (`.zst`)

Codex compresses old sessions into `.jsonl.zst`. TokenCost uses the first of these that is available — **nothing extra to install** in most cases:

1. `compression.zstd`, built into Python 3.14+
2. The `zstandard` package, if installed (add the `[zst]` extra to install it, for example `uv tool install "tokencost[zst] @ git+https://github.com/jeff841117/TokenCost"`)
3. The `zstd` command-line tool on your PATH

If none is available, compressed files are skipped and the report tells you how many.

## Quick start

Try it on the project's sample logs. They are only in the source code, so download it first:

```sh
git clone https://github.com/jeff841117/TokenCost.git
cd TokenCost
tokencost --input examples/sample-logs
```

This reads only that folder, never your own logs:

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

Column headers, left to right: date, project, model, requests, long-context requests, input, output, cache write, cache read,
hit rate, cost (USD), cache savings. 合計 is the total row and 未定價 means "unpriced". The lines below the table are the scan summary
(files scanned, requests, duplicates merged, rate table, currency, long-context threshold, time zone) and warnings
(models with no price, unparsable lines).

- **Hit rate**: cache reads ÷ all input (input + cache writes + cache reads)
- **Cache savings**: what the cached tokens would have cost as regular input − what they actually cost (cache writes cost more than regular input, so this can be negative)
- A `*` after a cost means some requests had no price and only the priced part is included; 未定價 ("unpriced") means none of them had a price
- Tables and JSON/CSV go to **stdout**; the scan summary and warnings go to **stderr**, so redirecting or piping the data never mixes in warnings

To report on your own logs, no options are needed:

```sh
tokencost
```

## Examples

```sh
tokencost --by model --sort cost                  # by model, most expensive first
tokencost --by month,source --currency TWD        # monthly cost per tool, in TWD (default 1 USD = 33 TWD)
tokencost --currency TWD --exchange-rate 32.5     # set the exchange rate
tokencost --by project --sort cost --limit 10     # top 10 projects (the total still includes everything)
tokencost --by session --sort cost --limit 5      # top 5 sessions
tokencost --since 2026-12-01 --until 2026-12-31   # December only (both ends inclusive)
tokencost --project MyApp --by date               # daily cost of one project
tokencost --model opus --source claude            # only the Opus family in Claude Code

tokencost --input ./logs                          # report on a folder (format auto-detected per file)
tokencost --input proxy.log --adapter api         # force a format when detection fails
tokencost formats                                 # list supported formats

tokencost html                                    # writes tokencost-report.html
tokencost html -o december.html --since 2026-12-01 --currency TWD --top 20

tokencost --format json --output usage.json       # export JSON
tokencost --format csv  --output usage.csv        # export CSV (with BOM, opens directly in Excel)
tokencost --by date,project --csv usage.csv       # print the table and also save a CSV
tokencost --format json -q | jq ".total"          # feed another program (-q silences warnings)

tokencost compare runs/claude runs/codex          # compare two sets of logs side by side
tokencost audit                                   # find cache breaks, context bloat and suspected loops
tokencost watch --budget 20                       # live view of the current 5-hour block

tokencost --by tier,model                         # by pricing tier (standard, Fast, Batch, …) and model
tokencost --since 2026-12-01 --fail-over 50       # exit code 3 when the cost exceeds $50
tokencost compare old new --fail-over 10          # exit code 3 when new costs over 10% more than old
tokencost html --redact                           # replace project, session and path names with codes before sharing

tokencost doctor                                  # check that this machine can produce correct reports
tokencost cache                                   # parse cache location and size (--clear deletes it)
tokencost schema report                           # print the formal schema of report --format json
tokencost rates                                   # the merged rate table, with each model's price and source
tokencost init-rates                              # create ~/.tokencost/rates.toml to edit prices
```

> PowerShell re-encodes command output using the console code page, which can garble non-ASCII text and make the JSON unparseable.
> Save files with `--output` rather than `>`, and run `[Console]::OutputEncoding = [Text.Encoding]::UTF8` before piping to another program.

## HTML report

`tokencost html` writes a single HTML file you can open by double-clicking or send to someone:

- **KPI overview**: total cost, total tokens, cache hit rate, cache savings rate (with the amount saved), date range
- **Cost trend**: daily cost line chart (switches to monthly beyond 120 days); hover or use the left/right arrow keys to see each day
- **Cost by model, by project (and by tool)**: bar charts of the top 10, the rest grouped as "other"
- **Top sessions by cost**: project, main model, start time, duration, requests, tokens and hit rate
- Every chart has a data table; dark theme; all CSS, SVG and JS are inlined, and a Content-Security-Policy blocks any external loading
- Project paths and model names from the logs are HTML-escaped; nothing from the logs is ever executed in the report

The preview above uses **demo data** produced by the benchmark generator (`benchmarks/bench.py`), not real usage. The report UI is in Traditional Chinese.

## Side-by-side comparison (`compare`)

Compare two sets of logs (files or folders, format auto-detected) — for example, the same benchmark task run once by each of two AI tools:

```sh
tokencost compare runs/claude runs/codex --label-a Claude --label-b Codex
tokencost compare runs/a runs/b --format markdown -o compare.md    # Markdown table to paste into notes
tokencost compare runs/a runs/b --format html                      # dark side-by-side HTML (default tokencost-compare.html)
tokencost compare runs/a runs/b --format json                      # for other programs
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

The first line is a one-sentence verdict ("Codex is $0.14 cheaper than Claude, 44.8% less"). The columns are metric, A, B, difference (B − A)
and change. This is an excerpt: the rows shown are total cost, requests, total tokens, cache hit rate and cache savings; the full output also has
sessions, input, output, cache reads and writes, cache savings rate, active time, burn rate per minute, per-request cost P50/P90/P99,
share of cost from the top 10% of requests, cost by model and the cost distribution.

Metrics:

| Metric | Definition |
|---|---|
| Total cost difference | B − A, and (B − A) ÷ A as a percentage |
| Cache hit rate difference | How many percentage points (pp) apart the two hit rates are |
| Active time | All requests sorted by time and the gaps between them summed; pauses longer than `--idle-gap` (default 5 minutes) are excluded, and overlapping sessions are not double-counted |
| Burn rate per minute | Total cost ÷ active minutes |
| High-cost distribution | Per-request cost P50 / P90 / P99 / max, the share of total cost from the most expensive 10% of requests, and counts and costs per cost bucket |

The HTML version adds a **cumulative cost burn curve** (x-axis is time since the first request; a steeper line means faster spending),
grouped bar charts by model and by cost bucket, and each side's most expensive sessions. A is blue and B is orange; every chart has a legend and labeled values.

![Comparison report preview (demo data)](docs/images/compare-preview.png)

## Waste and anomaly audit (`audit`)

```sh
tokencost audit                                  # all local logs
tokencost audit runs/codex --since 2026-12-01
tokencost audit --context-threshold 150000 --top 20
tokencost audit --format markdown -o audit.md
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

(The sample logs run with `--context-threshold 200000`; "…" marks omitted lines.) The summary table lists each finding type — cache break (快取失效),
context bloat (Context 膨脹) and suspected loop (疑似死循環) — with the number of findings, requests involved, estimated waste and share of total cost;
the total row counts each request only once. Details per type and suggestions (建議) follow.

All three checks look at requests in time order within the same session:

| Type | How it is detected | Estimated waste |
|---|---|---|
| **Cache break** | The previous turn had at least 20k cached tokens (`--cache-min`), but this turn's cache reads fell below half of what was expected (`--cache-drop`) while the prompt did not get shorter. The cause is reported as either "idle longer than the cache lifetime (Claude: 5 minutes or 1 hour; OpenAI: about 30 minutes or 12 hours)" or "earlier content, tools or model changed" | Actual cost − cost if those tokens had hit the cache |
| **Context bloat** | A single request's input (including cache) exceeds the threshold (`--context-threshold`, default 100k); grouped per session | Actual cost − cost with the input capped at the threshold (including any long-context surcharge) |
| **Suspected loop** | 3 or more consecutive requests with exactly the same output token count (`--repeat`, output at least 20 tokens); or 15+ requests within 60 seconds (`--loop-window`, `--loop-requests`) averaging at most 150 output tokens (`--loop-max-output`) | The cost of every request in the run except the first |

- Estimated waste is an **upper bound**: context bloat assumes everything above the threshold could have been dropped, while some context is genuinely needed
- When several rules flag the same request, the total counts it once and never more than that request's cost
- The default loop thresholds were calibrated on real usage logs (median gap between requests about 10 seconds, median output about 420 tokens); ordinary tool calls are dense and short,
  so looser thresholds flag normal work as loops

## Live monitoring (`watch`)

```sh
tokencost watch --budget 20                          # 5-hour block, $20 budget, refresh every 10 seconds
tokencost watch --window 5h --budget 600 --currency TWD
tokencost watch runs/codex --mode rolling --window 1h
tokencost watch --budget 20 --once                   # compute once and exit (exit code 3 when over budget, 4 when the data is incomplete)
tokencost watch --budget 20 --once --at 2026-12-13T18:00
```

Running `tokencost watch examples/sample-logs --once --at 2026-12-02T12:00 --budget 0.5` on the sample logs prints:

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

Line by line: the mode (5-hour block aligned with quota resets) and current time; when the block started and resets (2 hours left);
cost against the budget with a progress bar; requests, tokens and cache hit rate; burn rate per minute since the first request in the window;
projection (about $0.29 at reset at this pace, so the budget is not reached before the reset); a note that one request has no price (marked `*`);
cost by model; a note that one log line could not be parsed, with the file it is in. The last line goes to stderr: the budget check is inconclusive
because the sample logs deliberately contain a model without a price and a broken line, so the exit code is 4.

- **`block` mode** (default): aligned with subscription quotas that reset every 5 hours. Requests are read in time order; the first request after the current block ends starts a new block,
  beginning at the top of that request's hour. If now falls inside a block, that block is shown; otherwise it says there is no active block
- **`rolling` mode**: the last N hours
- At 80% of the budget (`--warn`) a yellow warning appears; over budget shows a red ⛔. Colors are disabled when output is not a terminal or `NO_COLOR` is set
- Each refresh re-parses only changed files (in-memory cache) and only looks at recently modified files; the cache is saved to disk on exit
- `--on-alert COMMAND` runs a command once when the warning threshold is reached and once when the budget is exceeded, with the current numbers in environment variables;
  hovering around the threshold does not trigger it repeatedly. See the [operations guide](docs/operations.md)
- `--once` suits schedulers and CI: compute once and exit with 3 when over `--budget`, or 4 when within it but the data is incomplete
  (for the same reasons as the limits below, or when no log files are found at all; add `--allow-incomplete` when that is acceptable), otherwise 0.
  Add `--format json` for the full numbers

## Limits and automation

`report`, `audit` and `compare` accept `--fail-over`, so a scheduler or CI job can tell from the exit code whether spending went over:

```sh
tokencost report --since 2026-12-01 --fail-over 50     # total cost above 50 (in --currency)
tokencost audit --fail-over 5                          # total estimated waste above 5
tokencost compare runs/baseline runs/new --fail-over 10  # B costs over 10% more than A
```

| Result | Exit code |
|---|---|
| Within the limit (exactly equal counts as within) | 0 |
| Over the limit | 3 |
| Within the limit, but the data is incomplete: a model without a price, a tier without a multiplier, unreadable files or folders, bad lines, files whose format or usage is not recognized | 4 |

Incomplete data makes the cost too low, so it is not treated as a pass, and each reason is listed on stderr. Add `--allow-incomplete` when that is acceptable.
The report itself is always written in full, and the JSON output has the result in `gate`.

### Redacting project names

With `--redact`, `report`, `html`, `compare` and `audit` replace projects, sessions and file paths with codes such as `project-1a2b3c4d5e`;
costs, tokens, models and dates are unchanged. Codes differ on every run by default. Set the `TOKENCOST_REDACT_KEY` environment variable (a random string) to get the same code for the same project every time.
Text you supply yourself (`--label-a`, `--title`, output file names) is printed as is.

## Supported log formats

| Name | Source | Format | Default location |
|---|---|---|---|
| `claude` | Claude Code | JSONL | `~/.claude/projects/**` (or `$CLAUDE_CONFIG_DIR`) |
| `codex` | Codex | JSONL, JSONL.zst | `~/.codex/sessions/**`, `~/.codex/archived_sessions/**` (or `$CODEX_HOME`) |
| `gemini` | Gemini CLI | JSONL, JSON | `~/.gemini/tmp/*/chats/**` |
| `api` | API responses recorded by a proxy, gateway or your own program | JSONL, JSON | Given with `--input` |
| `csv` | Usage exports (for example from an API console) | CSV | Given with `--input` |

- **Without `--input`**, the default folders of the three local tools are read (missing ones are skipped). With `--input`, only the given files or folders are read,
  and each file's format is detected from its first bytes; files that can't be recognized are listed in the warnings, and you can force a format with `--adapter`
- **When you give a `.claude`, `.codex` or `.gemini` folder** (for example, one copied from another machine), only its log subfolders are read,
  not settings, credentials, input history or attachments. They are recognized by name, so keep the original folder names when copying
- **API response logs**: one response per line (or wrapped in a `response` / `data` / `body` / `result` / `message` field); Anthropic,
  OpenAI (Chat Completions, Responses and embeddings), DeepSeek and Gemini usage fields are recognized; the time comes from fields such as `timestamp` / `created_at` / `created`
- **Batch API result files**: the `.jsonl` files downloaded from OpenAI, Anthropic and Gemini can be read directly and are priced as batch; failed items are not counted.
  When the file has no times, its modification time is used, and the report says how many requests that affected
- **CSV**: one row per request (aggregated exports would wrongly get long-context prices), a header row, plus columns for time, model and at least one token count; `input_tokens` means input excluding cache,
  while `prompt_tokens` is treated as including cache (cache reads are subtracted); an optional `service_tier` column gives the pricing tier (`batch`, `flex`, `fast`, …). See [`tokencost/adapters/csv_logs.py`](tokencost/adapters/csv_logs.py) for all column aliases

## Commands and options

With no command, `report` is assumed, so `tokencost --by model` is the same as `tokencost report --by model`.

| Command | Purpose |
|---|---|
| `report` (default) | Aggregate usage and print a table, JSON or CSV |
| `html` | Write an offline HTML report |
| `compare PATH_A PATH_B` | Compare two sets of logs side by side (table, Markdown, JSON, HTML) |
| `audit [PATH ...]` | Find cache breaks, context bloat and suspected loops, with estimated waste |
| `watch [PATH ...]` | Live usage and budget for the current window (5-hour block or rolling window) |
| `rates` | Show the merged rate table (and validate it); accepts `--rates` and `--format json` |
| `formats` | List supported log formats |
| `doctor` | Check the rate table, log folders, decompressor, cache and subprocesses; exits with 1 on errors; accepts `--rates`, `--claude-dir`, `--codex-dir`, `--gemini-dir` and `--format json` |
| `cache [--clear]` | Show or delete the parse cache |
| `schema NAME` | Print the formal schema of a command's JSON output |
| `init-rates [FILE] [--force]` | Create an editable rate table (default `~/.tokencost/rates.toml`) |

### Common options

`report`, `html`, `compare`, `audit` and `watch` all accept these options (`--input` and the per-tool folders exist only on `report` and `html`; the other commands take paths as positional arguments and fall back to your local logs).

| Option | Default | Description |
|---|---|---|
| `-i`, `--input PATH` | The local tools' default folders | Read these files or folders instead (repeatable) |
| `--adapter NAME` | `auto` | Format of `--input` files: `auto`, `claude`, `codex`, `gemini`, `api`, `csv` |
| `--claude-dir`, `--codex-dir`, `--gemini-dir DIR` | See the table above | Local tool folders (an explicitly given folder that doesn't exist is an error; cannot be combined with `--input`) |
| `--rates FILE` | — | Add another rate table layer (repeatable, see "Rate tables" below) |
| `--jobs N` | Number of CPU cores (max 8) | Number of parallel parse processes |
| `--no-cache` | — | Neither use nor update the parse cache |
| `--since DATE`, `--until DATE` | — | Date range (inclusive), `YYYY-MM-DD`, as local dates per `--utc-offset` |
| `--project TEXT`, `--model TEXT` | — | Only paths / model names containing this text (case-insensitive) |
| `--source NAME` | `all` | Only one source: `claude`, `codex`, `gemini`, `api`, `csv` |
| `--utc-offset OFFSET` | `+08:00` | Time zone used to split days: `+08:00`, `+8`, `-05:00`, `-5`, `+05:30`, `UTC+8`, within ±14 hours |
| `--currency CODE` | The rate table's currency (USD) | Convert amounts to this currency, for example `TWD` |
| `--exchange-rate RATE` | The rate table's `[exchange_rates]` | 1 unit of the rate table's currency = this many units of `--currency` |

`report`, `html`, `compare` and `audit` also have:

| Option | Description |
|---|---|
| `--redact` | Replace projects, sessions and file paths with codes, see [Redacting project names](#redacting-project-names) |
| `--fail-over LIMIT` | Exit with 3 when over the limit, see [Limits and automation](#limits-and-automation) (not on `html`) |
| `--allow-incomplete` | With `--fail-over`: judge by the computed cost even when the data is incomplete (not on `html`) |

### `report` options

| Option | Default | Description |
|---|---|---|
| `--by FIELDS` | `date,project,model` | Grouping fields, comma-separated: `date`, `month`, `project`, `model`, `source`, `session`, `tier` (pricing tier) |
| `--sort KEY` | `key` | `key` sorts by the grouping fields ascending; `cost`, `tokens`, `requests` sort descending |
| `--limit N` | All | Show only the first N rows; the total still includes everything (applies to table, JSON and CSV) |
| `--format FORMAT` | `table` | `table`, `json`, `csv` |
| `-o`, `--output FILE` | Screen | Write to a file. CSV files get a BOM (for Excel); CSV printed to the screen does not |
| `--csv FILE` | — | Keep the screen output and also save a CSV |
| `-q`, `--quiet` | — | Don't print the scan summary and warnings |

### `html` options

| Option | Default | Description |
|---|---|---|
| `-o`, `--output FILE` | `tokencost-report.html` | Report file name |
| `--top N` | 10 | Number of sessions in the top-sessions table |
| `--title TEXT` | `TokenCost 用量報表` | Report title |
| `-q`, `--quiet` | — | Don't print the scan summary and warnings |

### `compare` options

| Option | Default | Description |
|---|---|---|
| `PATH_A`, `PATH_B` | — | The two sets of logs (files or folders) |
| `--label-a`, `--label-b TEXT` | The path's name | Names for the two sides |
| `--format FORMAT` | `table` | `table`, `markdown`, `json`, `html` |
| `-o`, `--output FILE` | Screen (`tokencost-compare.html` for html) | Write to a file |
| `--title TEXT` | `TokenCost 比較報表` | HTML title |
| `--idle-gap MINUTES` | 5 | Pauses longer than this many minutes are not counted as active time |
| `-q`, `--quiet` | — | Don't print the scan summary and warnings |

### `audit` options

| Option | Default | Description |
|---|---|---|
| `PATH ...` | Local logs | Log files or folders |
| `--context-threshold TOKENS` | 100,000 | Input above this counts as context bloat |
| `--cache-min TOKENS` | 20,000 | Minimum cached tokens in the previous turn before checking for a cache break |
| `--cache-drop RATIO` | 0.5 | Cache reads below this fraction of the expected amount count as a break |
| `--loop-window SECONDS` | 60 | Suspected loop: within this many seconds |
| `--loop-requests N` | 15 | Suspected loop: at least this many requests |
| `--loop-max-output TOKENS` | 150 | Suspected loop: average output at most this many tokens counts as low output |
| `--repeat N` | 3 | This many consecutive requests with identical output counts as a suspected loop |
| `--format FORMAT` | `table` | `table`, `markdown`, `json` |
| `-o`, `--output FILE` | Screen | Write to a file |
| `--top N` | 10 | Number of findings listed per type |
| `-q`, `--quiet` | — | Don't print the scan summary and warnings |

### `watch` options

| Option | Default | Description |
|---|---|---|
| `PATH ...` | Local logs | Log files or folders |
| `--window DURATION` | `5h` | Window length, for example `5h`, `90m` (hours when no unit is given; 1 minute to 30 days) |
| `--mode MODE` | `block` | `block`: blocks aligned with quota resets; `rolling`: the last N hours |
| `--budget AMOUNT` | — | Budget for the window (in `--currency`) |
| `--warn RATIO` | 0.8 | Warn once this fraction of the budget is used |
| `--interval DURATION` | `10s` | Refresh interval (at least 1 second) |
| `--once` | — | Compute once and exit; exit code 3 when over `--budget`, 4 when within it but the data is incomplete |
| `--allow-incomplete` | — | With `--once` and `--budget`: judge by the computed cost even when the data is incomplete |
| `--format FORMAT` | `table` | `table`, `json`; `json` requires `--once` |
| `--on-alert COMMAND` | — | Run once when the warning threshold is reached and once when over budget (requires `--budget`) |
| `--at DATETIME` | Now | Look at a specific moment, for example `2026-12-13T18:00` (uses `--utc-offset` when no time zone is given) |
| `--no-color` | — | Disable colors |

### Environment variables

| Variable | Description |
|---|---|
| `TOKENCOST_RATES` | Another rate table layer (after `~/.tokencost/rates.toml`, before `--rates`) |
| `TOKENCOST_CACHE_DIR` | Parse cache location (default: `%LOCALAPPDATA%\tokencost\Cache` on Windows, `~/Library/Caches/tokencost` on macOS, `~/.cache/tokencost` elsewhere) |
| `CLAUDE_CONFIG_DIR`, `CODEX_HOME` | Claude Code and Codex folders (the same variables the tools themselves use) |
| `TOKENCOST_ZSTD` | Choose the decompressor: `stdlib`, `zstandard`, `cli`, or `none` to skip compressed files |
| `TOKENCOST_REDACT_KEY` | Key for `--redact`: with it set, a name gets the same code every time |
| `TOKENCOST_DEBUG` | Set to `1` to show the full traceback on internal errors |
| `NO_COLOR` | Any value disables colors in `watch` |

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success (no usage after filtering also counts as success) |
| 1 | Runtime failure: no log files found (except `watch`), output file not writable, `init-rates` target already exists, `doctor` found errors, internal error |
| 2 | Usage or configuration error: invalid options, a broken rate table, missing exchange rate, a given path that doesn't exist |
| 3 | Over the limit: `--fail-over`, or `watch --once` with usage in the window above `--budget` |
| 4 | `--fail-over` (or `--budget` with `watch --once`) was given and the limit was not exceeded, but the data is incomplete and can't count as a pass |
| 130 | Interrupted with Ctrl+C (`watch` exits with 0 when stopped with Ctrl+C) |

## Rate tables

Rate tables are TOML text files **stacked in layers**; later layers override earlier ones per model name (models a layer doesn't mention keep the earlier price):

1. The built-in table ([`tokencost/data/default_rates.toml`](tokencost/data/default_rates.toml), with official sources and dates)
2. `~/.tokencost/rates.toml` (created by `tokencost init-rates`; you can keep only the models you want to change)
3. The file named by the `TOKENCOST_RATES` environment variable
4. `--rates FILE` (repeatable, applied in order)

A layer with `replace_defaults = true` discards every model from the layers before it. A file that is specified but can't be read is an error, never silently skipped.
`tokencost rates` shows which layer each model's price comes from.

```toml
currency = "USD"                 # the rate table's currency
long_context_threshold = 200000  # requests with input ABOVE this use long-context rates (equal does not count)

[exchange_rates]
TWD = 33.0                       # for --currency TWD: 1 USD = 33 TWD

[models."claude-opus-5-5"]       # the model name as it appears in the logs
input = 4                        # price per 1 million tokens
output = 20
cache_write_5m = 5
cache_write_1h = 8
cache_read = 0.20
service_tiers = { batch = 0.5, fast = 2, us = 1.1 }  # optional: other pricing tiers as multiples of the list price
# no reasoning = reasoning tokens are priced as output; no long_context = no long-context surcharge

[models."gemini-4-carbon"]
input = 4.00
output = 20.00
cache_write = 4.00               # use this one key when 5-minute and 1-hour cache writes cost the same
cache_read = 0.20

[models."gemini-3.8-flash"]      # prices before the change
input = 0.75
output = 3.75
cache_write = 0.75
cache_read = 0.075

[[models."gemini-3.8-flash".price_changes]]  # optional: one block per later price change (double brackets)
effective_from = 2027-01-01      # the prices below apply from this time; no quotes, UTC unless an offset is given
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
long_context_threshold = 272000  # optional: this model's own threshold

[models."gpt-6.2-sol".long_context]
input = 4.00
output = 15.00
cache_write_5m = 5.00
cache_write_1h = 10.00
cache_read = 0.20
```

Rules:

- Every model needs `input`, `output`, `cache_read` and a cache write price (`cache_write`, or both `cache_write_5m` and `cache_write_1h`); `reasoning` is optional
- Model names may use wildcards (`* ? [ ]`); an exact name wins, then the **longest** wildcard pattern; names are case-sensitive
- Missing or misspelled keys, negative numbers, `nan` / `inf`, text and other invalid values are rejected **before scanning starts**, naming the model and the key
- Rate tables in different currencies can't be mixed; to switch the whole table to another currency, write `currency = "TWD"` together with `replace_defaults = true`
- Models found in the logs but not in the rate table: tokens are still counted, the cost shows as 未定價 ("unpriced") and is left out of the total, and the model names are listed at the end.
  A dated name (`gpt-5.1-2025-11-13`, `claude-opus-4-5-20251101`) that isn't found is looked up again without the date
- `prices_checked = 2027-01-01` records when prices were checked; when that is over 90 days ago, reports, comparisons, audits and `doctor` say so
- `tokencost rates` prints a **fingerprint** of the whole table: two reports with the same `rates_fingerprint` were priced in exactly the same way
- Built-in prices go out of date; the official pricing pages are authoritative (comments in the built-in file give each provider's source URL and caveats, such as DeepSeek peak pricing)

### Pricing tiers

When a log states the tier, the model's `service_tiers` multiplier applies:

| Tier | Where it is read from |
|---|---|
| `fast` | Claude's `usage.speed` |
| `batch`, `flex`, `priority`, `ultrafast` | `usage.service_tier`, `service_tier` in OpenAI responses, batch API result files, the CSV `service_tier` column |
| `us` | Claude's `usage.inference_geo` (US-only processing) |

- When two apply at once, their multipliers are multiplied, for example `fast+us`. When some prices use a different multiplier, list them: `flex = { default = 0.5, cache_read = 1 }`
- A tier the model has no multiplier for is priced **at the list price**, and the report names the model and tier
- `--by tier` groups by tier

### Date-effective prices

A model can have several prices over time: the model's own section holds the earliest price, and each later change adds a `[[models."model".price_changes]]` block.
Models without `price_changes` (including existing custom rate tables) keep one price for every date.

- **Each request is priced by its own timestamp**: before `effective_from` the previous price applies, and **exactly at that time the new price applies**. A report that spans a price change prices each side at its own rate and adds them up
- **Times are UTC**: a bare date means 00:00 UTC on that day. To use another time zone, write the time with an offset, such as `2027-01-01T00:00:00-08:00`
- **`--utc-offset` never affects prices**; it only decides how the report splits days. With the default `+08:00`, usage before 8 a.m. on the day of a change still gets the old price
- **Every block must list the full set of prices**; nothing carries over from the previous block except `long_context_threshold`, which falls back to the model's own.
  If the model has a `long_context` surcharge, each block must state it too (write `long_context = "same"` if there is no longer one)
- **Overrides replace the whole model**: if your own rate table defines a model, the built-in price changes, long-context threshold and tier multipliers no longer apply to it,
  so add `price_changes`, `long_context_threshold` and `service_tiers` yourself if you need them.
  Watch for this if you copied the whole table with `init-rates`
- Records without a time are counted as unparseable lines and reported at the end, except in batch API result files, which use the file's modification time. CSV rows with only a date are treated as noon UTC

Price changes already in the built-in table (checked 2027-01-01 against each provider's announcements and the official pricing pages of the time):

| Model | Effective (UTC) | Change |
|---|---|---|
| `gpt-5.6-terra`, `gpt-5.6-luna` | 2026-07-30 | 20% and 80% cheaper |
| `gemini-3.6-flash` | 2026-08-13 | Everything halves |
| `deepseek-v4-pro`, `deepseek-v4-flash` | 2026-08-16 16:00 | More expensive, with separate peak and off-peak prices (the peak price is used here) |
| `gpt-5.6-sol` | 2026-08-21 to 11-30 | Promotion: input 5 → 4, output 30 → 20, cache read 0.50 → 0.40 |
| `deepseek-v4-flash` | 2026-09-10 04:00 | Cheaper: billed as `deepseek-flash` |
| `claude-sonnet-5-5` | 2026-10-07 | Cache read 0.20 → 0.10; nothing else changes |
| `gemini-4-carbon`, `gemini-4-argon` | 2026-12-01 | Launch pricing ends, everything doubles |
| `gemini-3.8-flash`, `gemini-3.6-flash` | 2027-01-01 | Everything doubles: input 1.50, output 7.50, cache read 0.15 |
| Gemini 4 (`gemini-4-*`, `gemini-helium`) | 2027-01-12 | Cache writes cost 1.25 × the input price, except in Batch; nothing else changes |
| `gpt-6.2-astra`, `gpt-6.2-sol` | 2027-03-01 08:00 | Ultrafast goes from 3 × to 6 × the list price; nothing else changes |

Usage before the first change listed for a model gets that model's earliest price. Announcements that give a date without a time zone are taken as UTC;
if the provider means Pacific Time, the change takes effect 7–8 hours later than assumed here, and requests in between get the new price too early.

## How it is calculated

| | Claude Code | Codex | Gemini CLI |
|---|---|---|---|
| One request | `message.usage` on `assistant` lines; each entry of `iterations` when present (automatic compaction, advisor models, fallback after a refusal) | `token_usage_record` (includes compaction requests) and `last_token_usage` in `token_count` events, counted once per request | `tokens` on `type: "gemini"` messages |
| Duplicates | Deduplicated across files by `message.id` + `requestId`, taking the max of each field | Events whose cumulative counts didn't change are skipped; history copied into forks and subagents is not counted again; only one copy of a session is read | Merged by message `id` (including `$patch` edits) |
| Input | `input_tokens` | `input_tokens` − cache reads − cache writes | `input` + `tool` − `cached` |
| Output / reasoning | `output_tokens` (includes reasoning) / `output_tokens_details.thinking_tokens` | `output_tokens` (includes reasoning) / `reasoning_output_tokens` | `output` + `thoughts` / `thoughts` |
| Cache writes | 5-minute and 1-hour counted separately; older logs with only a total count as 5-minute | `cache_write_input_tokens` (counted as 5-minute) | None |
| Cache reads | `cache_read_input_tokens` | `cached_input_tokens` | `cached` |
| Project | `cwd`; falls back to the folder name under `projects/` | `cwd` | The project folder name under `tmp/` |
| Session | `sessionId` (falls back to the file name) | `id` from `session_meta` | `sessionId` |

- **Refusals**: Claude requests refused before any output are not billed and not counted, except in the `bio`, `frontier_llm` and `reasoning_extraction` categories, which are billed and counted
- **Reasoning tokens** are part of the output: the reasoning share of the output is priced at the `reasoning` rate (which defaults to the output rate)
- **Long context**: when a request's input + cache writes + cache reads exceed the threshold, the **whole** request (output included) uses the `long_context` rates;
  the built-in table follows the official thresholds: 100,000 for Claude Haiku 5.5, 272,000 for OpenAI gpt models, and the 200,000 default for the rest
- **Cache savings rate**: money saved by caching ÷ what it would have cost without any caching
- **Dates**: each request's time is converted to a local date using `--utc-offset`
- **Bad lines**: lines that look like usage records but can't be parsed are skipped and counted; lines unrelated to usage are not checked
- **Bad files**: unreadable files, truncated or corrupt archives, and archives that expand beyond 8 GB: whatever can be read is counted, and the file name and reason are listed.
  If a parse process is killed (for example, out of memory), its files are retried and only the file that caused it is skipped
- **Parse cache**: each file's parse result is remembered by path + size + modification time and reused next time if unchanged (only numbers and names are stored, never log contents);
  the whole cache is discarded when the tokencost version changes
- Logs are only read; no log file is ever modified or deleted

## Output formats

**Table**: the project column shows only the folder name; when different paths share a folder name, the full path is shown instead. Long values keep their end, with the start replaced by "…".

**JSON** (excerpt):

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
  "gate": { "metric": "cost_total", "limit": 1.0, "actual": 16.137, "status": "exceeded",   // null without --fail-over
            "allow_incomplete": false, "problems": [ ... ] },
  "group_by": ["model"], "sort": "key", "limit": null,
  "rows": [ { "model": "gpt-6.2-sol", "requests": 2, "...": "(same fields as CSV)" } ],
  "omitted_rows": 0,
  "total": { "requests": 5, "...": "..." },
  "savings_rate": 0.729086,
  "unpriced_models": { "claude-future-9": 1 }, "unknown_tiers": [],
  "top_sessions": [ { "source": "codex", "session": "...", "project": "...", "models": { "gpt-6.2-sol": 2 },
                      "first_at": "...", "last_at": "...", "duration_seconds": 3600.0, "cost_total": 0.174 } ]
}
```

(`"(內建預設費率表)"` means "(built-in default rate table)".)

### JSON schema

The JSON from `report`, `compare`, `audit`, `watch`, `rates` and `doctor` carries a `schema_version`. Print the full definition (JSON Schema 2020-12) with:

```sh
tokencost schema report
```

New fields don't change the version, so readers must ignore fields they don't know. Removing, renaming or changing the meaning of a field raises the version and is recorded in the [changelog](CHANGELOG.md) (Traditional Chinese).

### CSV

One row per group, with no total row. The columns are the grouping fields followed by:

`requests`, `long_context_requests`, `unpriced_requests`, `input_tokens`, `output_tokens`, `reasoning_tokens`,
`cache_write_5m_tokens`, `cache_write_1h_tokens`, `cache_read_tokens`, `cost_input`, `cost_output`, `cost_reasoning`,
`cost_cache_write_5m`, `cost_cache_write_1h`, `cost_cache_read`, `cost_total`, `cache_hit_rate`, `cache_savings`, `cost_without_cache`

`output_tokens` includes reasoning; `cost_output` excludes it (the reasoning cost is in `cost_reasoning`). The project column is the full path in both JSON and CSV;
costs include only priced requests — check `unpriced_requests` to see whether a row is complete.
Names starting with `=`, `+`, `-` or `@` get a leading single quote so Excel doesn't run them as formulas.

## Architecture

```text
tokencost/
├── cli.py            command line: option parsing and validation, subcommands, output to screen or file, warnings, exit codes
├── discovery.py      finding logs: the local tools' default folders, or files / folders given with --input
├── adapters/         parsers (adapters), one per log format
│   ├── base.py       common interface (sniff to detect, parse, find_logs) and sampling helpers
│   ├── claude.py     Claude Code
│   ├── anthropic_usage.py  the Anthropic usage object (tiers, reasoning, multiple inferences), shared by claude and api
│   ├── codex.py      Codex (including duplicate-copy handling)
│   ├── gemini.py     Gemini CLI (JSONL edit records, legacy JSON)
│   ├── api.py        API response logs (Anthropic / OpenAI / DeepSeek / Gemini usage fields)
│   ├── csv_logs.py   CSV usage exports (column aliases)
│   └── __init__.py   registry, auto-detection, entry point for parallel parsing
├── zstd.py           .zst decompression (Python 3.14 stdlib / zstandard / zstd CLI), truncation detection
├── usage.py          normalized per-request usage (Usage) and shared parsing helpers
├── scanner.py        parallel parsing (process pool, falls back to a single process) + cross-file dedup + cache
├── cache.py          parse result cache (JSON, invalidated on version or file changes)
├── output.py         writing files: a temporary file first, then swapped in as a whole
├── rates.py          rate tables: layering, strict validation, model matching, pricing, pricing tiers, cache savings, exchange rates, fingerprint
├── report.py         pricing, filtering, day splitting by time zone, grouping, sorting, currency conversion, cache metrics, session stats
├── formatters.py     tables (CJK-width aware), JSON, CSV
├── html_report.py    offline HTML report (inline CSS / SVG / JS)
├── metrics.py        shared metrics: per-request cost, active time, burn rate, cost distribution, cumulative curves
├── compare.py        side-by-side comparison: metrics and differences, terminal table, Markdown, JSON
├── html_compare.py   HTML comparison report (burn curves, grouped bars)
├── audit.py          waste and anomaly audit: cache breaks, context bloat, suspected loops, estimated waste and suggestions
├── watch.py          live monitoring: block and rolling windows, budget and projection, alerts, refresh loop
├── gate.py           limit checks (--fail-over) and data completeness
├── redact.py         replacing projects, sessions and paths with codes
├── schemas.py        formal schemas of the JSON outputs
├── doctor.py         health checks
└── data/default_rates.toml   built-in rate table
```

Data flow:

```text
discovery ──▶ scanner ──(cache hit)─────────────┐
 find logs      │                                ▼
                └──(process pool)──▶ adapters ◀── zstd   dedup
                                    detect + parse         │
                                                           ▼
             rates ──▶ report ──▶ formatters / html_report ──▶ cli (stdout / file; warnings to stderr)
          rate table  aggregate    table / JSON / CSV / HTML
                          │
                          ├──▶ metrics ──▶ compare / html_compare   side-by-side comparison
                          ├──▶ audit                                waste and anomalies
                          └──▶ watch                                live monitoring
```

Design principles:

- **Parsing and pricing are separate**: parsers produce only normalized token counts and UTC times (`Usage`); time zones, filters, prices and currencies are applied at aggregation time
- **A new format is one adapter**: implement `sniff` (decide from the start of a file whether it is your format) and `parse` (streaming), then add it to the registry
- **Large files stay fast**: lines are read as bytes and filtered by byte matching before any JSON parsing; files are parsed in parallel, largest first;
  unchanged files come from the cache
- **Errors don't stop the run**: problems with a single line or file are recorded and reported at the end; only configuration errors (options, rate tables, exchange rates) stop before scanning
- **Defenses against dirty data**: at most 64 MB is read per line (longer lines are split and counted as bad, so a huge file without newlines is never read into memory at once); numeric overflow, deeply nested JSON and implausible token counts (over 10 billion) only count as bad lines; whole-file JSON formats are capped at 256 MB (measured after decompression); anything unexpected ends up as an error for that file only
- **Every command shares the same filtering and pricing**: `report`, `html`, `compare`, `audit` and `watch` use the same `iter_filtered` and `RateTable`, so the numbers always agree

## Development

```sh
pip install -e ".[dev]"          # pytest, ruff, mypy, build

python -m pytest                 # unit and integration tests (warnings are errors)
python -m ruff check .           # lint
python -m ruff format --check .  # formatting
mypy                             # type checking (strict)
python benchmarks/bench.py       # speed test (200k lines of simulated logs, deleted afterwards), see BENCHMARK.md
python benchmarks/stress.py ledger      # correctness stress test: costs checked group by group against an independent ledger
python benchmarks/stress.py concurrent  # several tokencost processes while logs are being written
python benchmarks/stress.py watch       # memory use of a long-running watch
python -m build                  # build sdist and wheel (should produce no warnings)
```

The tests cover every parser, fuzzing (150 random corruptions for each of 5 formats plus random garbage files, making sure dirty data never stops the program),
truncated archives and huge single lines, cross-time-zone timestamps, rates and caching, the comparison and audit algorithms, the monitoring loop (tested with a fake clock and sleep, so it never hangs),
and integration tests and invalid input for every command.

GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs lint, type checks and tests on Ubuntu, Windows and macOS with Python 3.11–3.14,
plus the zstandard decompressor tests, a 100k-line stress test (peak memory must stay under 200 MB), cost verification over 100k requests and a concurrency test, and packaging (build the sdist and wheel, check for warnings, install the wheel and run commands).

`ASSUMPTIONS.md` (design decisions) and `BENCHMARK.md` (performance) are written in Traditional Chinese.

## Known limitations

- Costs are **public list prices for tokens**, not an invoice: tool fees such as web search, Gemini's hourly cache storage, discounts and taxes are not included
- Some things are not in the logs, which makes costs too low: Codex logs don't say whether Fast was used; OpenAI's 10% surcharges for regional processing and FedRAMP, and 40% for Private Inference;
  Google Cloud's 10% surcharge for regional endpoints; the higher audio input price of Gemini 3 Flash Preview, 3.1 Flash-Lite and 2.5 Flash-Lite;
  Claude Code doesn't record the usage of the request that compacts a conversation (the report says how many there were); older Codex versions occasionally miss a request's usage
- Models that aren't in the rate table show as unpriced and are left out of the total: those without an official price (such as `codex-auto-review`) and some older models
  (such as `gpt-5`, `gemini-2.5-pro` and `gemini-2.5-flash`); add them to your own rate table
- The built-in table only covers price changes since July 2026, so costs for earlier usage may differ from the list prices of the time; add each period with `price_changes` if you need them
- OpenAI's discounts for background requests with a 2-hour or 8-hour completion window (30% and 40% off) aren't recorded in the response, and neither is Gemini's invite-only Contributor tier (50% off), so those costs are too high
- When one Claude Haiku 5.5 request contains several inferences, the long-context threshold is checked against their sum, which may overestimate the cost
- No time-of-day pricing (DeepSeek's off-peak discount): the built-in table uses the peak price, so adjust it yourself. Date-effective prices are supported, see [Date-effective prices](#date-effective-prices)
- Gemini CLI and Gemini API usage records don't include cache write tokens, so the Gemini 4 cache write surcharge that starts on 2027-01-12 can't be calculated from them and
  costs are underestimated (by up to 20% of the uncached input); logs that record cache writes separately, such as CSV, are priced correctly
- Codex and Gemini logs don't distinguish cache write lifetimes, so all cache writes are priced at the 5-minute rate
- Gemini CLI logs only contain a hashed project folder name, not the full path
- `audit`'s estimated waste is an upper bound; loops can only be inferred from token counts without seeing the actual content, so some will be missed or misjudged
- `watch`'s block mode looks back at most 24 hours (or 4 windows) to work out how blocks chain together; with continuous use beyond that, block boundaries may differ from the official ones. The official reset rules may also change

## License

[MIT](LICENSE). Design decisions and trade-offs are in [ASSUMPTIONS.md](ASSUMPTIONS.md); performance numbers are in [BENCHMARK.md](BENCHMARK.md) (both in Traditional Chinese).
