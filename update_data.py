#!/usr/bin/env python3
"""台股儀表板資料更新：TWSE / TPEx 官方資料為主，FinMind / yfinance 為輔。

輸出單一 data.json，供深色模式 HTML 儀表板 fetch 使用。
原則：只寫查到的實際數字；單一來源失敗時輸出 partial 結果並在 errors[] 說明，
不以舊資料假裝即時資料。Python 3.11+，核心只用標準函式庫（urllib）。

用法：
    python update_data.py                 # 最新交易日（往回找最多 7 天）
    python update_data.py --date 2026-12-16 --out data.json
    python update_data.py --holdings 3661,4958,6669 --no-yfinance
環境變數：FINMIND_TOKEN（選用，勿寫死在程式或 repo 裡）
"""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_HOLDINGS = ["3661", "4958", "6669", "2330", "2454", "2368", "4991"]
HEADERS = {"User-Agent": "Mozilla/5.0 (taiwan-stock-dashboard data updater)"}
US_TICKERS = {"^DJI": "道瓊工業", "^GSPC": "S&P 500", "^IXIC": "Nasdaq",
              "^SOX": "費城半導體", "TSM": "台積電 ADR"}
# 同買候選 MA 計算上限（檔）：候選可能 60+ 檔，逐檔抓歷史慢且易被限流。
# 額度優先給量>=1000 張（報告版篩選可能通過）者，依排名序；其餘額度再給其他候選。
# 超出額度者 ma*=null 並在 ma_note 說明，不編造。
JOINT_MA_CAP = 40


