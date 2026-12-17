# 台股儀表板資料更新套件

先改「資料更新」這一層：`update_data.py` 把 TWSE／TPEx 官方資料（FinMind／yfinance 備援）
整理成單一 `data.json`，你的深色模式 HTML 儀表板只要 `fetch('data.json')` 就能顯示，
不用在前端處理各家 API 格式。

## 檔案

| 檔案 | 用途 |
|---|---|
| `update_data.py` | 資料更新腳本（Python 3.11+，核心只用標準函式庫） |
| `data.json` | 範例輸出（實際跑出來的，`data_date` 見檔內） |
| `requirements.txt` | 選用相依（只有 yfinance；不裝也能跑） |
| `github-actions-update-data.yml` | GitHub Actions 排程範本，放到 repo 的 `.github/workflows/update-data.yml` |

## 本機執行

```bash
python update_data.py                      # 最新交易日 -> data.json
python update_data.py --date 2026-12-16    # 指定日期（非交易日自動往回找最多 7 天）
python update_data.py --holdings 3661,4958,6669,2330,2454,2368,4991
python update_data.py --no-yfinance --no-finmind   # 只用 TWSE/TPEx 官方資料
python update_data.py --joint-ma-cap 60            # 同買候選 MA 計算上限（預設 40）
pip install -r requirements.txt            # 選用：啟用美股與上櫃 MA 備援
FINMIND_TOKEN=你的token python update_data.py      # 選用：FinMind 歷史備援
```

預設持股就是你的 7 檔：3661 世芯-KY、4958 臻鼎-KY、6669 緯穎、2330 台積電、
2454 聯發科、2368 金像電、4991 環宇-KY（4991 為上櫃，其餘上市，腳本自動判別）。

結束碼：全部或部分成功為 0（部分失敗看 `errors[]`）；完全抓不到資料才非 0。

## 資料來源與備援順序

| 資料 | 主來源（官方） | 備援 |
|---|---|---|
| 上市收盤、指數、官方類股 | TWSE `MI_INDEX` | — |
| 上市三大法人（個股／合計金額） | TWSE `T86`／`BFI82U` | — |
| 上市融資融券 | TWSE `MI_MARGN` | 往回找最近公布日，標 `stale` |
| 上櫃收盤／三大法人／融資融券 | TPEx `stk_quote_result`／`3itrade_hedge_result`／`margin_bal_result` | 融資同上標 `stale` |
| 歷史收盤（算 MA5/10/20） | 上市 TWSE `STOCK_DAY`；上櫃 TPEx `st43` | FinMind `TaiwanStockPrice`（需 token）→ yfinance（`.TW`/`.TWO`） |
| 美股指數、台積電 ADR | yfinance（`^DJI ^GSPC ^IXIC ^SOX TSM`） | 無（未安裝時 `us_market: null` 並記在 `errors[]`） |

每檔的 MA 都附 `ma_source` 標示實際用了哪個來源；查不到就給 `null`，不編造。
上櫃歷史的 TPEx `st43` 端點目前常回非 JSON（2026-12-17 實測失敗），
所以上櫃 MA 實際多由 yfinance（或 FinMind）補上，`errors[]` 會留下紀錄。

## data.json 結構（schema_version 3）

