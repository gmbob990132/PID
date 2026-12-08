#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
量化模块 · 陕西煤业 (601225.SH) vs 中国神华 (601088.SH / 01088.HK) 三股择一 + 均股息率阀策略

三层独立状态机（严格零未来函数：T-1 收盘出信号 → T 日共同交易日收盘执行）：
  模块 A · 选公司引擎 CompState ∈ {SM, SH}（初始 SM）：
    看 R_pb_10 = SMA10(PB_sm / PB_sha)：SM 且 >= 1.46 → SH；SH 且 <= 1.18 → SM。
  模块 B · 神华市场引擎 MarketState ∈ {SH_A, SH_H}（初始 SH_A，每日后台独立更新）：
    看 AH_sh_10 = SMA10(Close_601088 / (Close_01088 * HKD/CNY) * 100)：>= 142.0 → SH_H；<= 122.0 → SH_A。
  模块 C · 均股息率止盈阀（初始 FULL，三组并跑）：
    看 avg_DY_10 = SMA10((DY_sm + DY_sha) / 2)，其中 DPS_365 取过去 365 自然日已除息现金分红总和
    （带防除息空窗规则：若某日 DPS_365 == 0，自动沿用前一个非零值）：
      1) 激进避险版（阶梯清仓 E）：>= 6.50% → FULL(100%)；<= 3.80% → CASH(0%)；
         FULL 且 <= 4.50% → HALF(50%)；CASH 后在 < 6.50% 期间保持 CASH。
      2) 防踏空稳健版（减半阀，永不清仓）：FULL 且 <= 4.50% → HALF(50%)；HALF 且 >= 6.50% → FULL(100%)。
      3) 无阀三股择一（对照基准）：总仓位恒为 100%。

差异化摩擦成本 & 收益口径：
  - A 股（陕煤、神华 A）单边 0.12%，港股通（神华 H）单边 0.20%，按实际成交换手率实扣；
  - 神华 H 按每日 HKD/CNY 折算人民币，严格扣除 20% 港股通现金红利税；
  - 现金按年化 2.0% 计息；夏普按 Rf = 2.0% 计算；防抖阈值 1%。

用法：
  python3 quant_sm_sh.py --selftest
  python3 quant_sm_sh.py --backtest --export quant_api/sm_sh.json --summary-md /tmp/sm_sh.md