# ---------------------------------------------------------------- utilities
def num(v):
    """'1,234.5' / '+5.50' / '--' / HTML 漲跌符號 -> float 或 None。"""
    if v is None:
        return None
    s = re.sub(r"<[^>]+>", "", str(v)).replace(",", "").strip()
    if s in ("", "--", "---", "X", "除權息"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def lots(shares):
    """股 -> 張（保留 1 位小數，整數時回 int）。"""
    if shares is None:
        return None
    v = shares / 1000
    return int(v) if v == int(v) else round(v, 1)


def is_common(code: str) -> bool:
    """四碼普通股（排除 ETF 00xx、權證等六碼代號）。"""
    return bool(re.fullmatch(r"[1-9]\d{3}", code or ""))


def roc(d: date) -> str:
    return f"{d.year - 1911}/{d.month:02d}/{d.day:02d}"


def fetch_json(url: str, timeout: int = 30, retries: int = 2):
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001 - 記錄後重試/降級
            last = e
            if i < retries:
                time.sleep(2 * (i + 1))
    raise last


class Collector:
    def __init__(self):
        self.errors = []
        self.sources = {}

    def error(self, source, exc, attempted=None, last_ok=None):
        self.errors.append({"source": source, "error": str(exc),
                            "attempted_date": attempted,
                            "last_successful_date": last_ok})

    def ok(self, source, data_date, stale=False):
        self.sources[source] = {"data_date": data_date, "stale": stale}


# ---------------------------------------------------------------- TWSE 上市
def twse_mi_index(d: date):
    """回傳 (index_dict, sectors, closes{ code: row })；無資料 raise。"""
    url = ("https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json"
           f"&date={d:%Y%m%d}&type=ALLBUT0999")
    j = fetch_json(url)
    if j.get("stat") != "OK":
        raise ValueError(f"MI_INDEX stat={j.get('stat')}")
    index, sectors, closes = None, [], {}
    for tb in j.get("tables", []):
        title, fields, rows = tb.get("title") or "", tb.get("fields") or [], tb.get("data") or []
        if "價格指數(臺灣證券交易所)" in title:
            for r in rows:
                sign = -1 if "-" in re.sub(r"<[^>]+>", "", r[2]) else 1
                item = {"name": r[0], "close": num(r[1]),
                        "change": sign * abs(num(r[3]) or 0), "change_pct": num(r[4])}
                if r[0] == "發行量加權股價指數":
                    index = item
                elif r[0].endswith("類指數") and r[0] not in (
                        "水泥窯製類指數", "機電類指數", "化學生技醫療類指數", "電子工業類指數",
                        "塑膠化工類指數"):
                    # 排除彙總類別，避免與成分類股重複排名
                    sectors.append(item)
        elif "每日收盤行情" in title:
            ix = {f: i for i, f in enumerate(fields)}
            for r in rows:
                code, close = r[ix["證券代號"]].strip(), num(r[ix["收盤價"]])
                if close is None:
                    continue
                sign = -1 if "-" in re.sub(r"<[^>]+>", "", r[ix["漲跌(+/-)"]]) else 1
                chg = sign * (num(r[ix["漲跌價差"]]) or 0)
                closes[code] = _quote(code, r[ix["證券名稱"]].strip(), "listed", close, chg,
                                      num(r[ix["成交股數"]]), num(r[ix["成交金額"]]),
                                      num(r[ix["開盤價"]]), num(r[ix["最高價"]]), num(r[ix["最低價"]]))
        elif "大盤統計資訊" in title and index is not None:
            for r in rows:
                if r[0].startswith("總計"):
                    index["turnover_twd"] = num(r[1])
                if r[0].startswith("1.一般股票"):
                    index["stock_turnover_twd"] = num(r[1])
    if not closes:
        raise ValueError("MI_INDEX 無收盤行情（可能非交易日）")
    sectors = [s for s in sectors if s["change_pct"] is not None]
    sectors.sort(key=lambda s: s["change_pct"], reverse=True)
    return index, sectors, closes


def _quote(code, name, market, close, chg, vol_shares, turnover, o, h, lo):
    prev = close - chg
    pct = round(chg / prev * 100, 2) if prev else None
    return {"code": code, "name": name, "market": market, "close": close,
            "change": round(chg, 2), "change_pct": pct,
            "open": o, "high": h, "low": lo,
            "volume_lots": lots(vol_shares), "turnover_twd": turnover,
            "limit_up": bool(pct is not None and pct >= 9.85)}


def twse_t86(d: date):
    """三大法人買賣超（股）。foreign = 外陸資 + 外資自營商。"""
    url = ("https://www.twse.com.tw/fund/T86?response=json"
           f"&date={d:%Y%m%d}&selectType=ALLBUT0999")
    j = fetch_json(url)
    if j.get("stat") != "OK" or not j.get("data"):
        raise ValueError(f"T86 stat={j.get('stat')}")
    ix = {f: i for i, f in enumerate(j["fields"])}
    out = {}
    for r in j["data"]:
        code = r[ix["證券代號"]].strip()
        out[code] = {
            "foreign_shares": (num(r[ix["外陸資買賣超股數(不含外資自營商)"]]) or 0)
                              + (num(r[ix["外資自營商買賣超股數"]]) or 0),
            "trust_shares": num(r[ix["投信買賣超股數"]]) or 0,
            "dealer_shares": num(r[ix["自營商買賣超股數"]]) or 0}
    return out


def twse_bfi82u(d: date):
    """上市三大法人買賣金額合計（元）。"""
    url = f"https://www.twse.com.tw/fund/BFI82U?response=json&dayDate={d:%Y%m%d}&type=day"
    j = fetch_json(url)
    if j.get("stat") != "OK":
        raise ValueError(f"BFI82U stat={j.get('stat')}")
    m = {r[0]: num(r[3]) for r in j["data"]}
    return {"foreign_twd": (m.get("外資及陸資(不含外資自營商)") or 0) + (m.get("外資自營商") or 0),
            "trust_twd": m.get("投信"),
            "dealer_twd": (m.get("自營商(自行買賣)") or 0) + (m.get("自營商(避險)") or 0),
            "dealer_self_twd": m.get("自營商(自行買賣)"),
            "dealer_hedge_twd": m.get("自營商(避險)"),
            "total_twd": m.get("合計")}


def twse_margin(d: date):
    url = ("https://www.twse.com.tw/exchangeReport/MI_MARGN?response=json"
           f"&date={d:%Y%m%d}&selectType=ALL")
    j = fetch_json(url)
    if not j.get("tables"):
        raise ValueError("MI_MARGN 無資料")
    summary, per = {}, {}
    for tb in j["tables"]:
        if "信用交易統計" in (tb.get("title") or ""):
            for r in tb["data"]:
                summary[r[0]] = {"buy": num(r[1]), "sell": num(r[2]),
                                 "repay": num(r[3]), "prev_balance": num(r[4]),
                                 "balance": num(r[5])}
        elif "融資融券彙總" in (tb.get("title") or ""):
            for r in tb["data"]:
                # 欄位: 代號 名稱 | 資買 資賣 現償 前資餘額 資餘額 限額 | 券買 券賣 現券償還 前券餘額 券餘額 ...
                per[r[0].strip()] = _margin_row(r[1].strip(), num(r[2]), num(r[3]), num(r[5]),
                                                num(r[6]), num(r[9]), num(r[8]), num(r[11]), num(r[12]))
    if not per:
        raise ValueError("MI_MARGN 無個股資料")
    m, s, amt = summary.get("融資(交易單位)", {}), summary.get("融券(交易單位)", {}), \
        summary.get("融資金額(仟元)", {})
    totals = {"margin_balance_lots": m.get("balance"),
              "margin_change_lots": _diff(m.get("balance"), m.get("prev_balance")),
              "margin_buy_lots": m.get("buy"), "margin_sell_lots": m.get("sell"),
              "margin_amount_twd": (amt.get("balance") or 0) * 1000 or None,
              "margin_amount_change_twd": (_diff(amt.get("balance"), amt.get("prev_balance")) or 0) * 1000 or None,
              "short_balance_lots": s.get("balance"),
              "short_change_lots": _diff(s.get("balance"), s.get("prev_balance")),
              "short_sell_lots": s.get("sell"), "short_cover_lots": s.get("buy")}
    return totals, per


def _diff(a, b):
    return None if a is None or b is None else a - b


def _margin_row(name, m_buy, m_sell, m_prev, m_bal, s_sell, s_cover, s_prev, s_bal):
    return {"name": name, "margin_buy_lots": m_buy, "margin_sell_lots": m_sell,
            "margin_balance_lots": m_bal, "margin_change_lots": _diff(m_bal, m_prev),
            "short_sell_lots": s_sell, "short_cover_lots": s_cover,
            "short_balance_lots": s_bal, "short_change_lots": _diff(s_bal, s_prev)}


def twse_history(code: str, end: date):
    """STOCK_DAY 逐月抓收盤（最多 3 個月，湊滿 25 個交易日即停），回傳 [(date, close)]。"""
    out = []
    y, mo = end.year, end.month
    for _ in range(3):
        if len({d for d, _ in out}) >= 25:
            break
        url = ("https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json"
               f"&date={y}{mo:02d}01&stockNo={code}")
        j = fetch_json(url, timeout=20, retries=0)
        for r in j.get("data") or []:
            parts = r[0].split("/")
            d = date(int(parts[0]) + 1911, int(parts[1]), int(parts[2]))
            if d <= end and num(r[6]) is not None:
                out.append((d, num(r[6])))
        mo -= 1
        if mo == 0:
            y, mo = y - 1, 12
    return sorted(set(out))


# ---------------------------------------------------------------- TPEx 上櫃
TPEX = "https://www.tpex.org.tw/web/stock"


def tpex_closes(d: date):
    url = f"{TPEX}/aftertrading/daily_close_quotes/stk_quote_result.php?l=zh-tw&d={roc(d)}"
    j = fetch_json(url, timeout=90, retries=1)  # 此端點實測可達 40 秒，30 秒會誤判超時
    closes = {}
    for tb in j.get("tables", []):
        if "上櫃股票行情" not in (tb.get("title") or ""):
            continue
        ix = {f: i for i, f in enumerate(tb["fields"])}
        for r in tb["data"]:
            code, close = r[ix["代號"]].strip(), num(r[ix["收盤"]])
            if close is None:
                continue
            closes[code] = _quote(code, r[ix["名稱"]].strip(), "otc", close,
                                  num(r[ix["漲跌"]]) or 0, num(r[ix["成交股數"]]),
                                  num(r[ix["成交金額(元)"]]), num(r[ix["開盤"]]),
                                  num(r[ix["最高"]]), num(r[ix["最低"]]))
    if not closes:
        raise ValueError("TPEx 收盤行情無資料")
    return closes


def tpex_flows(d: date):
    """欄位組: 外資(不含自營)2-4, 外資自營5-7, 外資合計8-10, 投信11-13,
    自營自行14-16, 自營避險17-19, 自營合計20-22, 三大法人合計23（股）。"""
    url = f"{TPEX}/3insti/daily_trade/3itrade_hedge_result.php?l=zh-tw&t=D&d={roc(d)}"
    j = fetch_json(url, timeout=60, retries=3)  # 實測偶回空 body，重試可恢復
    out = {}
    for tb in j.get("tables", []):
        for r in tb.get("data") or []:
            if len(r) < 24:
                continue
            out[r[0].strip()] = {"foreign_shares": num(r[10]) or 0,
                                 "trust_shares": num(r[13]) or 0,
                                 "dealer_shares": num(r[22]) or 0}
    if not out:
        raise ValueError("TPEx 三大法人無資料")
    return out


def tpex_margin(d: date):
    url = f"{TPEX}/margin_trading/margin_balance/margin_bal_result.php?l=zh-tw&d={roc(d)}"
    j = fetch_json(url, timeout=60, retries=1)
    per, totals = {}, {}
    for tb in j.get("tables", []):
        for r in tb.get("data") or []:
            # 代號 名稱 前資餘額 資買 資賣 現償 資餘額 ... 前券餘額 券賣 券買 券償 券餘額
            per[r[0].strip()] = _margin_row(r[1].strip(), num(r[3]), num(r[4]), num(r[2]),
                                            num(r[6]), num(r[11]), num(r[12]), num(r[10]), num(r[14]))
        for r in tb.get("summary") or []:
            if "合計" in str(r[1]):
                totals = {"margin_balance_lots": num(r[6]),
                          "margin_change_lots": _diff(num(r[6]), num(r[2])),
                          "margin_buy_lots": num(r[3]), "margin_sell_lots": num(r[4]),
                          "short_balance_lots": num(r[14]),
                          "short_change_lots": _diff(num(r[14]), num(r[10])),
                          "short_sell_lots": num(r[11]), "short_cover_lots": num(r[12])}
            if "融資金" in str(r[1]):
                totals["margin_amount_twd"] = (num(r[6]) or 0) * 1000 or None
                totals["margin_amount_change_twd"] = \
                    (_diff(num(r[6]), num(r[2])) or 0) * 1000 or None
    if not per:
        raise ValueError("TPEx 融資融券無資料")
    return totals, per


def tpex_history(code: str, end: date):
    out = []
    y, mo = end.year, end.month
    for _ in range(3):
        if len({d for d, _ in out}) >= 25:
            break
        url = (f"{TPEX}/aftertrading/daily_trading_info/st43_result.php"
               f"?l=zh-tw&d={y - 1911}/{mo:02d}&stkno={code}")
        j = fetch_json(url, timeout=15, retries=0)
        for tb in j.get("tables", []):
            ix = {f: i for i, f in enumerate(tb.get("fields") or [])}
            ci = ix.get("收盤", ix.get("收盤價"))
            di = ix.get("日期", 0)
            if ci is None:
                continue
            for r in tb.get("data") or []:
                parts = str(r[di]).split("/")
                if len(parts) == 3 and num(r[ci]) is not None:
                    d = date(int(parts[0]) + 1911, int(parts[1]), int(parts[2]))
                    if d <= end:
                        out.append((d, num(r[ci])))
        mo -= 1
        if mo == 0:
            y, mo = y - 1, 12
    if not out:
        raise ValueError("TPEx 歷史行情無資料")
    return sorted(set(out))


# ---------------------------------------------------------------- FinMind / yfinance（選用）
def finmind_history(code: str, end: date, token: str):
    start = end - timedelta(days=75)
    q = urllib.parse.urlencode({"dataset": "TaiwanStockPrice", "data_id": code,
                                "start_date": start.isoformat(), "end_date": end.isoformat(),
                                "token": token})
    j = fetch_json(f"https://api.finmindtrade.com/api/v4/data?{q}")
    out = [(date.fromisoformat(r["date"]), float(r["close"]))
           for r in j.get("data") or [] if r.get("close")]
    if not out:
        raise ValueError("FinMind 無歷史資料")
    return sorted(out)


def yf_history(code: str, market: str, end: date):
    import yfinance as yf  # 選用相依
    suffix = ".TWO" if market == "otc" else ".TW"
    for attempt in range(2):  # 偶發空回應（如 4991.TWO），重試一次
        hist = yf.Ticker(code + suffix).history(period="3mo", auto_adjust=False)
        out = [(ts.date(), float(row["Close"])) for ts, row in hist.iterrows()
               if ts.date() <= end and row["Close"] == row["Close"]]
        if out:
            return sorted(out)
        if attempt == 0:
            time.sleep(2)
    raise ValueError("yfinance 無歷史資料")


def yf_us():
    import yfinance as yf
    out = {}
    for sym, name in US_TICKERS.items():
        hist = yf.Ticker(sym).history(period="7d", auto_adjust=False)
        closes = [(ts.date(), float(r["Close"])) for ts, r in hist.iterrows()
                  if r["Close"] == r["Close"]]
        if len(closes) < 2:
            continue
        (d0, c0), (d1, c1) = closes[-2], closes[-1]
        out[sym] = {"name": name, "close": round(c1, 2), "date": d1.isoformat(),
                    "change_pct": round((c1 / c0 - 1) * 100, 2)}
    if not out:
        raise ValueError("yfinance 美股無資料")
    return out


_MA_CACHE = {}
_SOURCE_DOWN = set()  # 本次執行已確認失敗的歷史來源（如 TPEx st43），後續直接跳過走備援


def moving_averages(code, market, end, token, use_yf, col: Collector):
    if code in _MA_CACHE:
        return _MA_CACHE[code]
    result = _moving_averages(code, market, end, token, use_yf, col)
    _MA_CACHE[code] = result
    return result


def _moving_averages(code, market, end, token, use_yf, col: Collector):
    """官方歷史優先，其次 FinMind（有 token），最後 yfinance；標示來源。"""
    attempts = [("TWSE STOCK_DAY" if market == "listed" else "TPEx st43",
                 lambda: twse_history(code, end) if market == "listed"
                 else tpex_history(code, end))]
    if token:
        attempts.append(("FinMind TaiwanStockPrice",
                         lambda: finmind_history(code, end, token)))
    if use_yf:
        attempts.append(("yfinance", lambda: yf_history(code, market, end)))
    for source, fn in attempts:
        if source in _SOURCE_DOWN:
            continue
        try:
            hist = fn()
            closes = [c for _, c in hist]
            ma = {f"ma{n}": round(sum(closes[-n:]) / n, 2) if len(closes) >= n else None
                  for n in (5, 10, 20)}
            return {**ma, "ma_source": source, "history_days": len(closes),
                    "history_last_date": hist[-1][0].isoformat()}
        except Exception as e:  # noqa: BLE001
            # TPEx st43 端點整體掛掉時只記一次，後續直接走備援，避免 errors 爆量；
            # TWSE STOCK_DAY 單檔失敗不代表整體故障，仍逐檔記錄。
            if source == "TPEx st43":
                if source not in _SOURCE_DOWN:
                    col.error(f"history:{source}", e, attempted=end.isoformat())
                _SOURCE_DOWN.add(source)
            else:
                col.error(f"history:{code}:{source}", e, attempted=end.isoformat())
    return {"ma5": None, "ma10": None, "ma20": None, "ma_source": None,
            "history_days": 0, "history_last_date": None}


# ---------------------------------------------------------------- 盤中即時（TWSE MIS）
def _mis_price(x):
    """MIS z 常為 '-'（無最新成交價欄位）；改用 trade.z 最後成交，
    再退到買賣價中間價／最佳買價，並標示來源，不假裝成交價。"""
    z = num(x.get("z"))
    if z:
        return z, "last"
    tz = num((x.get("trade") or {}).get("z"))
    if tz:
        return tz, "last_trade"
    def first(s):
        for p in str(s or "").split("_"):
            v = num(p)
            if v:
                return v
        return None
    bid, ask = first(x.get("b")), first(x.get("a"))
    if bid and ask:
        return round((bid + ask) / 2, 2), "bid_ask_mid"
    if bid:
        return bid, "best_bid"
    if ask:
        return ask, "best_ask"
    return None, None


def mis_intraday(targets):
    """targets: [(code, market)]，market listed/otc；指數固定加 tse_t00。
    回傳 intraday dict。MIS 為證交所即時行情（約 5 秒延遲）。"""
    ex = ["tse_t00.tw"] + [
        f"{'otc' if m == 'otc' else 'tse'}_{c}.tw" for c, m in targets]
    url = ("https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch="
           + "|".join(ex) + f"&_={int(time.time() * 1000)}")
    j = fetch_json(url, timeout=20, retries=2)
    rows = j.get("msgArray") or []
    if not rows:
        raise ValueError("MIS 無即時行情")
    now = datetime.now(TAIPEI)
    today = now.date()
    def parse(x):
        last, src = _mis_price(x)
        prev = num(x.get("y"))
        chg = round(last - prev, 2) if last is not None and prev else None
        d = str(x.get("d") or "")
        return {"code": x.get("c"), "name": x.get("n"),
                "market": "otc" if x.get("ex") == "otc" else "listed",
                "date": f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else None,
                "time": x.get("t"), "open": num(x.get("o")),
                "high": num(x.get("h")), "low": num(x.get("l")),
                "last": last, "price_source": src, "prev_close": prev,
                "change": chg,
                "change_pct": round(chg / prev * 100, 2) if chg is not None and prev else None,
                "volume_lots": num(x.get("v"))}
    parsed = [parse(x) for x in rows]
    index = next((q for q in parsed if q["code"] == "t00"), None)
    quotes = [q for q in parsed if q["code"] != "t00"]
    mis_date = (index or {}).get("date") or (quotes[0]["date"] if quotes else None)
    mins = now.hour * 60 + now.minute
    if now.weekday() >= 5 or mis_date != today.isoformat():
        status = "closed"
    elif mins < 9 * 60:
        status = "preopen"
    elif mins <= 13 * 60 + 30:
        status = "intraday"
    else:
        status = "closed"
    return {"date": mis_date, "fetched_at": now.isoformat(timespec="seconds"),
            "market_status": status, "stale": mis_date != today.isoformat(),
            "source": "TWSE MIS 即時行情（約 5 秒延遲）",
            "index": index, "quotes": quotes}


# ---------------------------------------------------------------- 組裝
def with_flows(q, flows):
    f = flows.get(q["code"], {})
    return {**q,
            "foreign_lots": lots(f.get("foreign_shares")),
            "trust_lots": lots(f.get("trust_shares")),
            "dealer_lots": lots(f.get("dealer_shares"))}


def margin_block(totals, per, data_date, stale):
    common = {c: r for c, r in per.items() if is_common(c)}

    def top(key, reverse):
        rows = sorted((r for r in common.values() if r.get(key) is not None),
                      key=lambda r: r[key], reverse=reverse)[:5]
        code_of = {id(r): c for c, r in common.items()}
        return [{"code": code_of[id(r)], "name": r["name"], key: r[key],
                 "margin_balance_lots": r["margin_balance_lots"],
                 "short_balance_lots": r["short_balance_lots"]} for r in rows]

    return {"data_date": data_date, "stale": stale, "totals": totals,
            "margin_increase_top5": top("margin_change_lots", True),
            "margin_decrease_top5": top("margin_change_lots", False),
            "short_increase_top5": top("short_change_lots", True)}


def fetch_margin_with_fallback(fn, d: date, source: str, col: Collector):
    """融資融券晚間才公布：當日查不到往回找最多 3 天並標 stale。"""
    for back in range(4):
        day = d - timedelta(days=back)
        try:
            totals, per = fn(day)
            col.ok(source, day.isoformat(), stale=back > 0)
            return totals, per, day.isoformat(), back > 0
        except Exception as e:  # noqa: BLE001
            if back == 3:
                col.error(source, e, attempted=d.isoformat())
    return {}, {}, None, True


def build(requested: date, holdings, use_yf: bool, token: str | None,
          joint_ma_cap: int = JOINT_MA_CAP, use_intraday: bool = True):
    col = Collector()
    # 找最近交易日：以 TWSE MI_INDEX 有收盤行情為準，往回最多 7 天
    data_date, index, sectors, listed = None, None, [], {}
    for back in range(8):
        day = requested - timedelta(days=back)
        try:
            index, sectors, listed = twse_mi_index(day)
            data_date = day
            break
        except Exception as e:  # noqa: BLE001
            if back == 7:
                col.error("TWSE MI_INDEX", e, attempted=requested.isoformat())
    if data_date is None:
        return None, col
    if data_date != requested and requested.weekday() < 5:
        col.error("TWSE MI_INDEX fallback",
                  f"requested {requested} 無法取得，退回 {data_date}",
                  attempted=requested.isoformat(), last_ok=data_date.isoformat())
    col.ok("TWSE MI_INDEX", data_date.isoformat(), stale=data_date != requested)
    ds = data_date.isoformat()

    otc = {}
    try:
        otc = tpex_closes(data_date)
        col.ok("TPEx daily_close_quotes", ds)
    except Exception as e:  # noqa: BLE001
        col.error("TPEx daily_close_quotes", e, attempted=ds)
    quotes = {**listed, **otc}

    flows = {}
    for source, fn in (("TWSE T86", twse_t86), ("TPEx 3insti", tpex_flows)):
        try:
            flows.update(fn(data_date))
            col.ok(source, ds)
        except Exception as e:  # noqa: BLE001
            col.error(source, e, attempted=ds)

    inst_totals = {"listed": None, "otc_computed_lots": None}
    try:
        inst_totals["listed"] = twse_bfi82u(data_date)
        col.ok("TWSE BFI82U", ds)
    except Exception as e:  # noqa: BLE001
        col.error("TWSE BFI82U", e, attempted=ds)
    if otc and flows:
        inst_totals["otc_computed_lots"] = {
            k: lots(sum(flows[c][f"{k}_shares"] for c in otc if c in flows))
            for k in ("foreign", "trust", "dealer")}

    lm_tot, lm_per, lm_date, lm_stale = fetch_margin_with_fallback(
        twse_margin, data_date, "TWSE MI_MARGN", col)
    om_tot, om_per, om_date, om_stale = fetch_margin_with_fallback(
        tpex_margin, data_date, "TPEx margin_balance", col)
    margin_per = {**lm_per, **om_per}

    common = [q for q in quotes.values() if is_common(q["code"])
              and q["change_pct"] is not None]
    strongest = sorted((q for q in common if (q["volume_lots"] or 0) >= 1000),
                       key=lambda q: (q["change_pct"], q["turnover_twd"] or 0),
                       reverse=True)[:5]
    closing_strongest5 = [with_flows(q, flows) for q in strongest]

    joint = []
    for q in common:
        f = flows.get(q["code"])
        if f and f["foreign_shares"] > 0 and f["trust_shares"] > 0:
            f_amt, t_amt = f["foreign_shares"] * q["close"], f["trust_shares"] * q["close"]
            joint.append({**with_flows(q, flows),
                          "foreign_amount_twd": round(f_amt), "trust_amount_twd": round(t_amt),
                          "rank_amount_twd": round(min(f_amt, t_amt)),
                          "thin_volume": (q["volume_lots"] or 0) < 1000})
    joint.sort(key=lambda q: (q["rank_amount_twd"],
                              q["foreign_amount_twd"] + q["trust_amount_twd"],
                              q["volume_lots"] or 0), reverse=True)
    joint_candidate_count = len(joint)

    def enrich(q):
        ma = moving_averages(q["code"], q["market"], data_date, token, use_yf, col)
        above = {f"above_ma{n}": (q["close"] > ma[f"ma{n}"]) if ma[f"ma{n}"] else None
                 for n in (5, 10, 20)}
        return {**q, **ma, **above, "ma_computed": True, "ma_note": None}

    def enrich_skipped(q):
        return {**q, "ma5": None, "ma10": None, "ma20": None, "ma_source": None,
                "history_days": 0, "history_last_date": None,
                "above_ma5": None, "above_ma10": None, "above_ma20": None,
                "ma_computed": False,
                "ma_note": f"超出同買候選 MA 計算上限（{joint_ma_cap} 檔），未計算"}

    # MA 額度分配：先保證同買前 5 檔（joint_buy5 顯示需要），再給量>=1000 張者
    # （報告版篩選可能通過）依排名序，餘額再給其他候選。
    # 未計算的量>=1000 張者排名必低於已計算者；只要已計算通過 >=5 檔，
    # joint_buy_report5 即為完整正確結果，不受上限影響。
    # 持股若與候選重疊，_MA_CACHE 會讓後面 holdings 直接重用，不重抓。
    eligible = [q for q in joint if (q["volume_lots"] or 0) >= 1000]
    others = [q for q in joint if (q["volume_lots"] or 0) < 1000]
    ma_order = list({q["code"]: q for q in joint[:5] + eligible + others}.values())
    ma_targets = {q["code"] for q in ma_order[:joint_ma_cap]}
    # 候選 MA 逐檔抓歷史是主要耗時：4 線並行（官方端點可承受），順序不變。
    def enrich_maybe(q):
        return enrich(q) if q["code"] in ma_targets else enrich_skipped(q)
    with ThreadPoolExecutor(max_workers=4) as ex:
        joint_buy_candidates = list(ex.map(enrich_maybe, joint))
    joint_ma_computed_count = sum(1 for q in joint_buy_candidates if q["ma_computed"])
    joint_eligible_count = len(eligible)
    joint_eligible_computed = sum(
        1 for q in joint_buy_candidates
        if q["ma_computed"] and (q["volume_lots"] or 0) >= 1000)

    joint_buy5 = joint_buy_candidates[:5]

    # 報告版（22:50 報告規則）：同買 + 量>=1000 張 + 站上 MA5/10/20，
    # 依 min(外資金額, 投信金額) 排序取前 5；不足 5 檔就輸出較少，不湊數。
    report_pass = [q for q in joint_buy_candidates
                   if (q["volume_lots"] or 0) >= 1000
                   and q["above_ma5"] is True and q["above_ma10"] is True
                   and q["above_ma20"] is True]
    joint_buy_report5 = report_pass[:5]
    joint_buy_report_pass_count = len(report_pass)

    holdings_out = []
    for code in holdings:
        q = quotes.get(code)
        if q is None:
            col.error(f"holdings:{code}", "收盤行情查無此代號", attempted=ds)
            holdings_out.append({"code": code, "name": None, "market": None,
                                 "close": None, "note": "查無資料"})
            continue
        m = margin_per.get(code, {})
        holdings_out.append(enrich({**with_flows(q, flows),
                                    "margin_change_lots": m.get("margin_change_lots"),
                                    "margin_balance_lots": m.get("margin_balance_lots"),
                                    "short_change_lots": m.get("short_change_lots"),
                                    "short_balance_lots": m.get("short_balance_lots")}))

    us = None
    if use_yf:
        try:
            us = yf_us()
            col.ok("yfinance US", max(v["date"] for v in us.values()))
        except Exception as e:  # noqa: BLE001
            col.error("yfinance US", e, attempted=ds)

    intraday = None
    if use_intraday:
        targets, seen = [], {}
        def add_target(code, market, group):
            if not code:
                return
            if code not in seen:
                seen[code] = {"code": code, "market": market, "groups": []}
                targets.append(seen[code])
            if group not in seen[code]["groups"]:
                seen[code]["groups"].append(group)
        for h in holdings_out:
            add_target(h["code"], h.get("market") or ("otc" if h["code"] == "4991" else "listed"),
                       "holding")
        for q in joint_buy_report5:
            add_target(q["code"], q["market"], "joint_buy_report5")
        for q in closing_strongest5:
            add_target(q["code"], q["market"], "closing_strongest5")
        try:
            intraday = mis_intraday([(t["code"], t["market"]) for t in targets])
            groups = {t["code"]: t["groups"] for t in targets}
            for q in intraday["quotes"]:
                q["groups"] = groups.get(q["code"], [])
            col.ok("TWSE MIS intraday", intraday["date"], stale=intraday["stale"])
        except Exception as e:  # noqa: BLE001
            col.error("TWSE MIS intraday", e,
                      attempted=datetime.now(TAIPEI).date().isoformat())

    result = {
        "schema_version": 3,
        "intraday": intraday,
        "data_date": ds,
        "requested_date": requested.isoformat(),
        "fetched_at": datetime.now(TAIPEI).isoformat(timespec="seconds"),
        "timezone": "Asia/Taipei",
        "index": index,
        "official_sectors": {"strongest8": sectors[:8], "weakest3": sectors[-3:][::-1]},
        "institutional_totals": inst_totals,
        "closing_strongest5": closing_strongest5,
        "joint_buy5": joint_buy5,
        "joint_buy_candidates": joint_buy_candidates,
        "joint_buy_candidate_count": joint_candidate_count,
        "joint_buy_report5": joint_buy_report5,
        "joint_buy_report_pass_count": joint_buy_report_pass_count,
        "joint_buy_eligible_count": joint_eligible_count,
        "joint_buy_ma_cap": joint_ma_cap,
        "joint_buy_ma_computed_count": joint_ma_computed_count,
        "joint_buy_eligible_ma_computed_count": joint_eligible_computed,
        "margin": {"listed": margin_block(lm_tot, lm_per, lm_date, lm_stale),
                   "otc": margin_block(om_tot, om_per, om_date, om_stale)},
        "holdings": holdings_out,
        "us_market": us,
        "sources": col.sources,
        "errors": col.errors,
        "notes": ["金額單位：新台幣元；法人與融資融券單位：張（1 張 = 1000 股）。",
                  "closing_strongest5：上市+上櫃四碼普通股、量>=1000 張、漲跌幅排序、同幅以成交金額分高下。",
                  "joint_buy5：外資與投信同買，依 min(外資金額, 投信金額) 排序（金額=買超股數×收盤）。",
                  "joint_buy_candidates：全部同買候選（同排序）；MA 計算上限 "
                  f"{joint_ma_cap} 檔，優先量>=1000 張者，超出者 ma*=null 並附 ma_note。",
                  "joint_buy_report5：報告版篩選（同買+量>=1000 張+站上 MA5/10/20）前 5，"
                  "不足 5 檔不湊數；joint_buy_report_pass_count 為通過總檔數"
                  "（僅計已計算 MA 者）。",
                  "intraday：TWSE MIS 盤中即時行情（約 5 秒延遲），date 為行情日期，"
                  "與收盤 data_date 分開判讀；price_source 標示價格來源"
                  "（last/last_trade/bid_ask_mid/best_bid/best_ask）。",
                  "融資融券於交易日晚間公布；stale=true 表示該區塊為最近已公布日，非 data_date。",
                  "分析參考，非保證獲利。"],
    }
    return result, col


def main(argv=None):
    p = argparse.ArgumentParser(description="台股儀表板資料更新（TWSE/TPEx/FinMind/yfinance）")
    p.add_argument("--date", help="YYYY-MM-DD，預設今天；非交易日自動往回找最多 7 天")
    p.add_argument("--out", default="data.json")
    p.add_argument("--holdings", default=",".join(DEFAULT_HOLDINGS),
                   help="逗號分隔代號，預設 Lu 的 7 檔持股")
    p.add_argument("--no-intraday", action="store_true",
                   help="不抓 TWSE MIS 盤中即時行情（預設抓）")
    p.add_argument("--no-yfinance", action="store_true")
    p.add_argument("--no-finmind", action="store_true")
    p.add_argument("--joint-ma-cap", type=int, default=JOINT_MA_CAP,
                   help=f"同買候選 MA 計算上限檔數（預設 {JOINT_MA_CAP}，優先量>=1000 張者）")
    a = p.parse_args(argv)

    requested = date.fromisoformat(a.date) if a.date else datetime.now(TAIPEI).date()
    token = None if a.no_finmind else os.environ.get("FINMIND_TOKEN") or None
    result, col = build(requested, [c.strip() for c in a.holdings.split(",") if c.strip()],
                        use_yf=not a.no_yfinance, token=token,
                        joint_ma_cap=max(0, a.joint_ma_cap),
                        use_intraday=not a.no_intraday)
    if result is None:
        print("錯誤：所有來源皆無資料，未輸出。", file=sys.stderr)
        for e in col.errors:
            print(f"  {e['source']}: {e['error']}", file=sys.stderr)
        return 1
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(f"data_date={result['data_date']} fetched_at={result['fetched_at']} "
          f"errors={len(result['errors'])} -> {a.out}")
    print(f"joint candidates={result['joint_buy_candidate_count']} "
          f"ma_computed={result['joint_buy_ma_computed_count']}/{result['joint_buy_ma_cap']} "
          f"report_pass={result['joint_buy_report_pass_count']} "
          f"report5={[q['code'] for q in result['joint_buy_report5']]}")
    for e in result["errors"]:
        print(f"  [partial] {e['source']}: {e['error']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