```jsonc
{
  "data_date": "2026-12-16",          // 資料所屬交易日（不是抓取日）
  "requested_date": "2026-12-17",     // 你要求的日期；盤中未收盤會往回找
  "fetched_at": "2026-12-17T11:50:04+08:00",
  "index": { "close": 36866.52, "change": 764.46, "change_pct": 2.12,
             "turnover_twd": ..., "stock_turnover_twd": ... },
  "official_sectors": { "strongest8": [...], "weakest3": [...] },  // 證交所類股，排除彙總類
  "institutional_totals": {
    "listed": { "foreign_twd": ..., "trust_twd": ..., "dealer_twd": ..., "total_twd": ... },
    "otc_computed_lots": { "foreign": ..., "trust": ..., "dealer": ... }  // 由上櫃個股加總（張）
  },
  "closing_strongest5": [ /* 收盤最強5：上市+上櫃四碼普通股、量>=1000張、
                             漲跌幅排序、同幅以成交金額分高下；含法人買賣超(張) */ ],
  "joint_buy5": [ /* 外資+投信同買最強5：依 min(外資金額,投信金額) 排序，
                     金額=買超股數×收盤；含 MA5/10/20、above_ma*、thin_volume 旗標 */ ],
  "joint_buy_candidates": [ /* 全部同買候選（同排序、同欄位）；
                               MA 計算上限 40 檔，超出者 ma*=null、ma_computed=false、附 ma_note */ ],
  "joint_buy_candidate_count": 61,
  "joint_buy_report5": [ /* 報告版篩選前5：同買+量>=1000張+站上MA5/10/20，同排序；不足5不湊數 */ ],
  "joint_buy_report_pass_count": 5,        // 報告版通過總檔數（僅計已計算 MA 者）
  "joint_buy_eligible_count": 0,           // 候選中量>=1000張的檔數（範例值以 data.json 為準）
  "joint_buy_ma_cap": 40,                  // MA 計算上限（--joint-ma-cap 可調）
  "joint_buy_ma_computed_count": 40,
  "joint_buy_eligible_ma_computed_count": 0,
  "margin": {
    "listed": { "data_date": "...", "stale": false,
                "totals": { "margin_balance_lots": ..., "margin_change_lots": ...,
                            "margin_amount_twd": ..., "short_balance_lots": ..., ... },
                "margin_increase_top5": [...], "margin_decrease_top5": [...],
                "short_increase_top5": [...] },
    "otc": { /* 同上 */ }
  },
  "holdings": [ /* 每檔：收盤/漲跌/量/法人(張)/融資融券增減與餘額/MA 與來源 */ ],
  "us_market": { "^SOX": { "name": "費城半導體", "close": ..., "date": "...", "change_pct": ... } },
  "sources": { "TWSE MI_INDEX": { "data_date": "...", "stale": false } },
  "errors": [ { "source": "...", "error": "...", "attempted_date": "...",
                "last_successful_date": null } ],
  "notes": [...]
}
```

單位：金額為新台幣元；法人、融資融券、成交量為**張**（1 張 = 1000 股，可帶小數）。

`joint_buy5` 只用「同買 + 金額排序」這一條規則；22:50 報告版另加量能與站上均線
過濾，結果在 `joint_buy_report5`（後端直接算好）。完整候選在
`joint_buy_candidates`，前端也可自行用 `thin_volume`、`above_ma5/10/20` 重篩。

MA 計算上限預設 40 檔（`--joint-ma-cap` 可調）：額度先保證同買前 5 檔，
再給量 ≥1,000 張的候選（報告版可能通過者）依排名序，其餘額度再給其他候選；
超出額度者 `ma5/ma10/ma20` 為 `null`、`ma_computed: false` 並附 `ma_note`，
不會被算進報告版通過。未計算的量 ≥1,000 張者排名必低於已計算者，所以只要
已計算通過 ≥5 檔，`joint_buy_report5` 就是完整正確結果；通過不足 5 檔時
才可能漏掉排名較後者，`joint_buy_eligible_count` 與
`joint_buy_eligible_ma_computed_count` 可看出差距。

## HTML 儀表板讀取範例

```html
<script>
async function loadDashboard() {
  const res = await fetch('data.json?t=' + Date.now()); // 避免快取到舊檔
  const d = await res.json();
  document.querySelector('#date').textContent =
    `資料日期 ${d.data_date}（更新 ${d.fetched_at.slice(0, 16).replace('T', ' ')}）`;
  document.querySelector('#index').textContent =
    `${d.index.close.toLocaleString()}（${d.index.change_pct > 0 ? '+' : ''}${d.index.change_pct}%）`;
  const rows = d.holdings.map(h => `<tr>
    <td>${h.code} ${h.name}</td><td>${h.close}</td>
    <td class="${h.change_pct >= 0 ? 'up' : 'down'}">${h.change_pct}%</td>
    <td>${h.foreign_lots}</td><td>${h.trust_lots}</td>
    <td>${h.ma5 ?? '—'} / ${h.ma10 ?? '—'} / ${h.ma20 ?? '—'}</td></tr>`).join('');
  document.querySelector('#holdings tbody').innerHTML = rows;
  if (d.errors.length) console.warn('部分來源失敗', d.errors);
}
loadDashboard();
</script>
```

`data.json` 與 HTML 同目錄、或 GitHub Pages 同 repo 即可；跨網域時注意 CORS。

## GitHub Actions 設定

1. 把 `update_data.py`、`requirements.txt`、`data.json` 放進 repo 根目錄
   （或改 workflow 裡的路徑）。
2. 把 `github-actions-update-data.yml` 改名放至 `.github/workflows/update-data.yml`。
3. （選用）在 repo **Settings → Secrets and variables → Actions** 新增
   `FINMIND_TOKEN`。沒有也能跑，只是少一層歷史備援。**不要把 token 寫進程式或 commit。**
