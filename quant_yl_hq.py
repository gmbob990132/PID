#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
量化模块 · 云铝股份 (000807.SZ) vs 中国宏桥 (01378.HK) 跨市场轮动与估值控仓策略

包含两套策略（共用 PB 阶梯止盈阀，严格零未来函数：T-1 收盘出信号 → T 日收盘成交）：
  1) 融合 E（去重版）：纯宽基 AH 引擎 (7只核心A+H蓝筹中位数 AH_10) + PB 阶梯止盈阀 (2.2半 / 2.8清 / 1.4满)
  2) 融合 C-阶梯（去重版）：双引擎 (50% 宽基 AH + 50% PB 相对估值轮动 C) + PB 阶梯止盈阀

数据口径：
  - A/H 行情（含 7 只蓝筹不复权收盘价 + 云铝前复权/不复权 + 宏桥不复权）：腾讯财经
  - 宏桥现金分红与拆合股：Yahoo Finance（港股通实扣 20% 现金股息税，折算人民币总收益）
  - 云铝 & 宏桥每日 PB：理杏仁（LIXINGER_TOKEN）
  - 每日 HKD/CNY 汇率：Frankfurter (ECB 官方汇率)
  - 官方恒生沪深港通 AH 股溢价指数 (HSAHP)：东方财富 100.HSAHP（仅页面对照参考）
  - 现金收益：年化 2.0%；摩擦成本：单边 0.2%（按 |ΔW_yl| + |ΔW_hq| 实扣）

用法：
  python3 quant_yl_hq.py --selftest
  python3 quant_yl_hq.py --backtest --export quant_api/yl_hq.json --summary-md /tmp/yl_hq.md
"""
import argparse
import gzip
import json
import math
import os
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

CN_TZ = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "data", "quant.db")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# 7 只核心 A+H 蓝筹篮子（用于计算宽基 AH 溢价中位数 AH_broad）
AH_BASKET = [
    ("工商银行", "sh601398", "hk01398"),
    ("招商银行", "sh600036", "hk03968"),
    ("中国平安", "sh601318", "hk02318"),
    ("中国石油", "sh601857", "hk00857"),
    ("中国神华", "sh601088", "hk01088"),
    ("紫金矿业", "sh601899", "hk02899"),
    ("中国铝业", "sh601600", "hk02600"),
]

CFG = {
    "id": "yl_hq",
    "name": "云铝股份 / 中国宏桥 跨市场轮动",
    "code_yl": "000807.SZ",
    "name_yl": "云铝股份",
    "code_hq": "01378.HK",
    "name_hq": "中国宏桥",
    "start_date": "2018-01-02",
    "fetch_start": "2017-10-01",
    # 模块 A：PB 阶梯止盈阀
    "pb_full": 1.40,
    "pb_half": 2.20,
    "pb_cash": 2.80,
    # 模块 B1：宽基 AH 引擎
    "ah_ma_window": 10,
    "ah_low": 120.0,
    "ah_mid": 128.0,
    "ah_high": 136.0,
    # 模块 B2：PB 相对估值引擎（轮动 C）
    "rpb_low": 1.30,
    "rpb_high": 2.40,
    # 可选控仓模块：宏桥税后股息率阶梯阀（%）
    "dy_hq_full": 6.00,
    "dy_hq_half": 3.50,
    "dy_hq_cash": 2.50,
    # 交易与收益参数
    "one_way_fee": 0.0020,     # 单边 0.2%，按 |ΔW_yl| + |ΔW_hq| 扣减
    "cash_annual_rate": 0.02,  # 现金年化 2.0%
    "hk_div_tax": 0.20,        # 港股通 20% 现金股息税
    "rf_annual": 0.02,         # 夏普无风险利率 2.0%
}


# ==================== 数据库 ====================
def init_db(db_path=DB_PATH):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS yl_hq_price (
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            close_raw REAL,
            close_qfq REAL,
            volume REAL,
            updated_at TEXT,
            PRIMARY KEY (symbol, trade_date)
        );
        CREATE TABLE IF NOT EXISTS yl_hq_pb (
            code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            pb REAL,
            updated_at TEXT,
            PRIMARY KEY (code, trade_date)
        );
        CREATE TABLE IF NOT EXISTS yl_hq_fx (
            pair TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            rate REAL,
            updated_at TEXT,
            PRIMARY KEY (pair, trade_date)
        );
        CREATE TABLE IF NOT EXISTS yl_hq_div (
            symbol TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            amount REAL,
            updated_at TEXT,
            PRIMARY KEY (symbol, ex_date)
        );
        CREATE TABLE IF NOT EXISTS yl_hq_index (
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            close REAL,
            updated_at TEXT,
            PRIMARY KEY (symbol, trade_date)
        );
        """
    )
    conn.commit()
    return conn