"""
import argparse
import gzip
import json
import math
import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

CN_TZ = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "data", "quant.db")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

CFG = {
    "id": "sm_sh",
    "name": "陕西煤业 / 中国神华 三股择一 + 均股息率阀",
    "code_sm": "601225.SH",
    "name_sm": "陕西煤业",
    "code_sha": "601088.SH",
    "name_sha": "中国神华A",
    "code_shh": "01088.HK",
    "name_shh": "中国神华H",
    "start_date": "2018-01-02",
    "fetch_start": "2016-01-01",  # 留足 365 天分红回看 + 10 日均线预热
    "ma_window": 10,
    # 模块 A：选公司
    "rpb_high": 1.46,
    "rpb_low": 1.18,
    # 模块 B：神华 AH 市场切换
    "ah_high": 142.0,
    "ah_low": 122.0,
    # 模块 C：均股息率阀（%）
    "dy_full": 6.50,
    "dy_half": 4.50,
    "dy_cash": 3.80,
    # 差异化摩擦成本 & 收益参数
    "fee_a": 0.0012,           # A 股单边 0.12%
    "fee_h": 0.0020,           # 港股通单边 0.20%
    "cash_annual_rate": 0.02,  # 现金年化 2.0%
    "hk_div_tax": 0.20,        # 港股通 20% 现金红利税
    "rf_annual": 0.02,         # 夏普 Rf = 2.0%
}


# ==================== 数据库（复用 data/quant.db 同结构表） ====================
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


def _latest_date(conn, table, col_key, key_val):
    row = conn.execute(f"SELECT MAX(trade_date) FROM {table} WHERE {col_key} = ?", (key_val,)).fetchone()
    return row[0] if row and row[0] else None


# ==================== 数据抓取 ====================
def fetch_tencent_kline(sym, start_date="2016-01-01", end_date=None, qfq=False):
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
        raise RuntimeError(f"腾讯财经未返回 {sym} 日线")
    col = "close_qfq" if qfq else "close_raw"
    return pd.DataFrame([{"trade_date": k, col: v[0], "volume": v[1]} for k, v in sorted(rows.items())])


def fetch_lixinger_pb(market, bare_code, start_date="2016-01-01", end_date=None, token=None):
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
            raise RuntimeError(f"理杏仁 PB 返回错误 ({market}/{bare_code}): {res}")
        for item in res.get("data") or []:
            d_str = str(item.get("date", ""))[:10]
            pb = item.get("pb")
            if d_str and pb is not None and math.isfinite(float(pb)) and float(pb) > 0:
                rows[d_str] = float(pb)
        cur = seg_end + timedelta(days=1)
        time.sleep(0.15)
    if not rows:
        raise RuntimeError(f"理杏仁未返回 {market}/{bare_code} 的 PB")
    return pd.DataFrame([{"trade_date": k, "pb": v} for k, v in sorted(rows.items())])


def fetch_lixinger_dividends(market, bare_code, start_date="2016-01-01", end_date=None, price_map=None, token=None):
    """从理杏仁拉取 A 股或港股历史现金分红，统一换算为每股派息（元/股 或 港币/股）。"""
    tok = token or os.environ.get("LIXINGER_TOKEN")
    if not tok:
        raise RuntimeError("未设置 LIXINGER_TOKEN")
    url = f"https://open.lixinger.com/api/{market}/company/dividend"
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
            raise RuntimeError(f"理杏仁分红返回错误 ({market}/{bare_code}): {res}")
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
                        # 单位安全校验：A 股若单次分红 / 当日股价 > 30%，说明接口给的是“每10股”，自动除以 10
                        if market == "cn" and price_map:
                            px = price_map.get(d_str)
                            if px and px > 0 and (v / px) > 0.30:
                                v = v / 10.0
                        merged[d_str] = merged.get(d_str, 0.0) + v
                except (TypeError, ValueError):
                    pass
        cur = seg_end + timedelta(days=1)
        time.sleep(0.15)
    return sorted(merged.items())


def fetch_cn_dividends_em(bare_code):
    """东方财富 A 股历史分红备用源（PRETAX_BONUS_RMB 为每 10 股派现，除以 10 得每股）。"""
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


def fetch_fx_hkdcny(start_date="2016-01-01", end_date=None):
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


def sync_all(conn, full_refresh=False):
    start_all = CFG["fetch_start"]

    # 1. 行情（陕煤 & 神华A 拉不复权+前复权；神华H 拉不复权）
    price_maps = {}
    for sym, nm, need_qfq in [
        ("sh601225", "陕西煤业", True),
        ("sh601088", "中国神华A", True),
        ("hk01088", "中国神华H", False),
    ]:
        print(f"[行情] 腾讯财经拉取 {nm} ({sym}) 不复权日线...")
        df_raw = fetch_tencent_kline(sym, start_date=start_all, qfq=False)
        upsert_prices(conn, sym, df_raw)
        price_maps[sym] = dict(zip(df_raw["trade_date"], df_raw["close_raw"]))
        print(f"       不复权入库 {len(df_raw)} 条 ({df_raw['trade_date'].iloc[0]} ~ {df_raw['trade_date'].iloc[-1]})")
        if need_qfq:
            df_qfq = fetch_tencent_kline(sym, start_date=start_all, qfq=True)
            upsert_prices(conn, sym, df_qfq)
            print(f"       前复权入库 {len(df_qfq)} 条")

    # 2. HKD/CNY 汇率（确保覆盖到 2016-01-01）
    sd_fx = start_all
    if not full_refresh:
        ld_fx = _latest_date(conn, "yl_hq_fx", "pair", "HKDCNY")
        min_fx = conn.execute("SELECT MIN(trade_date) FROM yl_hq_fx WHERE pair='HKDCNY'").fetchone()[0]
        if ld_fx and min_fx and min_fx <= "2017-12-01":
            sd_fx = (date.fromisoformat(ld_fx) - timedelta(days=60)).isoformat()
    print(f"[汇率] Frankfurter 拉取 HKD/CNY（起点 {sd_fx}）...")
    df_fx = fetch_fx_hkdcny(start_date=sd_fx)
    upsert_fx(conn, "HKDCNY", df_fx)
    print(f"       入库 {len(df_fx)} 条 ({df_fx['trade_date'].iloc[0]} ~ {df_fx['trade_date'].iloc[-1]})")

    # 3. 理杏仁 PB（陕煤 + 神华A）
    for code_db, bare, nm in [("601225.SH", "601225", "陕西煤业"), ("601088.SH", "601088", "中国神华A")]:
        sd_pb = start_all
        if not full_refresh:
            ld_pb = _latest_date(conn, "yl_hq_pb", "code", code_db)
            if ld_pb:
                sd_pb = (date.fromisoformat(ld_pb) - timedelta(days=45)).isoformat()
        print(f"[PB]   理杏仁拉取 {nm} ({code_db}) 每日 PB（起点 {sd_pb}）...")
        df_pb = fetch_lixinger_pb("cn", bare, start_date=sd_pb)
        upsert_pb(conn, code_db, df_pb)
        print(f"       入库 {len(df_pb)} 条 ({df_pb['trade_date'].iloc[0]} ~ {df_pb['trade_date'].iloc[-1]})")

    # 4. 历史分红（理杏仁为主源，A 股以东财为备用源）
    for market, sym, bare, nm in [
        ("cn", "sh601225", "601225", "陕西煤业"),
        ("cn", "sh601088", "601088", "中国神华A"),
        ("hk", "hk01088", "01088", "中国神华H"),
    ]:
        print(f"[分红] 拉取 {nm} ({sym}) 历史现金分红...")
        divs = []
        try:
            divs = fetch_lixinger_dividends(market, bare, start_date=start_all, price_map=price_maps.get(sym))
            print(f"       [理杏仁] 获取 {len(divs)} 次分红（最新 {divs[-1] if divs else '无'}）")
        except Exception as e:
            print(f"       [理杏仁] 失败: {type(e).__name__}: {e}")
        if not divs and market == "cn":
            try:
                divs = fetch_cn_dividends_em(bare)
                print(f"       [东财备用] 获取 {len(divs)} 次分红（最新 {divs[-1] if divs else '无'}）")
            except Exception as e:
                print(f"       [东财备用] 失败: {type(e).__name__}: {e}")
        if divs:
            upsert_div(conn, sym, divs)


# ==================== 365天连续口径股息率（带防空窗）与数据组装 ====================
def compute_dps_365_series(trade_dates, div_list):
    """
    计算每个交易日过去 365 个自然日内已除息每股现金分红总和 DPS_365。
    防除息日历空窗规则：若某日 DPS_365 == 0，自动沿用前一个非零值。
    """
    parsed = [(date.fromisoformat(d), float(a)) for d, a in div_list if a > 0]
    out = []
    last_nonzero = 0.0
    for td_str in trade_dates:
        td = date.fromisoformat(td_str)
        cut = td - timedelta(days=365)
        s = sum(a for ex_d, a in parsed if cut < ex_d <= td)
        if s <= 0.0 and last_nonzero > 0.0:
            s = last_nonzero
        elif s > 0.0:
            last_nonzero = s
        out.append(s)
    return out


def _build_tr_cny(trade_dates, closes_raw, div_list, fx_arr=None, tax_rate=0.0):
    """
    用不复权收盘价 + 除息日现金分红构造严格乘法总收益净值指数（彻底避免腾讯算术前复权出现负价/近零价失真）。
      r_t = (P_raw[t] + D_t * (1 - tax_rate)) / P_raw[t-1] * (FX[t] / FX[t-1] if fx else 1)
    """
    mapped_div = {}
    for ex_d, amt in sorted(div_list):
        idx = np.searchsorted(trade_dates, str(ex_d))
        if 0 < idx < len(trade_dates):
            mapped_div[trade_dates[idx]] = mapped_div.get(trade_dates[idx], 0.0) + float(amt)
    tr = [1.0]
    net_f = 1.0 - tax_rate
    for i in range(1, len(trade_dates)):
        div_net = mapped_div.get(trade_dates[i], 0.0) * net_f
        ret = (closes_raw[i] + div_net) / closes_raw[i - 1]
        if fx_arr is not None:
            ret *= fx_arr[i] / fx_arr[i - 1]
        tr.append(tr[-1] * ret)
    return tr


def build_dataset_from_db(conn, cfg=None):
    cfg = {**CFG, **(cfg or {})}
    p_sm = pd.read_sql_query(
        "SELECT trade_date, close_raw AS close_sm_raw, close_qfq AS close_sm_qfq, volume AS vol_sm FROM yl_hq_price WHERE symbol='sh601225' ORDER BY trade_date",
        conn,
    )
    p_sha = pd.read_sql_query(
        "SELECT trade_date, close_raw AS close_sha_raw, close_qfq AS close_sha_qfq, volume AS vol_sha FROM yl_hq_price WHERE symbol='sh601088' ORDER BY trade_date",
        conn,
    )
    p_shh = pd.read_sql_query(
        "SELECT trade_date, close_raw AS close_shh_raw, volume AS vol_shh FROM yl_hq_price WHERE symbol='hk01088' ORDER BY trade_date",
        conn,
    )
    pb_sm = pd.read_sql_query("SELECT trade_date, pb AS pb_sm FROM yl_hq_pb WHERE code='601225.SH' ORDER BY trade_date", conn)
    pb_sha = pd.read_sql_query("SELECT trade_date, pb AS pb_sha FROM yl_hq_pb WHERE code='601088.SH' ORDER BY trade_date", conn)
    fx = pd.read_sql_query("SELECT trade_date, rate AS fx FROM yl_hq_fx WHERE pair='HKDCNY' ORDER BY trade_date", conn)

    div_sm = conn.execute("SELECT ex_date, amount FROM yl_hq_div WHERE symbol='sh601225' ORDER BY ex_date").fetchall()
    div_sha = conn.execute("SELECT ex_date, amount FROM yl_hq_div WHERE symbol='sh601088' ORDER BY ex_date").fetchall()
    div_shh = conn.execute("SELECT ex_date, amount FROM yl_hq_div WHERE symbol='hk01088' ORDER BY ex_date").fetchall()

    df = (
        p_sm.merge(p_sha, on="trade_date", how="inner")
        .merge(p_shh, on="trade_date", how="inner")
        .merge(pb_sm, on="trade_date", how="inner")
        .merge(pb_sha, on="trade_date", how="inner")
    )
    df = df[
        (df["close_sm_raw"] > 0) & (df["close_sm_qfq"] > 0) & (df["vol_sm"] > 0)
        & (df["close_sha_raw"] > 0) & (df["close_sha_qfq"] > 0) & (df["vol_sha"] > 0)
        & (df["close_shh_raw"] > 0) & (df["vol_shh"] > 0)
        & (df["pb_sm"] > 0) & (df["pb_sha"] > 0)
    ].sort_values("trade_date").drop_duplicates("trade_date").reset_index(drop=True)

    # 汇率前向填充
    all_dates = pd.DataFrame({"trade_date": sorted(set(df["trade_date"]).union(set(fx["trade_date"])))})
    fx_full = all_dates.merge(fx, on="trade_date", how="left")
    fx_full["fx"] = fx_full["fx"].ffill().bfill()
    df = df.merge(fx_full, on="trade_date", how="left")

    # 三大核心指标（10 日简单均线）
    w = cfg["ma_window"]
    df["r_pb"] = df["pb_sm"] / df["pb_sha"]
    df["r_pb_10"] = df["r_pb"].rolling(w, min_periods=w).mean()

    df["ah_sh"] = df["close_sha_raw"] / (df["close_shh_raw"] * df["fx"]) * 100.0
    df["ah_sh_10"] = df["ah_sh"].rolling(w, min_periods=w).mean()

    tds = df["trade_date"].tolist()
    df["dps_sm"] = compute_dps_365_series(tds, div_sm)
    df["dps_sha"] = compute_dps_365_series(tds, div_sha)
    df["dy_sm"] = df["dps_sm"] / df["close_sm_raw"] * 100.0
    df["dy_sha"] = df["dps_sha"] / df["close_sha_raw"] * 100.0
    df["avg_dy"] = 0.5 * (df["dy_sm"] + df["dy_sha"])
    df["avg_dy_10"] = df["avg_dy"].rolling(w, min_periods=w).mean()

    # 三只标的人民币乘法总收益净值序列（不复权收盘价 + 现金分红再投；神华 H 严格实扣 20% 港股通红利税）
    df["tr_sm_cny"] = _build_tr_cny(tds, df["close_sm_raw"].values, div_sm, fx_arr=None, tax_rate=0.0)
    df["tr_sha_cny"] = _build_tr_cny(tds, df["close_sha_raw"].values, div_sha, fx_arr=None, tax_rate=0.0)
    df["tr_shh_cny"] = _build_tr_cny(tds, df["close_shh_raw"].values, div_shh, fx_arr=df["fx"].values, tax_rate=cfg["hk_div_tax"])
    return df


# ==================== 三层独立状态机与回测 ====================
def _step_comp(comp, r_pb_10, cfg):
    if comp == "SM" and r_pb_10 >= cfg["rpb_high"]:
        return "SH"
    if comp == "SH" and r_pb_10 <= cfg["rpb_low"]:
        return "SM"
    return comp


def _step_market(mkt, ah_sh_10, cfg):
    if mkt == "SH_A" and ah_sh_10 >= cfg["ah_high"]:
        return "SH_H"
    if mkt == "SH_H" and ah_sh_10 <= cfg["ah_low"]:
        return "SH_A"
    return mkt


def _step_valve(valve, avg_dy_10, mode, cfg):
    if mode == "no_valve":
        return "FULL", 1.0
    if mode == "steady":
        # 防踏空稳健版：永不清仓，仅 FULL(100%) / HALF(50%)
        if valve == "FULL" and avg_dy_10 <= cfg["dy_half"]:
            return "HALF", 0.5
        if valve == "HALF" and avg_dy_10 >= cfg["dy_full"]:
            return "FULL", 1.0
        return valve, (1.0 if valve == "FULL" else 0.5)
    # 激进避险版（阶梯清仓 E）：FULL(100%) / HALF(50%) / CASH(0%)
    if avg_dy_10 >= cfg["dy_full"]:
        return "FULL", 1.0
    if avg_dy_10 <= cfg["dy_cash"]:
        return "CASH", 0.0
    if valve == "FULL" and avg_dy_10 <= cfg["dy_half"]:
        return "HALF", 0.5
    if valve == "HALF":
        return "HALF", 0.5
    if valve == "CASH":
        return "CASH", 0.0
    return "FULL", 1.0


def _compose_weights(comp, mkt, e_total):
    w_sm = e_total if comp == "SM" else 0.0
    w_sha = e_total if (comp == "SH" and mkt == "SH_A") else 0.0
    w_shh = e_total if (comp == "SH" and mkt == "SH_H") else 0.0
    w_cash = round(1.0 - e_total, 6)
    return (round(w_sm, 6), round(w_sha, 6), round(w_shh, 6), w_cash)


def _pos_label(w):
    names = ["陕煤", "神华A", "神华H", "现金"]
    parts = [f"{nm}{int(round(v*100))}%" for nm, v in zip(names, w) if int(round(v * 100)) > 0]
    return " / ".join(parts) if parts else "现金100%"


def _calc_stats(nav_series, dates, rf=0.02):
    nav = np.asarray(nav_series, dtype=float)
    rets = pd.Series(nav).pct_change().dropna()
    total_ret = float(nav[-1] / nav[0] - 1.0)
    d0 = date.fromisoformat(str(dates.iloc[0]))
    d1 = date.fromisoformat(str(dates.iloc[-1]))
    cal_years = max((d1 - d0).days / 365.25, 1e-6)
    cagr = float((nav[-1] / nav[0]) ** (1.0 / cal_years) - 1.0)
    ann_vol = float(rets.std(ddof=1) * math.sqrt(252.0)) if len(rets) > 1 else 0.0
    rf_daily = (1.0 + rf) ** (1.0 / 252.0) - 1.0
    excess_mean = float((rets - rf_daily).mean() * 252.0) if len(rets) > 1 else 0.0
    sharpe_rf = float(excess_mean / ann_vol) if ann_vol > 0 else 0.0
    peak = np.maximum.accumulate(nav)
    dd = nav / peak - 1.0
    return {
        "end_nav": float(nav[-1]),
        "total_ret": total_ret,
        "cagr": cagr,
        "ann_vol": ann_vol,
        "sharpe_rf": sharpe_rf,
        "max_dd": float(dd.min()),
        "dd_series": [round(float(x), 4) for x in dd],
    }


def run_mode(df_all, mode="aggressive", cfg=None):
    cfg = {**CFG, **(cfg or {})}
    bt = df_all[(df_all["trade_date"] >= cfg["start_date"]) & df_all["avg_dy_10"].notna() & df_all["r_pb_10"].notna() & df_all["ah_sh_10"].notna()].copy().reset_index(drop=True)
    if len(bt) < 2:
        raise RuntimeError("共同交易日数据不足")

    # 初始状态：CompState=SM, MarketState=SH_A, ValveState=FULL
    comp = "SM"
    mkt = "SH_A"
    valve = "FULL"
    e_total = 1.0
    last_target_w = _compose_weights(comp, mkt, e_total)
    vals = list(last_target_w)  # [sm, sha, shh, cash]
    nav_list = [1.0]
    trades = []

    tr_sm = bt["tr_sm_cny"].values
    tr_sha = bt["tr_sha_cny"].values
    tr_shh = bt["tr_shh_cny"].values
    dates = bt["trade_date"].tolist()
    prev_d = date.fromisoformat(dates[0])

    for i in range(1, len(bt)):
        cur_d = date.fromisoformat(dates[i])
        cal_days = max((cur_d - prev_d).days, 1)
        prev_d = cur_d

        # 1) 自然漂移 + 现金年化 2.0% 计息
        vals[0] *= tr_sm[i] / tr_sm[i - 1]
        vals[1] *= tr_sha[i] / tr_sha[i - 1]
        vals[2] *= tr_shh[i] / tr_shh[i - 1]
        vals[3] *= (1.0 + cfg["cash_annual_rate"]) ** (cal_days / 365.25)
        nav_before = sum(vals)

        # 2) 用 T-1 日收盘指标独立更新三层状态机（零未来函数）
        p_rpb = float(bt.loc[i - 1, "r_pb_10"])
        p_ah = float(bt.loc[i - 1, "ah_sh_10"])
        p_dy = float(bt.loc[i - 1, "avg_dy_10"])

        prev_valve = valve
        comp = _step_comp(comp, p_rpb, cfg)
        mkt = _step_market(mkt, p_ah, cfg)  # 始终后台独立更新
        valve, e_total = _step_valve(valve, p_dy, mode, cfg)
        new_w = _compose_weights(comp, mkt, e_total)

        # 3) 防抖 > 1% 执行调仓，差异化单边费率（A 股 0.12% / 港股通 0.20%）
        if max(abs(new_w[k] - last_target_w[k]) for k in range(4)) > 0.01:
            cur_w = [v / nav_before if nav_before > 0 else 0.0 for v in vals]
            turn_a = abs(new_w[0] - cur_w[0]) + abs(new_w[1] - cur_w[1])
            turn_h = abs(new_w[2] - cur_w[2])
            fee_rate = cfg["fee_a"] * turn_a + cfg["fee_h"] * turn_h
            nav_after = nav_before * (1.0 - fee_rate)
            vals = [nav_after * new_w[k] for k in range(4)]

            trades.append(
                {
                    "trade_no": len(trades) + 1,
                    "signal_date": dates[i - 1],
                    "exec_date": dates[i],
                    "from_pos": _pos_label(last_target_w),
                    "to_pos": _pos_label(new_w),
                    "valve": f"{prev_valve}→{valve}" if prev_valve != valve else valve,
                    "signal_rpb10": round(p_rpb, 3),
                    "signal_ah10": round(p_ah, 2),
                    "signal_dy10": round(p_dy, 2),
                    "turnover": round(turn_a + turn_h, 4),
                    "fee_pct": round(fee_rate * 100.0, 3),
                    "nav_after": round(nav_after, 4),
                }
            )
            last_target_w = new_w
        else:
            nav_after = nav_before

        nav_list.append(nav_after)

    # 4) 用最新 T 日收盘预演 T+1 操作提示
    last = bt.iloc[-1]
    n_comp = _step_comp(comp, float(last["r_pb_10"]), cfg)
    n_mkt = _step_market(mkt, float(last["ah_sh_10"]), cfg)
    n_valve, n_e = _step_valve(valve, float(last["avg_dy_10"]), mode, cfg)
    n_w = _compose_weights(n_comp, n_mkt, n_e)
    will_rebal = max(abs(n_w[k] - last_target_w[k]) for k in range(4)) > 0.01

    stats = _calc_stats(nav_list, bt["trade_date"], rf=cfg["rf_annual"])
    stats["trade_count"] = len(trades)
    titles = {
        "aggressive": "激进避险版（阶梯清仓 E）",
        "steady": "防踏空稳健版（减半阀）",
        "no_valve": "对照基准（无阀三股择一）",
    }
    return {
        "mode": mode,
        "name": titles[mode],
        "stats": stats,
        "nav": nav_list,
        "trades": trades,
        "state": {
            "comp": comp,
            "market": mkt,
            "valve": valve,
            "e_total": e_total,
            "current_weights": list(last_target_w),
            "current_pos": _pos_label(last_target_w),
            "will_rebal_tomorrow": will_rebal,
            "next_weights": list(n_w),
            "next_pos": _pos_label(n_w),
        },
        "bt": bt,
    }


def run_all_modes(df_all, cfg=None):
    cfg = {**CFG, **(cfg or {})}
    r_agg = run_mode(df_all, "aggressive", cfg)
    r_std = run_mode(df_all, "steady", cfg)
    r_nov = run_mode(df_all, "no_valve", cfg)
    bt = r_agg["bt"]

    nav_sm = (bt["tr_sm_cny"] / bt["tr_sm_cny"].iloc[0]).tolist()
    nav_sha = (bt["tr_sha_cny"] / bt["tr_sha_cny"].iloc[0]).tolist()
    nav_shh = (bt["tr_shh_cny"] / bt["tr_shh_cny"].iloc[0]).tolist()

    lat = bt.iloc[-1]
    latest = {
        "trade_date": str(lat["trade_date"]),
        "close_sm": round(float(lat["close_sm_raw"]), 2),
        "close_sha": round(float(lat["close_sha_raw"]), 2),
        "close_shh": round(float(lat["close_shh_raw"]), 2),
        "fx": round(float(lat["fx"]), 4),
        "pb_sm": round(float(lat["pb_sm"]), 4),
        "pb_sha": round(float(lat["pb_sha"]), 4),
        "r_pb": round(float(lat["r_pb"]), 4),
        "r_pb_10": round(float(lat["r_pb_10"]), 4),
        "ah_sh": round(float(lat["ah_sh"]), 2),
        "ah_sh_10": round(float(lat["ah_sh_10"]), 2),
        "dps_sm": round(float(lat["dps_sm"]), 4),
        "dps_sha": round(float(lat["dps_sha"]), 4),
        "dy_sm": round(float(lat["dy_sm"]), 2),
        "dy_sha": round(float(lat["dy_sha"]), 2),
        "avg_dy": round(float(lat["avg_dy"]), 2),
        "avg_dy_10": round(float(lat["avg_dy_10"]), 2),
    }
    return {
        "cfg": cfg,
        "start_date": str(bt["trade_date"].iloc[0]),
        "end_date": str(bt["trade_date"].iloc[-1]),
        "trading_days": int(len(bt)),
        "latest": latest,
        "aggressive": r_agg,
        "steady": r_std,
        "no_valve": r_nov,
        "bench_sm": _calc_stats(nav_sm, bt["trade_date"], rf=cfg["rf_annual"]),
        "bench_sha": _calc_stats(nav_sha, bt["trade_date"], rf=cfg["rf_annual"]),
        "bench_shh": _calc_stats(nav_shh, bt["trade_date"], rf=cfg["rf_annual"]),
        "nav_sm": nav_sm,
        "nav_sha": nav_sha,
        "nav_shh": nav_shh,
        "bt": bt,
    }


def _strip_dd(st):
    return {k: v for k, v in st.items() if k != "dd_series"}


def print_report(bundle):
    lat = bundle["latest"]
    print("\n" + "=" * 86)
    print(f"策略回测报告：{bundle['cfg']['name']}")
    print(f"回测区间：{bundle['start_date']} ~ {bundle['end_date']}（共 {bundle['trading_days']} 个共同交易日，神华H扣20%红利税，现金2%）")
    print("-" * 86)
    print(f"{'策略/基准':<24} {'期末净值':>8} {'累计收益':>10} {'年化收益':>9} {'年化波动':>9} {'夏普(Rf2%)':>10} {'最大回撤':>9} {'调仓':>5}")
    for nm, st in [
        ("激进避险版（阶梯清仓 E）", bundle["aggressive"]["stats"]),
        ("防踏空稳健版（减半阀）", bundle["steady"]["stats"]),
        ("无阀三股择一（对照）", bundle["no_valve"]["stats"]),
        ("单持陕西煤业", bundle["bench_sm"]),
        ("单持中国神华A", bundle["bench_sha"]),
        ("单持中国神华H(税后CNY)", bundle["bench_shh"]),
    ]:
        tc = f"{st['trade_count']}笔" if "trade_count" in st else "-"
        print(
            f"{nm:<22} {st['end_nav']:>8.3f} {st['total_ret']*100:>9.1f}% "
            f"{st['cagr']*100:>8.2f}% {st['ann_vol']*100:>8.2f}% "
            f"{st['sharpe_rf']:>10.3f} {st['max_dd']*100:>8.1f}% {tc:>5}"
        )
    print("-" * 86)
    print(
        f"最新指标 ({lat['trade_date']})：R_pb_10={lat['r_pb_10']:.3f} | AH_sh_10={lat['ah_sh_10']:.2f} | "
        f"avg_DY_10={lat['avg_dy_10']:.2f}% (陕煤{lat['dy_sm']:.2f}% / 神华A{lat['dy_sha']:.2f}%)"
    )
    for tag, r in [("激进避险版", bundle["aggressive"]), ("防踏空稳健版", bundle["steady"]), ("无阀对照", bundle["no_valve"])]:
        st = r["state"]
        nxt = f" → 明日调仓至 {st['next_pos']}" if st["will_rebal_tomorrow"] else "（明日维持不变）"
        print(f"  {tag:<10} 当前：{st['current_pos']} [公司={st['comp']}, 市场={st['market']}, 阀={st['valve']}]{nxt}")
    print("=" * 86 + "\n")


def export_json(bundle, out_path):
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    bt = bundle["bt"]
    payload = {
        "updated_at": _now(),
        "cfg": bundle["cfg"],
        "start_date": bundle["start_date"],
        "end_date": bundle["end_date"],
        "trading_days": bundle["trading_days"],
        "latest": bundle["latest"],
        "strategies": {
            k: {
                "name": bundle[k]["name"],
                "stats": _strip_dd(bundle[k]["stats"]),
                "state": bundle[k]["state"],
                "trades": bundle[k]["trades"],
            }
            for k in ("aggressive", "steady", "no_valve")
        },
        "benchmarks": {
            "sm": _strip_dd(bundle["bench_sm"]),
            "sha": _strip_dd(bundle["bench_sha"]),
            "shh": _strip_dd(bundle["bench_shh"]),
        },
        "series": {
            "dates": bt["trade_date"].tolist(),
            "r_pb": [round(float(x), 4) for x in bt["r_pb"]],
            "r_pb_10": [round(float(x), 4) for x in bt["r_pb_10"]],
            "ah_sh": [round(float(x), 2) for x in bt["ah_sh"]],
            "ah_sh_10": [round(float(x), 2) for x in bt["ah_sh_10"]],
            "avg_dy": [round(float(x), 2) for x in bt["avg_dy"]],
            "avg_dy_10": [round(float(x), 2) for x in bt["avg_dy_10"]],
            "dy_sm": [round(float(x), 2) for x in bt["dy_sm"]],
            "dy_sha": [round(float(x), 2) for x in bt["dy_sha"]],
            "nav_agg": [round(float(x), 4) for x in bundle["aggressive"]["nav"]],
            "nav_std": [round(float(x), 4) for x in bundle["steady"]["nav"]],
            "nav_nov": [round(float(x), 4) for x in bundle["no_valve"]["nav"]],
            "nav_sm": [round(float(x), 4) for x in bundle["nav_sm"]],
            "nav_sha": [round(float(x), 4) for x in bundle["nav_sha"]],
            "nav_shh": [round(float(x), 4) for x in bundle["nav_shh"]],
            "dd_agg": bundle["aggressive"]["stats"]["dd_series"],
            "dd_std": bundle["steady"]["stats"]["dd_series"],
            "dd_nov": bundle["no_valve"]["stats"]["dd_series"],
        },
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[导出] 已写入 {out_path} ({os.path.getsize(out_path) / 1024:.1f} KB)")


def write_summary_md(bundle, md_path):
    lat = bundle["latest"]
    lines = [
        f"## 量化回测报告：{bundle['cfg']['name']}",
        "",
        f"- **回测区间**：`{bundle['start_date']}` ~ `{bundle['end_date']}`（共 {bundle['trading_days']} 个共同交易日，A股单边 0.12% / 港股通 0.20%，神华H扣20%红利税，现金2%）",
        f"- **最新指标**（`{lat['trade_date']}`）：**R_pb_10 = `{lat['r_pb_10']:.3f}`** ｜ **AH_sh_10 = `{lat['ah_sh_10']:.2f}`** ｜ **avg_DY_10 = `{lat['avg_dy_10']:.2f}%`**（陕煤 `{lat['dy_sm']:.2f}%` / 神华A `{lat['dy_sha']:.2f}%`）",
    ]
    for k, tag in [("aggressive", "激进避险版（阶梯清仓 E）"), ("steady", "防踏空稳健版（减半阀）")]:
        st = bundle[k]["state"]
        nxt = f" → **明日调仓至 {st['next_pos']}**" if st["will_rebal_tomorrow"] else " · 明日维持不变"
        lines.append(f"- **{tag}**：**{st['current_pos']}**（公司 `{st['comp']}` / 神华市场 `{st['market']}` / 阀 `{st['valve']}`）{nxt}")
    lines += [
        "",
        "### 收益与风险对比（Rf = 2%）",
        "| 策略 / 基准 | 期末净值 | 累计收益 | 年化收益 | 年化波动 | 夏普(Rf=2%) | 最大回撤 | 调仓次数 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for nm, st in [
        ("**激进避险版（阶梯清仓 E）**", bundle["aggressive"]["stats"]),
        ("**防踏空稳健版（减半阀）**", bundle["steady"]["stats"]),
        ("对照基准（无阀三股择一）", bundle["no_valve"]["stats"]),
        ("单持陕西煤业", bundle["bench_sm"]),
        ("单持中国神华A", bundle["bench_sha"]),
        ("单持中国神华H（税后CNY）", bundle["bench_shh"]),
    ]:
        tc = f"{st['trade_count']} 笔" if "trade_count" in st else "—"
        lines.append(
            f"| {nm} | {st['end_nav']:.3f} | {st['total_ret']*100:.1f}% | {st['cagr']*100:.2f}% | "
            f"{st['ann_vol']*100:.2f}% | {st['sharpe_rf']:.3f} | {st['max_dd']*100:.1f}% | {tc} |"
        )
    for k, title in [("aggressive", "激进避险版换仓明细"), ("steady", "防踏空稳健版换仓明细")]:
        trs = bundle[k]["trades"]
        lines += [
            "",
            f"### {title}（共 {len(trs)} 笔）",
            "| # | 信号日 | 成交日 | 持仓变动 | 股息阀 | R_pb_10 | AH_sh_10 | avg_DY_10 | 换手 | 扣费 | 成交后净值 |",
            "|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for t in trs:
            lines.append(
                f"| {t['trade_no']} | {t['signal_date']} | {t['exec_date']} | {t['from_pos']} → {t['to_pos']} | "
                f"{t['valve']} | {t['signal_rpb10']:.3f} | {t['signal_ah10']:.2f} | {t['signal_dy10']:.2f}% | "
                f"{t['turnover']*100:.1f}% | {t['fee_pct']:.2f}% | {t['nav_after']:.4f} |"
            )
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ==================== 离线自检 ====================
def run_selftest():
    # 1. 验证 DPS_365 防除息空窗规则：2020-06-01 分红 1.0，2021-06-05 仍未除息(超 365 天) 应沿用 1.0 而不是归 0
    dps = compute_dps_365_series(["2020-05-20", "2020-06-01", "2021-06-05", "2021-06-15"], [("2020-06-01", 1.0), ("2021-06-15", 1.2)])
    assert dps == [0.0, 1.0, 1.0, 1.2], f"防除息空窗失败: {dps}"

    # 2. 验证三层独立状态机（后台 MarketState 在持陕煤时照常更新、阶梯清仓 vs 永不清仓减半阀、差异化费率）
    dates = pd.bdate_range("2020-01-02", periods=18).strftime("%Y-%m-%d").tolist()
    # i=0..1: SM, SH_A, FULL (R_pb=1.2, AH=130, DY=7.0)
    # i=2:    AH=145 (>=142) → 后台 MarketState 切到 SH_H（此时仍持 SM，不调仓！）
    # i=3:    R_pb=1.50 (>=1.46) → CompState 切到 SH → T=4 直接买入神华H 100%！（费率=0.12%卖陕煤+0.20%买神华H=0.32%）
    # i=5:    DY=4.20 (<=4.50) → 两版都在 T=6 减半为 神华H50%/现金50%
    # i=7:    DY=3.50 (<=3.80) → 激进版在 T=8 清仓至现金100%，稳健版保持 神华H50%/现金50%！
    # i=9:    DY=5.50 (<6.50) → 激进版保持现金100%（绝不提前抄底），稳健版保持 HALF
    # i=11:   DY=6.80 (>=6.50) → 两版在 T=12 重回满仓神华H100%
    rpbs = [1.20, 1.20, 1.20, 1.50] + [1.30] * 14
    ahs = [130.0, 130.0, 145.0] + [135.0] * 15
    dys = [7.0, 7.0, 7.0, 7.0, 7.0, 4.2, 4.2, 3.5, 3.5, 5.5, 5.5, 6.8] + [6.8] * 6
    rows = []
    for i, d in enumerate(dates):
        rows.append(
            {
                "trade_date": d,
                "close_sm_raw": 10.0, "close_sha_raw": 20.0, "close_shh_raw": 18.0, "fx": 0.90,
                "pb_sm": rpbs[i], "pb_sha": 1.0, "r_pb": rpbs[i], "r_pb_10": rpbs[i],
                "ah_sh": ahs[i], "ah_sh_10": ahs[i],
                "dps_sm": 0.7, "dps_sha": 1.4, "dy_sm": dys[i], "dy_sha": dys[i],
                "avg_dy": dys[i], "avg_dy_10": dys[i],
                "tr_sm_cny": 1.0, "tr_sha_cny": 1.0, "tr_shh_cny": 1.0,
            }
        )
    df = pd.DataFrame(rows)
    bundle = run_all_modes(df, cfg={**CFG, "start_date": dates[0]})

    agg_tr = bundle["aggressive"]["trades"]
    std_tr = bundle["steady"]["trades"]
    # 校验后台更新 MarketState → 一次切到神华H，且费率 = 0.12% + 0.20% = 0.32%
    assert agg_tr[0]["exec_date"] == dates[4] and agg_tr[0]["to_pos"] == "神华H100%", f"后台市场切换失败: {agg_tr[0]}"
    assert abs(agg_tr[0]["fee_pct"] - 0.32) < 1e-6, f"差异化费率应为 0.32%，实际 {agg_tr[0]['fee_pct']}%"
    # 校验激进版 4 笔（切神华H → 减半 → 清仓 → 6.8回满仓），稳健版 3 笔（永不清仓）
    assert len(agg_tr) == 4 and agg_tr[2]["to_pos"] == "现金100%" and agg_tr[3]["exec_date"] == dates[12]
    assert len(std_tr) == 3 and std_tr[1]["to_pos"] == "神华H50% / 现金50%" and std_tr[2]["exec_date"] == dates[12]

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        export_json(bundle, os.path.join(td, "sm_sh.json"))
        write_summary_md(bundle, os.path.join(td, "sm_sh.md"))

    print("[selftest] 陕煤/神华三层状态机全部校验通过 ✓（防除息空窗、后台AH更新、激进清仓vs稳健减半、差异化费率、导出）")


def main():
    ap = argparse.ArgumentParser(description="陕西煤业 / 中国神华 三股择一 + 均股息率阀策略")
    ap.add_argument("--selftest", action="store_true", help="离线边界自检")
    ap.add_argument("--backtest", action="store_true", help="拉数并运行三组回测")
    ap.add_argument("--no-fetch", action="store_true", help="仅用本地 data/quant.db 重跑")
    ap.add_argument("--full-refresh", action="store_true", help="强制全量重拉历史数据")
    ap.add_argument("--export", default="", help="导出 JSON 路径（如 quant_api/sm_sh.json）")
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
        bundle = run_all_modes(df)
        print_report(bundle)
        if args.export:
            export_json(bundle, args.export)
        if args.summary_md:
            write_summary_md(bundle, args.summary_md)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