4. 排程：週一至週五台北時間 14:45、17:30、22:50（workflow 內已換算 UTC cron）。
   也可以在 Actions 頁面手動 `workflow_dispatch`。
5. 每次跑完若 `data.json` 有變化就自動 commit；儀表板用 GitHub Pages 讀同一份即可。

## 已知限制

- **盤中跑**：當日收盤未公布時自動往回找最近交易日，`data_date` 會標明，不會拿盤中價假裝收盤。
- **法人與融資融券**：交易日傍晚才公布。14:45 那次法人可能還沒出來、融資會標 `stale`
  並用最近公布日；17:30／22:50 再跑就會補齊。
- **TPEx 速度與穩定性**：上櫃端點偶爾慢或回非 JSON，腳本有重試與備援，整體約 1–2 分鐘。
- **yfinance**：非官方來源，美股為最近收盤（附 `date`），可能延遲；台股 MA 僅作備援。
- **FinMind**：免費額度有限，只在官方歷史失敗時才呼叫，且需自備 token。
- 本套件只做資料整理，買賣判斷仍看 22:50／08:30 報告；分析非保證獲利。

## dashboard.html（法人籌碼顯示）

單一檔案、深色模式、無外部相依（不用 CDN，離線與 GitHub Pages 都能跑），
`fetch('data.json')` 後顯示：

- 表頭：資料日期、更新時間、加權指數收盤／漲跌／總成交金額；
  `errors[]` 非空或有來源 `stale` 時，頂部黃色橫幅逐項列出失敗來源。
- 三大法人合計卡片：上市外資／投信／自營商（自行、避險分列）／合計，單位億元；
  上櫃為個股加總張數（`otc_computed_lots`，data.json 未提供上櫃金額）。
  紅色買超、綠色賣超（台股慣例）。
- 外資投信同買最強 5 檔表：外資／投信張數與金額、自營、成交量（量薄標記）、
  MA5/10/20 數值與站上／跌破徽章。附「報告版篩選」開關
  （量 ≥1,000 張且站上三均線）：直接顯示後端算好的 `joint_buy_report5`，
  註腳標示候選總數與通過檔數，不足 5 檔不湊數。舊版 data.json（無此欄位）
  會退回前端篩 `joint_buy_candidates`，再退回只篩預排前 5 檔並註明。
- 當日收盤最強 5 檔表（漲停標記、量、成交金額、法人張數）。
- 持股籌碼表（7 檔）：法人張數、均線位置、融資／融券增減與餘額，
  附由資料直接判讀的標籤（外資投信同買、投信賣超、站上三均線、融資增加等）。
- 上市／上櫃融資融券：餘額與增減、融資金額、買賣／回補張數，
  以及融資增加／減少前 5、融券增加前 5；非當日資料會標示日期。
- 美股卡片：道瓊／S&P 500／Nasdaq／費半／台積電 ADR 最近收盤與漲跌幅。

使用方式：把 `dashboard.html` 與 `data.json` 放在同一個資料夾
（repo 根目錄、GitHub Pages 同 repo 即可）。本機預覽不要用 `file://` 直接開
（瀏覽器會擋 fetch），在此資料夾執行 `python -m http.server 8000` 後開
`http://localhost:8000/dashboard.html`。讀不到 data.json 時頁面會顯示上述檢查清單。
手機上表格可橫向捲動。


## 盤中即時（intraday）

`update_data.py` 預設另抓 TWSE MIS 即時行情
（`mis.twse.com.tw/stock/api/getStockInfo.jsp`，約 5 秒延遲），
寫入頂層 `intraday`：`date`（行情日期）、`fetched_at`、
`market_status`（`intraday`／`preopen`／`closed`，依台北時間
09:00–13:30 概略判斷）、`stale`（行情日期非今日）、
`index`（加權指數開／高／低／目前／昨收／漲跌）與
`quotes[]`（持股＋報告版 5 檔＋收盤最強 5 檔，去重後以
`groups` 標分類；每檔含開／高／低／目前／昨收／漲跌幅／
成交量張／時間）。MIS 無最新成交欄位（`z='-'`）時用最後成交價，
再退買賣中間價，`price_source` 標示來源。`--no-intraday` 可關閉。

注意：盤中資料與收盤資料分開判讀——`intraday.date` 是今天盤中，
`data_date` 仍是最近收盤日（法人／融資融券以收盤日為準）。
GitHub Actions 排程在盤中時段（14:45 前）跑也會帶當日盤中行情；
要更即時可在 Actions 手動 Run workflow，或本機重跑腳本。
儀表板頂部「盤中即時」區塊顯示指數卡片與個股盤中表，
行情非今日時會明確標示。