def _now():
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def upsert_prices(conn, symbol, df):
    now = _now()
    rows = [
        (
            symbol,
            str(r["trade_date"]),
            float(r["close_raw"]) if pd.notna(r.get("close_raw")) else None,
            float(r["close_qfq"]) if pd.notna(r.get("close_qfq")) else None,
            float(r["volume"]) if pd.notna(r.get("volume")) else None,
            now,
        )
        for _, r in df.iterrows()
    ]
    conn.executemany(
        """
        INSERT INTO yl_hq_price (symbol, trade_date, close_raw, close_qfq, volume, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, trade_date) DO UPDATE SET
            close_raw = COALESCE(excluded.close_raw, yl_hq_price.close_raw),
            close_qfq = COALESCE(excluded.close_qfq, yl_hq_price.close_qfq),
            volume = COALESCE(excluded.volume, yl_hq_price.volume),
            updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()


def upsert_pb(conn, code, df):
    now = _now()
    rows = [(code, str(r["trade_date"]), float(r["pb"]), now) for _, r in df.iterrows()]
    conn.executemany(
        """
        INSERT INTO yl_hq_pb (code, trade_date, pb, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(code, trade_date) DO UPDATE SET pb = excluded.pb, updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()


def upsert_fx(conn, pair, df):
    now = _now()
    rows = [(pair, str(r["trade_date"]), float(r["rate"]), now) for _, r in df.iterrows()]
    conn.executemany(
        """
        INSERT INTO yl_hq_fx (pair, trade_date, rate, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(pair, trade_date) DO UPDATE SET rate = excluded.rate, updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()


def upsert_div(conn, symbol, rows_div):
    now = _now()
    rows = [(symbol, d, float(a), now) for d, a in rows_div]
    conn.executemany(
        """
        INSERT INTO yl_hq_div (symbol, ex_date, amount, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(symbol, ex_date) DO UPDATE SET amount = excluded.amount, updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()


def upsert_index(conn, symbol, df):
    now = _now()
    rows = [(symbol, str(r["trade_date"]), float(r["close"]), now) for _, r in df.iterrows()]
    conn.executemany(
        """
        INSERT INTO yl_hq_index (symbol, trade_date, close, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(symbol, trade_date) DO UPDATE SET close = excluded.close, updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()


# ==================== 数据抓取 ====================
def fetch_tencent_kline(sym, start_date="2017-10-01", end_date=None, qfq=False):
    """分年拉取腾讯财经日线（支持 A 股 sh/sz 与港股 hk，qfq=False 为不复权，qfq=True 为前复权）。"""
    ed = end_date or datetime.now(CN_TZ).strftime("%Y-%m-%d")
    y0, y1 = int(start_date[:4]), int(ed[:4])
    rows = {}
    for y in range(y0, y1 + 1):
        sd_y = max(start_date, f"{y}-01-01")
        ed_y = min(ed, f"{y}-12-31")
        if sd_y > ed_y:
            continue
        if qfq:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{sd_y},{ed_y},640,qfq"
        else:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={sym},day,{sd_y},{ed_y},640"
        req = Request(url, headers={"User-Agent": UA})
        with urlopen(req, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        inner = (data.get("data") or {}).get(sym) or {}
        kline = (inner.get("qfqday") if qfq else inner.get("day")) or inner.get("day") or []
        for item in kline:
            if len(item) < 6:
                continue
            try:
                d_str = str(item[0])[:10]
                c_val = float(item[2])
                v_val = float(item[5])
                if c_val > 0:
                    rows[d_str] = (c_val, v_val)
            except (ValueError, TypeError):
                continue
        time.sleep(0.08)
    if not rows:
        raise RuntimeError(f"腾讯财经未返回 {sym} 日线数据")
    col = "close_qfq" if qfq else "close_raw"
    return pd.DataFrame(
        [{"trade_date": k, col: v[0], "volume": v[1]} for k, v in sorted(rows.items())]
    )


def fetch_lixinger_pb(market, bare_code, start_date="2017-10-01", end_date=None, token=None):
    """从理杏仁拉取 A 股 (market='cn') 或港股 (market='hk') 每日 PB。"""
    tok = token or os.environ.get("LIXINGER_TOKEN")
    if not tok:
        raise RuntimeError("未设置 LIXINGER_TOKEN")
    url = f"https://open.lixinger.com/api/{market}/company/fundamental/non_financial"
    headers = {"Content-Type": "application/json", "Accept-Encoding": "gzip", "User-Agent": UA}
    d_start = date.fromisoformat(start_date)
    d_end = date.fromisoformat(end_date) if end_date else datetime.now(CN_TZ).date()
    rows = {}
    cur = d_start
    while cur <= d_end:
        seg_end = min(d_end, date(cur.year + 8, 12, 31))
        body = {
            "token": tok,
            "stockCodes": [bare_code],
            "startDate": cur.isoformat(),
            "endDate": seg_end.isoformat(),
            "metricsList": ["pb"],
        }
        req = Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            res = json.loads(raw.decode("utf-8"))
        if res.get("code") != 1:
            raise RuntimeError(f"理杏仁返回错误 ({market}/{bare_code}): {res}")
        for item in res.get("data") or []:
            d_str = str(item.get("date", ""))[:10]
            pb = item.get("pb")
            if d_str and pb is not None and math.isfinite(float(pb)) and float(pb) > 0:
                rows[d_str] = float(pb)
        cur = seg_end + timedelta(days=1)
        time.sleep(0.15)
    if not rows:
        raise RuntimeError(f"理杏仁未返回 {market}/{bare_code} 的 PB 数据")
    return pd.DataFrame([{"trade_date": k, "pb": v} for k, v in sorted(rows.items())])


def fetch_fx_hkdcny(start_date="2017-10-01", end_date=None):
    """通过 Frankfurter (ECB 官方汇率) 拉取每日 HKD/CNY 汇率。"""
    ed = end_date or datetime.now(CN_TZ).strftime("%Y-%m-%d")
    url = f"https://api.frankfurter.app/{start_date}..{ed}?from=HKD&to=CNY"
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=25) as r:
        data = json.loads(r.read().decode("utf-8"))
    rates = data.get("rates") or {}
    rows = [{"trade_date": k, "rate": float(v["CNY"])} for k, v in sorted(rates.items()) if v and "CNY" in v]
    if not rows:
        raise RuntimeError("Frankfurter 未返回 HKD/CNY 汇率")
    return pd.DataFrame(rows)


# 中国宏桥 (01378.HK) 2018–2026 已确认历史现金分红除息日与每股派息（港币），作为离线/限流兜底种子
HONGQIAO_DIV_SEED = [
    ("2018-01-29", 0.47), ("2018-06-01", 0.20), ("2019-06-05", 0.24),
    ("2020-06-04", 0.34), ("2020-11-05", 0.15), ("2021-06-03", 0.50),
    ("2021-11-04", 0.45), ("2022-05-23", 0.60), ("2022-11-10", 0.41),
    ("2023-05-23", 0.10), ("2023-11-16", 0.34), ("2024-05-22", 0.29),
    ("2024-11-14", 0.59), ("2025-05-21", 1.02), ("2026-05-22", 1.65),
]


def fetch_cn_dividends_lixinger(bare_code="000807", start_date="2016-01-01", end_date=None, price_map=None, token=None):
    """从理杏仁拉取 A 股历史现金分红，统一换算为每股派息（元/股）。"""
    tok = token or os.environ.get("LIXINGER_TOKEN")
    if not tok:
        raise RuntimeError("未设置 LIXINGER_TOKEN")
    url = "https://open.lixinger.com/api/cn/company/dividend"
    headers = {"Content-Type": "application/json", "Accept-Encoding": "gzip", "User-Agent": UA}
    d_start = date.fromisoformat(start_date)
    d_end = date.fromisoformat(end_date) if end_date else datetime.now(CN_TZ).date()
    merged = {}
    cur = d_start
    while cur <= d_end:
        seg_end = min(d_end, date(cur.year + 8, 12, 31))
        body = {"token": tok, "stockCode": bare_code, "startDate": cur.isoformat(), "endDate": seg_end.isoformat()}
        req = Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urlopen(req, timeout=25) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            res = json.loads(raw.decode("utf-8"))
        if res.get("code") != 1:
            raise RuntimeError(f"理杏仁 A 股分红返回错误: {res}")
        for item in res.get("data") or []:
            d_raw = item.get("exDate") or item.get("exDividendDate") or item.get("date") or ""
            d_str = str(d_raw)[:10]
            amt = item.get("dividend")
            if amt is None:
                amt = item.get("cashDividend")
            if d_str and amt is not None:
                try:
                    v = float(amt)
                    if v > 0:
                        if price_map and price_map.get(d_str) and (v / price_map[d_str]) > 0.30:
                            v = v / 10.0
                        merged[d_str] = merged.get(d_str, 0.0) + v
                except (TypeError, ValueError):
                    pass
        cur = seg_end + timedelta(days=1)
        time.sleep(0.15)
    return sorted(merged.items())


def fetch_cn_dividends_em(bare_code="000807"):
    """东方财富 A 股历史分红备用源（每 10 股派现 ÷ 10）。"""
    url = (
        "https://datacenter.eastmoney.com/securities/api/data/v1/get"
        f"?reportName=RPT_SHAREBONUS_DET&columns=EX_DIVIDEND_DATE,PRETAX_BONUS_RMB"
        f"&filter=(SECURITY_CODE%3D%22{bare_code}%22)&pageNumber=1&pageSize=100"
    )
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    rows = ((data.get("result") or {}).get("data")) or []
    merged = {}
    for item in rows:
        d_raw = item.get("EX_DIVIDEND_DATE") or ""
        v = item.get("PRETAX_BONUS_RMB")
        if d_raw and v is not None:
            try:
                fv = float(v) / 10.0
                if fv > 0:
                    d_str = str(d_raw)[:10]
                    merged[d_str] = merged.get(d_str, 0.0) + fv
            except (TypeError, ValueError):
                pass
    return sorted(merged.items())


def fetch_hk_dividends_lixinger(bare_code="01378", start_date="2017-10-01", end_date=None, token=None):
    """从理杏仁拉取港股历史现金分红（不触发 Yahoo 429 限流）。"""
    tok = token or os.environ.get("LIXINGER_TOKEN")
    if not tok:
        raise RuntimeError("未设置 LIXINGER_TOKEN")
    url = "https://open.lixinger.com/api/hk/company/dividend"
    headers = {"Content-Type": "application/json", "Accept-Encoding": "gzip", "User-Agent": UA}
    ed = end_date or datetime.now(CN_TZ).strftime("%Y-%m-%d")
    body = {"token": tok, "stockCode": bare_code, "startDate": start_date, "endDate": ed}
    req = Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urlopen(req, timeout=25) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        res = json.loads(raw.decode("utf-8"))
    if res.get("code") != 1:
        raise RuntimeError(f"理杏仁分红接口返回错误: {res}")
    out = []
    for item in res.get("data") or []:
        d_raw = item.get("exDate") or item.get("exDividendDate") or item.get("date") or ""
        d_str = str(d_raw)[:10]
        amt = item.get("dividend")
        if amt is None:
            amt = item.get("cashDividend")
        if d_str and amt is not None:
            try:
                v = float(amt)
                if v > 0:
                    out.append((d_str, v))
            except (TypeError, ValueError):
                pass
    out.sort()
    return out


def fetch_hk_dividends_yahoo(yahoo_sym="1378.HK"):
    """通过 Yahoo Finance 拉取港股历史现金分红（备用源，兼容 query2/query1）。"""
    last_err = None
    for host in ("query2.finance.yahoo.com", "query1.finance.yahoo.com"):
        try:
            url = f"https://{host}/v8/finance/chart/{yahoo_sym}?period1=1483228800&period2=1900000000&interval=1d&events=div"
            req = Request(url, headers={"User-Agent": UA})
            with urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            res = (data.get("chart") or {}).get("result") or []
            if not res:
                raise RuntimeError(f"Yahoo Finance 未返回 {yahoo_sym} 分红数据")
            divs = ((res[0].get("events") or {}).get("dividends") or {})
            out = []
            for item in divs.values():
                ts = item.get("date")
                amt = item.get("amount")
                if ts is not None and amt is not None and float(amt) > 0:
                    d_str = datetime.fromtimestamp(int(ts), tz=CN_TZ).strftime("%Y-%m-%d")
                    out.append((d_str, float(amt)))
            out.sort()
            return out
        except Exception as e:
            last_err = e
    raise last_err


def fetch_hsahp_em(start_date="20171001"):
    """从东方财富拉取官方恒生沪深港通 AH 股溢价指数 (100.HSAHP)，仅页面对照参考。"""
    url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid=100.HSAHP&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0&beg={start_date}&end=20991231"
    )
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    kl = (data.get("data") or {}).get("klines") or []
    rows = []
    for line in kl:
        parts = line.split(",")
        if len(parts) >= 2:
            rows.append({"trade_date": parts[0], "close": float(parts[1])})
    return pd.DataFrame(rows)


def _latest_date(conn, table, col_key, key_val, date_col="trade_date"):
    row = conn.execute(f"SELECT MAX({date_col}) FROM {table} WHERE {col_key} = ?", (key_val,)).fetchone()
    return row[0] if row and row[0] else None


def sync_all(conn, full_refresh=False):
    """同步云铝/宏桥轮动所需全部数据到 data/quant.db。"""
    start_all = CFG["fetch_start"]

    # 1. 云铝股份（不复权用于乘法总收益，避免腾讯算术前复权早期失真）与中国宏桥（不复权）
    print("[行情] 拉取云铝股份 (sz000807) 不复权日线...")
    df_yl = fetch_tencent_kline("sz000807", start_date=start_all, qfq=False)
    upsert_prices(conn, "sz000807", df_yl)
    yl_price_map = dict(zip(df_yl["trade_date"], df_yl["close_raw"]))
    print(f"       入库 {len(df_yl)} 条 ({df_yl['trade_date'].iloc[0]} ~ {df_yl['trade_date'].iloc[-1]})")

    print("[分红] 拉取云铝股份 (000807.SZ) 历史现金分红...")
    yl_divs = []
    for nm_s, fn in [
        ("理杏仁", lambda: fetch_cn_dividends_lixinger("000807", start_date="2016-01-01", price_map=yl_price_map)),
        ("东财备用", lambda: fetch_cn_dividends_em("000807")),
    ]:
        try:
            yl_divs = fn()
            if yl_divs:
                upsert_div(conn, "sz000807", yl_divs)
                print(f"       [{nm_s}] 入库 {len(yl_divs)} 次分红（最新 {yl_divs[-1]}）")
                break
        except Exception as e:
            print(f"       [{nm_s}] 失败：{type(e).__name__}: {e}")

    print("[行情] 拉取中国宏桥 (hk01378) 不复权日线...")
    df_hq = fetch_tencent_kline("hk01378", start_date=start_all, qfq=False)
    upsert_prices(conn, "hk01378", df_hq)
    print(f"       入库 {len(df_hq)} 条 ({df_hq['trade_date'].iloc[0]} ~ {df_hq['trade_date'].iloc[-1]})")

    # 2. 宏桥现金分红（先写入已确认种子，再尝试理杏仁 → Yahoo 增量更新，绝不因限流中断）
    upsert_div(conn, "hk01378", HONGQIAO_DIV_SEED)
    print("[分红] 拉取中国宏桥 (01378.HK) 历史现金分红...")
    div_ok = False
    for name_src, fn in [
        ("理杏仁", lambda: fetch_hk_dividends_lixinger("01378", start_date="2016-01-01")),
        ("Yahoo", lambda: fetch_hk_dividends_yahoo("1378.HK")),
    ]:
        try:
            divs = fn()
            if divs:
                upsert_div(conn, "hk01378", divs)
                print(f"       [{name_src}] 入库 {len(divs)} 次分红（最新 {divs[-1]}）")
                div_ok = True
                break
        except Exception as e:
            print(f"       [{name_src}] 分红拉取失败：{type(e).__name__}: {e}")
    if not div_ok:
        print(f"       [兜底] 使用已确认历史分红种子（共 {len(HONGQIAO_DIV_SEED)} 次，最新 {HONGQIAO_DIV_SEED[-1]}）")

    # 3. 7 只核心 A+H 蓝筹不复权日线（已有历史时仅补近 60 天）
    print("[蓝筹] 拉取 7 只核心 A+H 蓝筹不复权收盘价...")
    for nm, sym_a, sym_h in AH_BASKET:
        for sym in (sym_a, sym_h):
            sd = start_all
            if not full_refresh:
                ld = _latest_date(conn, "yl_hq_price", "symbol", sym)
                if ld:
                    sd = (date.fromisoformat(ld) - timedelta(days=60)).isoformat()
            df_b = fetch_tencent_kline(sym, start_date=sd, qfq=False)
            upsert_prices(conn, sym, df_b)
    print("       7 只蓝筹（14 条序列）更新完成")

    # 4. HKD/CNY 汇率
    sd_fx = start_all
    if not full_refresh:
        ld_fx = _latest_date(conn, "yl_hq_fx", "pair", "HKDCNY")
        if ld_fx:
            sd_fx = (date.fromisoformat(ld_fx) - timedelta(days=60)).isoformat()
    print(f"[汇率] 拉取 HKD/CNY 汇率（起点 {sd_fx}）...")
    df_fx = fetch_fx_hkdcny(start_date=sd_fx)
    upsert_fx(conn, "HKDCNY", df_fx)
    print(f"       入库 {len(df_fx)} 条 ({df_fx['trade_date'].iloc[0]} ~ {df_fx['trade_date'].iloc[-1]})")

    # 5. 理杏仁 PB（云铝 + 宏桥）
    for market, code_db, bare, nm in [
        ("cn", "000807.SZ", "000807", "云铝股份"),
        ("hk", "01378.HK", "01378", "中国宏桥"),
    ]:
        sd_pb = start_all
        if not full_refresh:
            ld_pb = _latest_date(conn, "yl_hq_pb", "code", code_db)
            if ld_pb:
                sd_pb = (date.fromisoformat(ld_pb) - timedelta(days=45)).isoformat()
        print(f"[PB]   理杏仁拉取 {nm} ({code_db}) 每日 PB（起点 {sd_pb}）...")
        df_pb = fetch_lixinger_pb(market, bare, start_date=sd_pb)
        upsert_pb(conn, code_db, df_pb)
        print(f"       入库 {len(df_pb)} 条 ({df_pb['trade_date'].iloc[0]} ~ {df_pb['trade_date'].iloc[-1]})")

    # 6. 官方 HSAHP（对照参考，失败不阻断主流程）
    try:
        print("[参考] 东方财富拉取官方恒生 AH 溢价指数 (HSAHP)...")
        df_hs = fetch_hsahp_em(start_date=start_all.replace("-", ""))
        if not df_hs.empty:
            upsert_index(conn, "HSAHP", df_hs)
            print(f"       入库 {len(df_hs)} 条 ({df_hs['trade_date'].iloc[0]} ~ {df_hs['trade_date'].iloc[-1]})")
    except Exception as e:
        print(f"       [警告] 官方 HSAHP 拉取失败（不影响主策略）：{e}")


# ==================== 数据组装（对齐共同交易日 + 扣20%股息税总收益） ====================
def build_dataset_from_db(conn, cfg=None):
    cfg = {**CFG, **(cfg or {})}
    p_yl = pd.read_sql_query(
        "SELECT trade_date, COALESCE(close_raw, close_qfq) AS close_yl, volume AS vol_yl FROM yl_hq_price WHERE symbol='sz000807' ORDER BY trade_date",
        conn,
    )
    divs_yl = pd.read_sql_query(
        "SELECT ex_date, amount FROM yl_hq_div WHERE symbol='sz000807' ORDER BY ex_date",
        conn,
    )
    p_hq = pd.read_sql_query(
        "SELECT trade_date, close_raw AS close_hq, volume AS vol_hq FROM yl_hq_price WHERE symbol='hk01378' ORDER BY trade_date",
        conn,
    )
    pb_yl = pd.read_sql_query(
        "SELECT trade_date, pb AS pb_yl FROM yl_hq_pb WHERE code='000807.SZ' ORDER BY trade_date",
        conn,
    )
    pb_hq = pd.read_sql_query(
        "SELECT trade_date, pb AS pb_hq FROM yl_hq_pb WHERE code='01378.HK' ORDER BY trade_date",
        conn,
    )
    fx = pd.read_sql_query(
        "SELECT trade_date, rate AS fx FROM yl_hq_fx WHERE pair='HKDCNY' ORDER BY trade_date",
        conn,
    )
    divs = pd.read_sql_query(
        "SELECT ex_date, amount FROM yl_hq_div WHERE symbol='hk01378' ORDER BY ex_date",
        conn,
    )
    hsahp = pd.read_sql_query(
        "SELECT trade_date, close AS hsahp FROM yl_hq_index WHERE symbol='HSAHP' ORDER BY trade_date",
        conn,
    )

    # 共同交易日骨架（云铝 & 宏桥均有收盘价、成交量 > 0、有 PB）
    df = (
        p_yl.merge(p_hq, on="trade_date", how="inner")
        .merge(pb_yl, on="trade_date", how="inner")
        .merge(pb_hq, on="trade_date", how="inner")
    )
    df = df[
        (df["close_yl"] > 0)
        & (df["close_hq"] > 0)
        & (df["vol_yl"] > 0)
        & (df["vol_hq"] > 0)
        & (df["pb_yl"] > 0)
        & (df["pb_hq"] > 0)
    ].sort_values("trade_date").drop_duplicates("trade_date").reset_index(drop=True)

    # 汇率按日历前向填充（覆盖欧洲节假日）
    all_dates = pd.DataFrame({"trade_date": sorted(set(df["trade_date"]).union(set(fx["trade_date"])))})
    fx_full = all_dates.merge(fx, on="trade_date", how="left")
    fx_full["fx"] = fx_full["fx"].ffill().bfill()
    df = df.merge(fx_full, on="trade_date", how="left")

    # 官方 HSAHP 对照（允许缺失）
    if not hsahp.empty:
        df = df.merge(hsahp, on="trade_date", how="left")
    else:
        df["hsahp"] = np.nan

    # 7 只核心蓝筹宽基 AH_broad（当日中位数）
    ah_cols = []
    for idx, (_, sym_a, sym_h) in enumerate(AH_BASKET):
        pa = pd.read_sql_query(
            "SELECT trade_date, close_raw AS ca FROM yl_hq_price WHERE symbol=?", conn, params=(sym_a,)
        )
        ph = pd.read_sql_query(
            "SELECT trade_date, close_raw AS ch FROM yl_hq_price WHERE symbol=?", conn, params=(sym_h,)
        )
        m = df[["trade_date", "fx"]].merge(pa, on="trade_date", how="left").merge(ph, on="trade_date", how="left")
        col = f"ah_{idx}"
        df[col] = np.where((m["ca"] > 0) & (m["ch"] > 0) & (m["fx"] > 0), m["ca"] / (m["ch"] * m["fx"]) * 100.0, np.nan)
        ah_cols.append(col)

    df["ah_valid_cnt"] = df[ah_cols].notna().sum(axis=1)
    df["ah_broad"] = df[ah_cols].median(axis=1)
    df = df[df["ah_valid_cnt"] >= 5].drop(columns=ah_cols + ["ah_valid_cnt"]).reset_index(drop=True)

    # 10 日简单移动平均 AH_10、avg_PB、R_pb、以及宏桥税后连续口径股息率 DY_hq_10
    df["ah_10"] = df["ah_broad"].rolling(cfg["ah_ma_window"], min_periods=cfg["ah_ma_window"]).mean()
    df["avg_pb"] = 0.5 * (df["pb_yl"] + df["pb_hq"])
    df["r_pb"] = df["pb_yl"] / df["pb_hq"]

    # 宏桥过去 365 自然日已除息现金分红总和 DPS_365（带防除息空窗：若为 0 则沿用前一个非零值）
    div_parsed = [(date.fromisoformat(str(r["ex_date"])), float(r["amount"])) for _, r in divs.iterrows() if float(r["amount"]) > 0]
    dps_hq_list = []
    last_nz = 0.0
    for td_s in df["trade_date"].tolist():
        td = date.fromisoformat(td_s)
        cut = td - timedelta(days=365)
        s_div = sum(a for ex_d, a in div_parsed if cut < ex_d <= td)
        if s_div <= 0.0 and last_nz > 0.0:
            s_div = last_nz
        elif s_div > 0.0:
            last_nz = s_div
        dps_hq_list.append(s_div)
    df["dps_hq"] = dps_hq_list
    df["dy_hq"] = (df["dps_hq"] * (1.0 - cfg["hk_div_tax"])) / df["close_hq"] * 100.0
    df["dy_hq_10"] = df["dy_hq"].rolling(cfg["ah_ma_window"], min_periods=cfg["ah_ma_window"]).mean()

    # 构造中国宏桥扣除 20% 港股通红利税后的人民币总收益净值指数 tr_hq_cny
    div_map = {}
    for _, r in divs.iterrows():
        div_map[str(r["ex_date"])] = div_map.get(str(r["ex_date"]), 0.0) + float(r["amount"])

    # 将非共同交易日的除息日顺延映射到其后的首个共同交易日
    trade_dates = df["trade_date"].tolist()
    mapped_div = {}
    for ex_d, amt in sorted(div_map.items()):
        # 找到 >= ex_d 的第一个共同交易日
        idx = np.searchsorted(trade_dates, ex_d)
        if 0 < idx < len(trade_dates):
            td = trade_dates[idx]
            mapped_div[td] = mapped_div.get(td, 0.0) + amt

    tr_hq = [1.0]
    net_factor = 1.0 - cfg["hk_div_tax"]
    closes_hq = df["close_hq"].values
    fxs = df["fx"].values
    for i in range(1, len(df)):
        div_net = mapped_div.get(trade_dates[i], 0.0) * net_factor
        ret_hkd = (closes_hq[i] + div_net) / closes_hq[i - 1]
        ret_cny = ret_hkd * (fxs[i] / fxs[i - 1])
        tr_hq.append(tr_hq[-1] * ret_cny)
    df["tr_hq_cny"] = tr_hq

    # 构造云铝股份乘法总收益净值指数 tr_yl_cny（不复权收盘价 + 现金分红再投，彻底消除腾讯算术前复权失真）
    mapped_div_yl = {}
    for _, r in divs_yl.iterrows():
        ex_d = str(r["ex_date"])
        idx = np.searchsorted(trade_dates, ex_d)
        if 0 < idx < len(trade_dates):
            td = trade_dates[idx]
            mapped_div_yl[td] = mapped_div_yl.get(td, 0.0) + float(r["amount"])
    tr_yl = [1.0]
    closes_yl = df["close_yl"].values
    for i in range(1, len(df)):
        ret_yl = (closes_yl[i] + mapped_div_yl.get(trade_dates[i], 0.0)) / closes_yl[i - 1]
        tr_yl.append(tr_yl[-1] * ret_yl)
    df["tr_yl_cny"] = tr_yl

    return df


# ==================== 核心状态机与回测 ====================
def _init_valve(avg_pb, cfg):
    if avg_pb >= cfg["pb_cash"]:
        return "CASH", 0.0
    if avg_pb >= cfg["pb_half"]:
        return "HALF", 0.5
    return "FULL", 1.0


def _step_valve(state, avg_pb, cfg):
    if avg_pb <= cfg["pb_full"]:
        return "FULL", 1.0
    if avg_pb >= cfg["pb_cash"]:
        return "CASH", 0.0
    if state == "FULL" and avg_pb >= cfg["pb_half"]:
        return "HALF", 0.5
    if state == "HALF":
        return "HALF", 0.5
    if state == "CASH":
        return "CASH", 0.0
    return "FULL", 1.0


def _step_valve_dy(state, dy_hq_10, cfg):
    """宏桥税后股息率阶梯阀：>=6.0% FULL / <=2.5% CASH / FULL且<=3.5% HALF / CASH<6.0%保持CASH。"""
    if dy_hq_10 >= cfg["dy_hq_full"]:
        return "FULL", 1.0
    if dy_hq_10 <= cfg["dy_hq_cash"]:
        return "CASH", 0.0
    if state == "FULL" and dy_hq_10 <= cfg["dy_hq_half"]:
        return "HALF", 0.5
    if state == "HALF":
        return "HALF", 0.5
    if state == "CASH":
        return "CASH", 0.0
    return "FULL", 1.0


def _step_w_ah(w_ah, ah_10, prev_e, new_e, cfg):
    # 特殊去重规则：从空仓 (CASH, 0%) 重进 (FULL, >0%) 时，忽略旧记忆，按 128 中枢直选
    if prev_e == 0.0 and new_e > 0.0:
        return 0.0 if ah_10 >= cfg["ah_mid"] else 1.0
    # 常规迟滞切换
    if w_ah == 0.0 and ah_10 <= cfg["ah_low"]:
        return 1.0
    if w_ah == 1.0 and ah_10 >= cfg["ah_high"]:
        return 0.0
    return w_ah


def _step_w_pb(w_pb, r_pb, cfg):
    if w_pb == 0.0 and r_pb <= cfg["rpb_low"]:
        return 1.0
    if w_pb == 1.0 and r_pb >= cfg["rpb_high"]:
        return 0.0
    return w_pb


def _compose_weights(mode, w_ah, w_pb, e_total):
    w_yl_base = (0.5 * w_ah + 0.5 * w_pb) if mode == "fusion_c" else w_ah
    w_yl = round(w_yl_base * e_total, 6)
    w_hq = round((1.0 - w_yl_base) * e_total, 6)
    w_cash = round(1.0 - e_total, 6)
    return (w_yl, w_hq, w_cash)


def _pos_label(w):
    yl, hq, ca = int(round(w[0] * 100)), int(round(w[1] * 100)), int(round(w[2] * 100))
    parts = []
    if yl > 0:
        parts.append(f"云铝{yl}%")
    if hq > 0:
        parts.append(f"宏桥{hq}%")
    if ca > 0:
        parts.append(f"现金{ca}%")
    return " / ".join(parts) if parts else "现金100%"


def run_strategy(df_all, mode="fusion_e", cfg=None):
    """
    运行单个策略回测：
      mode = 'fusion_e'（融合 E 去重版）或 'fusion_c'（融合 C-阶梯去重版）
    严格 T-1 日收盘出信号 → T 日收盘执行（零未来函数）。
    """
    cfg = {**CFG, **(cfg or {})}
    bt = df_all[(df_all["trade_date"] >= cfg["start_date"]) & df_all["ah_10"].notna()].copy().reset_index(drop=True)
    if len(bt) < 2:
        raise RuntimeError("共同交易日数据不足")

    # 建仓日（i=0）按当日初始状态落位（宏桥股息阀初始状态按文档固定为 FULL）
    if mode == "fusion_dy":
        valve, e_total = "FULL", 1.0
    else:
        valve, e_total = _init_valve(float(bt.loc[0, "avg_pb"]), cfg)
    w_ah = 0.0
    w_pb = 0.0
    target_w = _compose_weights(mode, w_ah, w_pb, e_total)
    last_target_w = target_w

    # 组合资产价值（初始 1.0，分别跟踪云铝/宏桥/现金市值，允许自然漂移）
    val_yl, val_hq, val_cash = target_w
    nav_list = [1.0]
    w_yl_hist = [target_w[0]]
    w_hq_hist = [target_w[1]]
    w_cash_hist = [target_w[2]]
    valve_hist = [valve]
    trades = []

    tr_yl = bt["tr_yl_cny"].values
    tr_hq = bt["tr_hq_cny"].values
    dates = bt["trade_date"].tolist()
    prev_d = date.fromisoformat(dates[0])

    for i in range(1, len(bt)):
        cur_d = date.fromisoformat(dates[i])
        cal_days = max((cur_d - prev_d).days, 1)
        prev_d = cur_d

        # 1) 当日收盘前资产随市场自然涨跌 + 现金按年化 2.0% 计息
        val_yl *= tr_yl[i] / tr_yl[i - 1]
        val_hq *= tr_hq[i] / tr_hq[i - 1]
        val_cash *= (1.0 + cfg["cash_annual_rate"]) ** (cal_days / 365.25)
        nav_before = val_yl + val_hq + val_cash

        # 2) 用 T-1 日收盘指标更新状态机（严格零未来函数）
        prev_avg_pb = float(bt.loc[i - 1, "avg_pb"])
        prev_ah10 = float(bt.loc[i - 1, "ah_10"])
        prev_rpb = float(bt.loc[i - 1, "r_pb"])
        prev_dy10 = float(bt.loc[i - 1, "dy_hq_10"]) if "dy_hq_10" in bt.columns and pd.notna(bt.loc[i - 1, "dy_hq_10"]) else 0.0

        prev_e = e_total
        prev_valve = valve
        if mode == "fusion_dy":
            valve, e_total = _step_valve_dy(valve, prev_dy10, cfg)
        else:
            valve, e_total = _step_valve(valve, prev_avg_pb, cfg)
        w_ah = _step_w_ah(w_ah, prev_ah10, prev_e, e_total, cfg)
        w_pb = _step_w_pb(w_pb, prev_rpb, cfg)
        new_target_w = _compose_weights(mode, w_ah, w_pb, e_total)

        # 3) 防抖：仅当目标权重相对前一次调仓目标权重变动 > 1% 时才执行调仓
        need_rebal = max(abs(new_target_w[k] - last_target_w[k]) for k in range(3)) > 0.01
        if need_rebal:
            cur_w_yl = val_yl / nav_before if nav_before > 0 else 0.0
            cur_w_hq = val_hq / nav_before if nav_before > 0 else 0.0
            # 单边摩擦成本 0.2%，按实际股票成交换手率 |ΔW_yl| + |ΔW_hq| 扣减
            stock_turnover = abs(new_target_w[0] - cur_w_yl) + abs(new_target_w[1] - cur_w_hq)
            fee_rate = cfg["one_way_fee"] * stock_turnover
            nav_after = nav_before * (1.0 - fee_rate)
            val_yl = nav_after * new_target_w[0]
            val_hq = nav_after * new_target_w[1]
            val_cash = nav_after * new_target_w[2]

            trades.append(
                {
                    "trade_no": len(trades) + 1,
                    "signal_date": dates[i - 1],
                    "exec_date": dates[i],
                    "from_pos": _pos_label(last_target_w),
                    "to_pos": _pos_label(new_target_w),
                    "valve": f"{prev_valve}→{valve}" if prev_valve != valve else valve,
                    "signal_ah10": round(prev_ah10, 2),
                    "signal_rpb": round(prev_rpb, 3),
                    "signal_avg_pb": round(prev_avg_pb, 3),
                    "signal_dy10": round(prev_dy10, 2),
                    "turnover": round(stock_turnover, 4),
                    "fee_pct": round(fee_rate * 100.0, 3),
                    "nav_after": round(nav_after, 4),
                }
            )
            last_target_w = new_target_w
        else:
            nav_after = nav_before

        nav_list.append(nav_after)
        w_yl_hist.append(last_target_w[0])
        w_hq_hist.append(last_target_w[1])
        w_cash_hist.append(last_target_w[2])
        valve_hist.append(valve)

    # 4) 基于最新一日 (T 日) 收盘指标，预演下一共同交易日 (T+1) 的状态与操作提示
    last_row = bt.iloc[-1]
    lat_avg_pb = float(last_row["avg_pb"])
    lat_ah10 = float(last_row["ah_10"])
    lat_rpb = float(last_row["r_pb"])
    lat_dy10 = float(last_row["dy_hq_10"]) if "dy_hq_10" in bt.columns and pd.notna(last_row["dy_hq_10"]) else 0.0

    if mode == "fusion_dy":
        next_valve, next_e = _step_valve_dy(valve, lat_dy10, cfg)
    else:
        next_valve, next_e = _step_valve(valve, lat_avg_pb, cfg)
    next_w_ah = _step_w_ah(w_ah, lat_ah10, e_total, next_e, cfg)
    next_w_pb = _step_w_pb(w_pb, lat_rpb, cfg)
    next_target_w = _compose_weights(mode, next_w_ah, next_w_pb, next_e)
    will_rebal_tomorrow = max(abs(next_target_w[k] - last_target_w[k]) for k in range(3)) > 0.01

    stats = _calc_stats(nav_list, bt["trade_date"], rf=cfg["rf_annual"])
    stats["trade_count"] = len(trades)

    mode_names = {
        "fusion_e": "融合 E（纯宽基AH + PB阶梯）",
        "fusion_c": "融合 C-阶梯（双引擎 + PB阶梯）",
        "fusion_dy": "宏桥股息阀（纯宽基AH + 宏桥税后股息率）",
    }
    return {
        "mode": mode,
        "name": mode_names[mode],
        "stats": stats,
        "nav": nav_list,
        "trades": trades,
        "state": {
            "valve": valve,
            "e_total": e_total,
            "w_ah": w_ah,
            "w_pb": w_pb,
            "current_weights": list(last_target_w),
            "current_pos": _pos_label(last_target_w),
            "will_rebal_tomorrow": will_rebal_tomorrow,
            "next_valve": next_valve,
            "next_weights": list(next_target_w),
            "next_pos": _pos_label(next_target_w),
        },
        "bt": bt,
    }


def _calc_stats(nav_series, dates, rf=0.02):
    nav = np.asarray(nav_series, dtype=float)
    rets = pd.Series(nav).pct_change().dropna()
    total_ret = float(nav[-1] / nav[0] - 1.0)
    d0 = date.fromisoformat(str(dates.iloc[0]))
    d1 = date.fromisoformat(str(dates.iloc[-1]))
    cal_years = max((d1 - d0).days / 365.25, 1e-6)
    cagr = float((nav[-1] / nav[0]) ** (1.0 / cal_years) - 1.0)
    ann_vol = float(rets.std(ddof=1) * math.sqrt(252.0)) if len(rets) > 1 else 0.0
    # 超额收益夏普（Rf = 2%）
    rf_daily = (1.0 + rf) ** (1.0 / 252.0) - 1.0
    excess_mean = float((rets - rf_daily).mean() * 252.0) if len(rets) > 1 else 0.0
    sharpe_rf = float(excess_mean / ann_vol) if ann_vol > 0 else 0.0
    sharpe_cagr_rf = float((cagr - rf) / ann_vol) if ann_vol > 0 else 0.0
    peak = np.maximum.accumulate(nav)
    dd = nav / peak - 1.0
    max_dd = float(dd.min())
    return {
        "end_nav": float(nav[-1]),
        "total_ret": total_ret,
        "cagr": cagr,
        "ann_vol": ann_vol,
        "sharpe_rf": sharpe_rf,
        "sharpe_cagr_rf": sharpe_cagr_rf,
        "max_dd": max_dd,
        "dd_series": [round(float(x), 4) for x in dd],
    }


def run_both(df_all, cfg=None):
    cfg = {**CFG, **(cfg or {})}
    res_e = run_strategy(df_all, mode="fusion_e", cfg=cfg)
    res_c = run_strategy(df_all, mode="fusion_c", cfg=cfg)
    res_dy = run_strategy(df_all, mode="fusion_dy", cfg=cfg)
    bt = res_e["bt"]
    nav_yl = (bt["tr_yl_cny"] / bt["tr_yl_cny"].iloc[0]).tolist()
    nav_hq = (bt["tr_hq_cny"] / bt["tr_hq_cny"].iloc[0]).tolist()
    bench_yl = _calc_stats(nav_yl, bt["trade_date"], rf=cfg["rf_annual"])
    bench_hq = _calc_stats(nav_hq, bt["trade_date"], rf=cfg["rf_annual"])

    lat = bt.iloc[-1]
    latest = {
        "trade_date": str(lat["trade_date"]),
        "close_yl": round(float(lat["close_yl"]), 3),
        "close_hq": round(float(lat["close_hq"]), 3),
        "fx": round(float(lat["fx"]), 4),
        "pb_yl": round(float(lat["pb_yl"]), 4),
        "pb_hq": round(float(lat["pb_hq"]), 4),
        "avg_pb": round(float(lat["avg_pb"]), 4),
        "r_pb": round(float(lat["r_pb"]), 4),
        "ah_broad": round(float(lat["ah_broad"]), 2),
        "ah_10": round(float(lat["ah_10"]), 2),
        "hsahp": round(float(lat["hsahp"]), 2) if pd.notna(lat["hsahp"]) else None,
        "dps_hq": round(float(lat["dps_hq"]), 4) if "dps_hq" in bt.columns and pd.notna(lat["dps_hq"]) else None,
        "dy_hq": round(float(lat["dy_hq"]), 2) if "dy_hq" in bt.columns and pd.notna(lat["dy_hq"]) else None,
        "dy_hq_10": round(float(lat["dy_hq_10"]), 2) if "dy_hq_10" in bt.columns and pd.notna(lat["dy_hq_10"]) else None,
    }
    return {
        "cfg": cfg,
        "start_date": str(bt["trade_date"].iloc[0]),
        "end_date": str(bt["trade_date"].iloc[-1]),
        "trading_days": int(len(bt)),
        "latest": latest,
        "fusion_e": res_e,
        "fusion_c": res_c,
        "fusion_dy": res_dy,
        "bench_yl": bench_yl,
        "bench_hq": bench_hq,
        "nav_yl": nav_yl,
        "nav_hq": nav_hq,
        "bt": bt,
    }


def _strip_dd(st):
    return {k: v for k, v in st.items() if k != "dd_series"}


def print_report(bundle):
    cfg = bundle["cfg"]
    lat = bundle["latest"]
    fe, fc, fdy = bundle["fusion_e"], bundle["fusion_c"], bundle["fusion_dy"]
    print("\n" + "=" * 82)
    print(f"策略回测报告：{cfg['name']}（人民币总收益，宏桥实扣 20% 红利税，现金 2%）")
    print(f"回测区间：{bundle['start_date']} ~ {bundle['end_date']}（共 {bundle['trading_days']} 个共同交易日）")
    print("-" * 82)
    print(f"{'策略/基准':<24} {'期末净值':>8} {'累计收益':>10} {'年化收益':>9} {'年化波动':>9} {'夏普(Rf2%)':>10} {'最大回撤':>9} {'调仓':>5}")
    for nm, st in [
        ("融合 E（纯宽基AH+PB阶梯）", fe["stats"]),
        ("融合 C-阶梯（双引擎+阶梯）", fc["stats"]),
        ("宏桥股息阀（AH+税后股息）", fdy["stats"]),
        ("单持云铝股份", bundle["bench_yl"]),
        ("单持中国宏桥(税后CNY)", bundle["bench_hq"]),
    ]:
        tc = f"{st['trade_count']}笔" if "trade_count" in st else "-"
        print(
            f"{nm:<22} {st['end_nav']:>8.3f} {st['total_ret']*100:>9.1f}% "
            f"{st['cagr']*100:>8.2f}% {st['ann_vol']*100:>8.2f}% "
            f"{st['sharpe_rf']:>10.3f} {st['max_dd']*100:>8.1f}% {tc:>5}"
        )
    print("-" * 82)
    dy_s = f" | DY_hq_10={lat['dy_hq_10']:.2f}%" if lat.get("dy_hq_10") is not None else ""
    print(
        f"最新指标 ({lat['trade_date']})：AH_10={lat['ah_10']:.2f} (当日AH_broad={lat['ah_broad']:.2f}"
        + (f", 官方HSAHP={lat['hsahp']:.2f}" if lat["hsahp"] is not None else "")
        + f") | avg_PB={lat['avg_pb']:.3f} | R_pb={lat['r_pb']:.3f}{dy_s}"
    )
    for tag, r in [("融合 E", fe), ("融合 C-阶梯", fc), ("宏桥股息阀", fdy)]:
        st = r["state"]
        nxt = f" → 明日调仓至 {st['next_pos']}" if st["will_rebal_tomorrow"] else "（明日维持不变）"
        print(f"  {tag:<10} 当前：{st['current_pos']} [阀={st['valve']}]{nxt}")
    print("=" * 82 + "\n")


def export_json(bundle, out_path):
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    bt = bundle["bt"]
    fe, fc, fdy = bundle["fusion_e"], bundle["fusion_c"], bundle["fusion_dy"]
    payload = {
        "updated_at": _now(),
        "cfg": bundle["cfg"],
        "start_date": bundle["start_date"],
        "end_date": bundle["end_date"],
        "trading_days": bundle["trading_days"],
        "latest": bundle["latest"],
        "strategies": {
            "fusion_e": {
                "name": fe["name"],
                "stats": _strip_dd(fe["stats"]),
                "state": fe["state"],
                "trades": fe["trades"],
            },
            "fusion_c": {
                "name": fc["name"],
                "stats": _strip_dd(fc["stats"]),
                "state": fc["state"],
                "trades": fc["trades"],
            },
            "fusion_dy": {
                "name": fdy["name"],
                "stats": _strip_dd(fdy["stats"]),
                "state": fdy["state"],
                "trades": fdy["trades"],
            },
        },
        "benchmarks": {
            "yl": _strip_dd(bundle["bench_yl"]),
            "hq": _strip_dd(bundle["bench_hq"]),
        },
        "series": {
            "dates": bt["trade_date"].tolist(),
            "ah_broad": [round(float(x), 2) for x in bt["ah_broad"]],
            "ah_10": [round(float(x), 2) for x in bt["ah_10"]],
            "hsahp": [round(float(x), 2) if pd.notna(x) else None for x in bt["hsahp"]],
            "avg_pb": [round(float(x), 4) for x in bt["avg_pb"]],
            "r_pb": [round(float(x), 4) for x in bt["r_pb"]],
            "pb_yl": [round(float(x), 4) for x in bt["pb_yl"]],
            "pb_hq": [round(float(x), 4) for x in bt["pb_hq"]],
            "dy_hq": [round(float(x), 2) if pd.notna(x) else None for x in bt["dy_hq"]] if "dy_hq" in bt.columns else [],
            "dy_hq_10": [round(float(x), 2) if pd.notna(x) else None for x in bt["dy_hq_10"]] if "dy_hq_10" in bt.columns else [],
            "nav_e": [round(float(x), 4) for x in fe["nav"]],
            "nav_c": [round(float(x), 4) for x in fc["nav"]],
            "nav_dy": [round(float(x), 4) for x in fdy["nav"]],
            "nav_yl": [round(float(x), 4) for x in bundle["nav_yl"]],
            "nav_hq": [round(float(x), 4) for x in bundle["nav_hq"]],
            "dd_e": fe["stats"]["dd_series"],
            "dd_c": fc["stats"]["dd_series"],
            "dd_dy": fdy["stats"]["dd_series"],
        },
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[导出] 已写入 {out_path} ({os.path.getsize(out_path) / 1024:.1f} KB)")


def write_summary_md(bundle, md_path):
    lat = bundle["latest"]
    fe, fc, fdy = bundle["fusion_e"], bundle["fusion_c"], bundle["fusion_dy"]
    hs_str = f"，官方 HSAHP `{lat['hsahp']:.2f}`" if lat["hsahp"] is not None else ""
    dy_str = f" ｜ **DY_hq_10 = `{lat['dy_hq_10']:.2f}%`**" if lat.get("dy_hq_10") is not None else ""
    lines = [
        f"## 量化回测报告：{bundle['cfg']['name']}",
        "",
        f"- **回测区间**：`{bundle['start_date']}` ~ `{bundle['end_date']}`（共 {bundle['trading_days']} 个共同交易日，人民币总收益，宏桥实扣 20% 股息税，现金年化 2.0%）",
        f"- **最新指标**（`{lat['trade_date']}`）：**AH_10 = `{lat['ah_10']:.2f}`**（当日 AH_broad `{lat['ah_broad']:.2f}`{hs_str}）｜ **avg_PB = `{lat['avg_pb']:.3f}`** ｜ **R_pb = `{lat['r_pb']:.3f}`**{dy_str}",
        f"- **融合 E 当前**：**{fe['state']['current_pos']}**（PB阀 `{fe['state']['valve']}`）"
        + (f" → **明日调仓至 {fe['state']['next_pos']}**" if fe["state"]["will_rebal_tomorrow"] else " · 明日维持不变"),
        f"- **融合 C-阶梯 当前**：**{fc['state']['current_pos']}**（PB阀 `{fc['state']['valve']}`）"
        + (f" → **明日调仓至 {fc['state']['next_pos']}**" if fc["state"]["will_rebal_tomorrow"] else " · 明日维持不变"),
        f"- **宏桥股息阀 当前**：**{fdy['state']['current_pos']}**（股息阀 `{fdy['state']['valve']}`）"
        + (f" → **明日调仓至 {fdy['state']['next_pos']}**" if fdy["state"]["will_rebal_tomorrow"] else " · 明日维持不变"),
        "",
        "### 收益与风险对比（Rf = 2%）",
        "| 策略 / 基准 | 期末净值 | 累计收益 | 年化收益 | 年化波动 | 夏普(Rf=2%) | 最大回撤 | 调仓次数 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for nm, st in [
        ("**策略一：融合 E（去重版）**", fe["stats"]),
        ("**策略二：融合 C-阶梯（去重版）**", fc["stats"]),
        ("**策略三：宽基AH + 宏桥股息阀**", fdy["stats"]),
        ("单持云铝股份", bundle["bench_yl"]),
        ("单持中国宏桥（税后CNY）", bundle["bench_hq"]),
    ]:
        tc = f"{st['trade_count']} 笔" if "trade_count" in st else "—"
        lines.append(
            f"| {nm} | {st['end_nav']:.3f} | {st['total_ret']*100:.1f}% | {st['cagr']*100:.2f}% | "
            f"{st['ann_vol']*100:.2f}% | {st['sharpe_rf']:.3f} | {st['max_dd']*100:.1f}% | {tc} |"
        )
    for title, r in [("融合 E 换仓明细", fe), ("融合 C-阶梯 换仓明细", fc), ("宏桥股息阀换仓明细", fdy)]:
        lines += [
            "",
            f"### {title}（共 {len(r['trades'])} 笔）",
            "| # | 信号日 | 成交日 | 持仓变动 | 止盈阀 | AH_10 | R_pb | avg_PB | DY_hq_10 | 换手 | 扣费 | 成交后净值 |",
            "|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for t in r["trades"]:
            lines.append(
                f"| {t['trade_no']} | {t['signal_date']} | {t['exec_date']} | {t['from_pos']} → {t['to_pos']} | "
                f"{t['valve']} | {t['signal_ah10']:.2f} | {t['signal_rpb']:.3f} | {t['signal_avg_pb']:.3f} | "
                f"{t.get('signal_dy10', 0):.2f}% | {t['turnover']*100:.1f}% | {t['fee_pct']:.2f}% | {t['nav_after']:.4f} |"
            )
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ==================== 离线自检 ====================
def run_selftest():
    """离线校验全部核心规则：PB 阶梯止盈阀、CASH 不补仓直到 <=1.4、空仓重进按 128 去重直选、双引擎合成、防抖、导出。"""
    dates = pd.bdate_range("2020-01-02", periods=20).strftime("%Y-%m-%d").tolist()
    # 构造 avg_pb 轨迹：
    # 0..2: 1.60 (FULL, W_AH=0 宏桥100%)
    # 3:    2.30 (→ HALF, 50%宏桥/50%现)
    # 4:    1.90 (仍在 1.4~2.8, 保持 HALF)
    # 5:    2.85 (→ CASH, 100%现)
    # 6:    1.80 (从 CASH 跌回 1.80 > 1.40, 必须保持 CASH!)
    # 7:    1.35 (跌破 1.40 → 一次性打回 FULL! 且此时 AH_10=125 < 128 → 去重直选云铝100%!)
    # 8..19: 1.50, AH_10=138 → 常规切换回宏桥
    avg_pbs = [1.60, 1.60, 1.60, 2.30, 1.90, 2.85, 1.80, 1.35] + [1.50] * 12
    ah10s = [130.0] * 7 + [125.0, 126.0, 138.0] + [130.0] * 10
    rpbs = [1.80] * 20
    # 宏桥税后股息率轨迹：0..2 7.0% (FULL), 3 3.2% (→HALF), 5 2.2% (→CASH), 6 4.5% (保持CASH), 7 6.2% (→FULL + AH_10=125 去重选云铝)
    dy10s = [7.0, 7.0, 7.0, 3.2, 4.0, 2.2, 4.5, 6.2] + [7.0] * 12
    rows = []
    for i, d in enumerate(dates):
        pb_hq = avg_pbs[i] * 2.0 / (1.0 + rpbs[i])
        pb_yl = pb_hq * rpbs[i]
        rows.append(
            {
                "trade_date": d,
                "close_yl": 10.0,
                "close_hq": 10.0,
                "fx": 0.90,
                "pb_yl": pb_yl,
                "pb_hq": pb_hq,
                "avg_pb": avg_pbs[i],
                "r_pb": rpbs[i],
                "ah_broad": ah10s[i],
                "ah_10": ah10s[i],
                "hsahp": 135.0,
                "dps_hq": 0.9,
                "dy_hq": dy10s[i],
                "dy_hq_10": dy10s[i],
                "tr_yl_cny": 1.0,
                "tr_hq_cny": 1.0,
            }
        )
    df = pd.DataFrame(rows)
    cfg = {**CFG, "start_date": dates[0]}
    bundle = run_both(df, cfg=cfg)
    fe_tr = bundle["fusion_e"]["trades"]

    # 校验融合 E 的 4 次关键状态转换（注意信号在 T-1，成交在 T）
    assert len(fe_tr) == 4, f"预期融合 E 发生 4 笔调仓，实际 {len(fe_tr)}: {fe_tr}"
    assert fe_tr[0]["exec_date"] == dates[4] and fe_tr[0]["to_pos"] == "宏桥50% / 现金50%"
    assert fe_tr[1]["exec_date"] == dates[6] and fe_tr[1]["to_pos"] == "现金100%"
    # dates[6] avg_pb=1.80 保持 CASH 不补仓；dates[7] avg_pb=1.35 + AH_10=125 → dates[8] 去重直选云铝 100%！
    assert fe_tr[2]["exec_date"] == dates[8] and fe_tr[2]["to_pos"] == "云铝100%", f"去重直选失败: {fe_tr[2]}"
    # dates[9] AH_10=138 >= 136 → dates[10] 切回宏桥 100%
    assert fe_tr[3]["exec_date"] == dates[10] and fe_tr[3]["to_pos"] == "宏桥100%"

    # 校验融合 C-阶梯在 dates[8] 时（W_AH=1, W_PB=0 → 50/50 平摊）
    fc_tr = bundle["fusion_c"]["trades"]
    assert fc_tr[2]["exec_date"] == dates[8] and fc_tr[2]["to_pos"] == "云铝50% / 宏桥50%", f"双引擎合成失败: {fc_tr[2]}"

    # 校验宏桥税后股息率阶梯阀（3.2%减半 → 2.2%清仓 → 4.5%保持CASH → 6.2%满仓且125去重直选云铝）
    fdy_tr = bundle["fusion_dy"]["trades"]
    assert len(fdy_tr) == 4 and fdy_tr[0]["to_pos"] == "宏桥50% / 现金50%" and fdy_tr[1]["to_pos"] == "现金100%"
    assert fdy_tr[2]["exec_date"] == dates[8] and fdy_tr[2]["to_pos"] == "云铝100%", f"宏桥股息阀重进失败: {fdy_tr[2]}"

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        export_json(bundle, os.path.join(td, "yl_hq.json"))
        write_summary_md(bundle, os.path.join(td, "yl_hq.md"))

    print("[selftest] 云铝/宏桥三策略全部边界规则校验通过 ✓（PB阶梯、宏桥股息阀、CASH不提前补仓、空仓重进128去重直选、双引擎50/50、防抖、导出）")


def main():
    ap = argparse.ArgumentParser(description="云铝股份 / 中国宏桥 跨市场轮动与估值控仓策略")
    ap.add_argument("--selftest", action="store_true", help="离线边界自检")
    ap.add_argument("--backtest", action="store_true", help="拉数并运行双策略回测")
    ap.add_argument("--no-fetch", action="store_true", help="仅用本地 data/quant.db 重跑")
    ap.add_argument("--full-refresh", action="store_true", help="强制全量重拉历史数据")
    ap.add_argument("--export", default="", help="导出 JSON 路径（如 quant_api/yl_hq.json）")
    ap.add_argument("--summary-md", default="", help="导出 Markdown 报告路径")
    args = ap.parse_args()

    if args.selftest:
        run_selftest()
        return

    conn = init_db(DB_PATH)
    try:
        if not args.no_fetch:
            sync_all(conn, full_refresh=args.full_refresh)
        df = build_dataset_from_db(conn)
        bundle = run_both(df)
        print_report(bundle)
        if args.export:
            export_json(bundle, args.export)
        if args.summary_md:
            write_summary_md(bundle, args.summary_md)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
