#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
量化模块 · 港股双标的 PB 比值轮动引擎（首个策略：中芯国际H / 华虹半导体H）

核心规则（G5 + MA10 两步走）：
  1. R_t = PB(华虹, t) / PB(中芯, t)，MA10_t = 最近 10 个双正常交易日 R 的简单均值。
  2. 3 个标准档位（中芯 : 华虹）：
       档位 0:   0% : 100%  (R <= 0.80)
       档位 1:  50% :  50%  (中枢 1.05)
       档位 2: 100% :   0%  (R >= 1.30)
  3. 两步走：
     - 拉保险栓：估值越线即拉开对应方向保险栓并锁定目标档位（支持跳级）；
       拉开后保留有效直到触发拐头，仅在反向击穿另一侧警戒线时覆盖切换方向。
     - 扣动扳机：必须从次日（t > 拉保险栓日）起检查拐头：
       向上保险栓 + R < MA10 → 发出换仓信号；
       向下保险栓 + R > MA10 → 发出换仓信号。
     - 次日成交 + 复位：信号日后首个双正常交易日（T+1，若任一停牌则顺延）收盘成交，
       单边 0.20%、双边 0.40% 按实际换手比例逐笔实扣，成交后保险栓复位清零。
  4. 停牌处理：单只停牌（volume <= 0 或缺价）日跳过，不纳入 MA10 与状态更新。

数据源：
  - PB：优先理杏仁（LIXINGER_TOKEN，hk/company/fundamental/non_financial），
        无 token 时自动降级到百度股市通（akshare stock_hk_valuation_baidu）。
  - 前复权收盘价与成交量：腾讯财经港股前复权日线（与 tech_ingest / t_daily 一致）。

用法：
  python3 quant_rotation.py --selftest                    # 离线单测（覆盖全部边界规则）
  python3 quant_rotation.py --backtest                    # 拉数入库并运行 2018-01-03 起回测
  python3 quant_rotation.py --backtest --pb-source baidu  # 强制用百度股市通 PB
  python3 quant_rotation.py --backtest --no-fetch         # 仅用本地 data/quant.db 重跑回测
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

# 默认配对配置：中芯国际H (A) vs 华虹半导体H (B)，R = PB_B / PB_A
DEFAULT_PAIR = {
    "id": "smic_hh",
    "name": "中芯国际H / 华虹半导体H 轮动",
    "code_a": "00981.HK",
    "name_a": "中芯国际",
    "code_b": "01347.HK",
    "name_b": "华虹半导体",
    "th_low": 0.80,
    "th_mid": 1.05,
    "th_high": 1.30,
    "ma_window": 10,
    "one_way_fee": 0.0020,  # 单边 0.20%，双边 0.40%
    "start_date": "2018-01-03",
    "fetch_start": "2014-10-15",
}

# 档位对应的目标权重：(w_a=中芯权重, w_b=华虹权重)
TIER_WEIGHTS = {
    0: (0.0, 1.0),
    1: (0.5, 0.5),
    2: (1.0, 0.0),
}
TIER_LABELS = {
    0: "档位0 (0%中芯:100%华虹)",
    1: "档位1 (50%中芯:50%华虹)",
    2: "档位2 (100%中芯:0%华虹)",
}


# ==================== 数据库 ====================
def init_db(db_path=DB_PATH):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hk_daily (
            code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            close_qfq REAL,
            volume REAL,
            pb REAL,
            pb_source TEXT,
            updated_at TEXT,
            PRIMARY KEY (code, trade_date)
        )
        """
    )
    conn.commit()
    return conn


def upsert_price_rows(conn, code, df):
    now = datetime.now(CN_TZ).isoformat(timespec="seconds")
    rows = [
        (code, str(r["trade_date"]), float(r["close_qfq"]), float(r["volume"]), now)
        for _, r in df.iterrows()
    ]
    conn.executemany(
        """
        INSERT INTO hk_daily (code, trade_date, close_qfq, volume, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(code, trade_date) DO UPDATE SET
            close_qfq = excluded.close_qfq,
            volume = excluded.volume,
            updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()


def upsert_pb_rows(conn, code, df, source):
    now = datetime.now(CN_TZ).isoformat(timespec="seconds")
    rows = [
        (code, str(r["trade_date"]), float(r["pb"]), source, now)
        for _, r in df.iterrows()
    ]
    conn.executemany(
        """
        INSERT INTO hk_daily (code, trade_date, pb, pb_source, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(code, trade_date) DO UPDATE SET
            pb = excluded.pb,
            pb_source = excluded.pb_source,
            updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()


def load_pair_from_db(conn, code_a, code_b):
    sql = """
        SELECT
            a.trade_date,
            a.close_qfq AS close_a,
            a.volume    AS vol_a,
            a.pb        AS pb_a,
            a.pb_source AS pb_src_a,
            b.close_qfq AS close_b,
            b.volume    AS vol_b,
            b.pb        AS pb_b,
            b.pb_source AS pb_src_b
        FROM hk_daily a
        INNER JOIN hk_daily b ON a.trade_date = b.trade_date
        WHERE a.code = ? AND b.code = ?
        ORDER BY a.trade_date ASC
    """
    return pd.read_sql_query(sql, conn, params=(code_a, code_b))


# ==================== 数据抓取 ====================
def _bare_hk(code):
    return code.split(".")[0].lstrip("0").zfill(5)


def fetch_hk_kline_tencent(code, start_date="2014-10-15", end_date=None):
    """分年拉取腾讯财经港股前复权日线（含成交量，用于判定停牌）。"""
    bare = _bare_hk(code)
    ed = end_date or datetime.now(CN_TZ).strftime("%Y-%m-%d")
    y0, y1 = int(start_date[:4]), int(ed[:4])
    rows = {}
    for y in range(y0, y1 + 1):
        sd_y = max(start_date, f"{y}-01-01")
        ed_y = min(ed, f"{y}-12-31")
        if sd_y > ed_y:
            continue
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=hk{bare},day,{sd_y},{ed_y},640,qfq"
        req = Request(url, headers={"User-Agent": UA})
        with urlopen(req, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        inner = (data.get("data") or {}).get(f"hk{bare}") or {}
        kline = inner.get("qfqday") or inner.get("day") or []
        for item in kline:
            if len(item) < 6:
                continue
            try:
                d_str = str(item[0])[:10]
                close_v = float(item[2])
                vol_v = float(item[5])
                if close_v > 0:
                    rows[d_str] = (close_v, vol_v)
            except (ValueError, TypeError):
                continue
        time.sleep(0.15)
    if not rows:
        raise RuntimeError(f"腾讯财经未返回 {code} 行情数据")
    df = pd.DataFrame(
        [{"trade_date": k, "close_qfq": v[0], "volume": v[1]} for k, v in sorted(rows.items())]
    )
    return df


def fetch_pb_lixinger(code, start_date="2014-10-15", end_date=None, token=None):
    """从理杏仁拉取港股非金融公司每日 PB（按不超过 9 年分段）。"""
    tok = token or os.environ.get("LIXINGER_TOKEN")
    if not tok:
        raise RuntimeError("未设置 LIXINGER_TOKEN")
    bare = _bare_hk(code)
    url = "https://open.lixinger.com/api/hk/company/fundamental/non_financial"
    headers = {"Content-Type": "application/json", "Accept-Encoding": "gzip", "User-Agent": UA}

    d_start = date.fromisoformat(start_date)
    d_end = date.fromisoformat(end_date) if end_date else datetime.now(CN_TZ).date()
    rows = {}
    cur = d_start
    while cur <= d_end:
        seg_end = min(d_end, date(cur.year + 8, 12, 31))
        body = {
            "token": tok,
            "stockCodes": [bare],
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
            raise RuntimeError(f"理杏仁返回错误: {res}")
        for item in res.get("data") or []:
            d_str = str(item.get("date", ""))[:10]
            pb = item.get("pb")
            if d_str and pb is not None and math.isfinite(float(pb)) and float(pb) > 0:
                rows[d_str] = float(pb)
        cur = seg_end + timedelta(days=1)
        time.sleep(0.2)
    if not rows:
        raise RuntimeError(f"理杏仁未返回 {code} 的 PB 数据")
    return pd.DataFrame([{"trade_date": k, "pb": v} for k, v in sorted(rows.items())])


def fetch_pb_eniu(code):
    """通过 akshare 亿牛网拉取港股全部历史每日 PB（零 Token）。"""
    import akshare as ak

    bare = _bare_hk(code)
    df = ak.stock_hk_indicator_eniu(symbol=f"hk{bare}", indicator="市净率")
    if df is None or df.empty:
        raise RuntimeError(f"亿牛网未返回 {code} 的 PB 数据")
    dcol = next((c for c in df.columns if "date" in str(c).lower()), df.columns[0])
    vcol = next((c for c in df.columns if "pb" in str(c).lower()), df.columns[1])
    out = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(df[dcol]).dt.strftime("%Y-%m-%d"),
            "pb": pd.to_numeric(df[vcol], errors="coerce"),
        }
    )
    out = out.dropna()
    out = out[out["pb"] > 0].drop_duplicates("trade_date").sort_values("trade_date").reset_index(drop=True)
    return out


def fetch_pb_baidu(code):
    """通过 akshare 百度股市通拉取港股全部历史每日 PB（零 Token）。"""
    import akshare as ak

    bare = _bare_hk(code)
    df = ak.stock_hk_valuation_baidu(symbol=bare, indicator="市净率", period="全部")
    if df is None or df.empty:
        raise RuntimeError(f"百度股市通未返回 {code} 的 PB 数据")
    out = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d"),
            "pb": pd.to_numeric(df["value"], errors="coerce"),
        }
    )
    out = out.dropna()
    out = out[out["pb"] > 0].drop_duplicates("trade_date").sort_values("trade_date").reset_index(drop=True)
    return out


def get_latest_pb_date(conn, code):
    row = conn.execute(
        "SELECT MAX(trade_date) FROM hk_daily WHERE code = ? AND pb IS NOT NULL", (code,)
    ).fetchone()
    return row[0] if row and row[0] else None


def get_latest_price_date(conn, code):
    row = conn.execute(
        "SELECT MAX(trade_date) FROM hk_daily WHERE code = ? AND close_qfq IS NOT NULL", (code,)
    ).fetchone()
    return row[0] if row and row[0] else None


def sync_data(conn, cfg, pb_source="auto", full_refresh=False):
    """拉取两只港股的前复权行情和 PB 并落库（已有历史时增量补近 45 天；行情因前复权每次全量重拉）。"""
    for code, name in [(cfg["code_a"], cfg["name_a"]), (cfg["code_b"], cfg["name_b"])]:
        # 腾讯财经前复权日线：除权会影响历史前复权基数，每次拉全量（2 只股仅需约 3 秒）
        print(f"[行情] 腾讯财经拉取 {name} ({code}) 前复权日线...")
        kdf = fetch_hk_kline_tencent(code, start_date=cfg["fetch_start"])
        upsert_price_rows(conn, code, kdf)
        print(f"       入库 {len(kdf)} 条 ({kdf['trade_date'].iloc[0]} ~ {kdf['trade_date'].iloc[-1]})")

        if pb_source == "lixinger":
            order = ["lixinger"]
        elif pb_source == "eniu":
            order = ["eniu"]
        elif pb_source == "baidu":
            order = ["baidu"]
        else:
            order = (["lixinger"] if os.environ.get("LIXINGER_TOKEN") else []) + ["eniu", "baidu"]

        pb_start = cfg["fetch_start"]
        if not full_refresh:
            last_pb = get_latest_pb_date(conn, code)
            if last_pb:
                pb_start = (date.fromisoformat(last_pb) - timedelta(days=45)).isoformat()

        last_err = None
        for src in order:
            try:
                if src == "lixinger":
                    print(f"[PB]   理杏仁拉取 {name} ({code}) 每日 PB（起点 {pb_start}）...")
                    pdf = fetch_pb_lixinger(code, start_date=pb_start)
                elif src == "eniu":
                    print(f"[PB]   亿牛网(akshare)拉取 {name} ({code}) 每日 PB...")
                    pdf = fetch_pb_eniu(code)
                else:
                    print(f"[PB]   百度股市通(akshare)拉取 {name} ({code}) 每日 PB...")
                    pdf = fetch_pb_baidu(code)
                upsert_pb_rows(conn, code, pdf, src)
                print(f"       入库 {len(pdf)} 条 ({pdf['trade_date'].iloc[0]} ~ {pdf['trade_date'].iloc[-1]})")
                last_err = None
                break
            except Exception as e:
                print(f"       [{src}] 失败: {type(e).__name__}: {e}")
                last_err = e
        if last_err is not None:
            raise last_err


# ==================== 核心策略状态机与回测 ====================
def initial_tier_from_r(r_val, th_low, th_high):
    if r_val <= th_low:
        return 0
    if r_val >= th_high:
        return 2
    return 1


def run_rotation_backtest(
    df_raw,
    cfg=None,
    init_tier=None,
    init_safety_dir=None,
    init_target_tier=None,
    use_ma=True,
):
    """
    运行 PB 比值轮动策略与净值回测。
      use_ma=True : 两步走（估值越线拉保险栓 + 次日起 MA10 拐头触发）
      use_ma=False: 纯阈值对照版（估值越线当日收盘即发信号，T+1 收盘成交，不含 MA10 过滤）

    df_raw 需包含列：trade_date, close_a, vol_a, pb_a, close_b, vol_b, pb_b
    """
    cfg = {**DEFAULT_PAIR, **(cfg or {})}
    th_low = cfg["th_low"]
    th_mid = cfg["th_mid"]
    th_high = cfg["th_high"]
    ma_w = cfg["ma_window"]
    one_way_fee = cfg["one_way_fee"]
    start_date = cfg["start_date"]

    df = df_raw.copy()
    df["trade_date"] = df["trade_date"].astype(str)
    df = df.sort_values("trade_date").drop_duplicates("trade_date").reset_index(drop=True)

    # 判定双正常交易日（双边有收盘价、有 PB、且双边成交量 > 0）
    valid_mask = (
        df["close_a"].notna()
        & (df["close_a"] > 0)
        & df["close_b"].notna()
        & (df["close_b"] > 0)
        & df["pb_a"].notna()
        & (df["pb_a"] > 0)
        & df["pb_b"].notna()
        & (df["pb_b"] > 0)
        & df["vol_a"].notna()
        & (df["vol_a"] > 0)
        & df["vol_b"].notna()
        & (df["vol_b"] > 0)
    )
    valid = df[valid_mask].copy().reset_index(drop=True)
    if valid.empty:
        raise RuntimeError("没有可用的双正常交易日数据")

    valid["r"] = valid["pb_b"] / valid["pb_a"]
    valid["ma10"] = valid["r"].rolling(ma_w, min_periods=ma_w).mean()

    # 截取回测区间（要求 >= start_date 且已有完整 MA10）
    bt = valid[(valid["trade_date"] >= start_date) & valid["ma10"].notna()].copy().reset_index(drop=True)
    if bt.empty:
        raise RuntimeError(f"在 {start_date} 之后没有足够数据计算 MA{ma_w}")

    # 初始档位
    first_r = float(bt.loc[0, "r"])
    tier = initial_tier_from_r(first_r, th_low, th_high) if init_tier is None else int(init_tier)
    safety_dir = init_safety_dir
    target_tier = init_target_tier
    armed_idx = -1 if safety_dir is not None else None

    # 待执行指令（信号发出后在下一个双正常交易日收盘执行）
    pending = None  # dict: {signal_date, from_tier, to_tier, signal_r, signal_ma10, armed_date}

    # 组合净值与份额跟踪（初始净值 1.0）
    w_a0, w_b0 = TIER_WEIGHTS[tier]
    p_a0 = float(bt.loc[0, "close_a"])
    p_b0 = float(bt.loc[0, "close_b"])
    shares_a = w_a0 / p_a0
    shares_b = w_b0 / p_b0

    nav_list = []
    daily_records = []
    trades = []

    for i, row in bt.iterrows():
        d = row["trade_date"]
        p_a = float(row["close_a"])
        p_b = float(row["close_b"])
        r_val = float(row["r"])
        ma_val = float(row["ma10"])

        # 当前收盘前市值（按当日收盘价估值）
        val_a = shares_a * p_a
        val_b = shares_b * p_b
        nav_before = val_a + val_b

        executed_today = False
        trade_fee = 0.0
        action_note = ""

        # ---------- 第三步：若昨日有待执行信号，今天（T+1 双正常交易日）收盘成交并复位 ----------
        if pending is not None:
            new_tier = pending["to_tier"]
            tw_a, tw_b = TIER_WEIGHTS[new_tier]
            cur_wa = val_a / nav_before if nav_before > 0 else 0.0
            cur_wb = val_b / nav_before if nav_before > 0 else 0.0

            # 单边换手比例 = 0.5 * (|Δw_a| + |Δw_b|)；卖出一边 + 买入一边 → 总费率 = 2 * one_way_fee * turnover
            turnover = 0.5 * (abs(tw_a - cur_wa) + abs(tw_b - cur_wb))
            fee_rate = 2.0 * one_way_fee * turnover
            trade_fee = nav_before * fee_rate
            nav_after = nav_before - trade_fee

            shares_a = (nav_after * tw_a) / p_a
            shares_b = (nav_after * tw_b) / p_b

            trades.append(
                {
                    "trade_no": len(trades) + 1,
                    "armed_date": pending["armed_date"],
                    "signal_date": pending["signal_date"],
                    "exec_date": d,
                    "from_tier": pending["from_tier"],
                    "to_tier": new_tier,
                    "direction": "换中芯" if new_tier > pending["from_tier"] else "换华虹",
                    "signal_r": round(pending["signal_r"], 4),
                    "signal_ma10": round(pending["signal_ma10"], 4),
                    "exec_r": round(r_val, 4),
                    "exec_close_a": round(p_a, 4),
                    "exec_close_b": round(p_b, 4),
                    "turnover": round(turnover, 4),
                    "fee_pct": round(fee_rate * 100.0, 4),
                    "nav_after": round(nav_after, 4),
                }
            )
            action_note = f"执行调仓: 档位{pending['from_tier']}→档位{new_tier}"
            tier = new_tier
            # 调仓完成后，保险栓复位清零
            safety_dir = None
            target_tier = None
            armed_idx = None
            armed_date_str = None
            pending = None
            executed_today = True
        else:
            nav_after = nav_before

        # 记录当前 armed_date 方便追踪
        if i == 0 and safety_dir is not None:
            armed_date_str = d
        elif safety_dir is None:
            armed_date_str = None

        # ---------- 第一步 & 第二步：信号判定 ----------
        signal_today = False
        if use_ma:
            # 第一步：估值越线 → 拉保险栓（或跳级 / 反向击穿覆盖）
            if tier == 0:
                if r_val >= th_high:
                    if safety_dir != "up":
                        safety_dir, target_tier, armed_idx, armed_date_str = "up", 2, i, d
                    else:
                        target_tier = 2  # 跳级升级为档位 2
                elif r_val >= th_mid:
                    if safety_dir != "up":
                        safety_dir, target_tier, armed_idx, armed_date_str = "up", 1, i, d
            elif tier == 1:
                if r_val >= th_high:
                    if safety_dir != "up":
                        safety_dir, target_tier, armed_idx, armed_date_str = "up", 2, i, d
                elif r_val <= th_low:
                    if safety_dir != "down":
                        safety_dir, target_tier, armed_idx, armed_date_str = "down", 0, i, d
            elif tier == 2:
                if r_val <= th_low:
                    if safety_dir != "down":
                        safety_dir, target_tier, armed_idx, armed_date_str = "down", 0, i, d
                    else:
                        target_tier = 0  # 跳级升级为档位 0
                elif r_val <= th_mid:
                    if safety_dir != "down":
                        safety_dir, target_tier, armed_idx, armed_date_str = "down", 1, i, d

            # 第二步：均线拐头 → 扣动扳机（严格要求 i > armed_idx，即次日起才检查）
            if safety_dir is not None and armed_idx is not None and i > armed_idx:
                if safety_dir == "up" and r_val < ma_val:
                    signal_today = True
                elif safety_dir == "down" and r_val > ma_val:
                    signal_today = True
        else:
            # 纯阈值对照版（无 MA10）：估值越线当日收盘即发出换仓信号，T+1 收盘成交
            direct_target = None
            if tier == 0:
                if r_val >= th_high:
                    direct_target = 2
                elif r_val >= th_mid:
                    direct_target = 1
            elif tier == 1:
                if r_val >= th_high:
                    direct_target = 2
                elif r_val <= th_low:
                    direct_target = 0
            elif tier == 2:
                if r_val <= th_low:
                    direct_target = 0
                elif r_val <= th_mid:
                    direct_target = 1
            if direct_target is not None:
                target_tier = direct_target
                armed_date_str = d
                signal_today = True

        if signal_today:
            pending = {
                "armed_date": armed_date_str,
                "signal_date": d,
                "from_tier": tier,
                "to_tier": target_tier,
                "signal_r": r_val,
                "signal_ma10": ma_val,
            }
            action_note = (action_note + "；" if action_note else "") + f"发出信号→明日调至档位{target_tier}"

        nav_list.append(nav_after)
        daily_records.append(
            {
                "trade_date": d,
                "close_a": p_a,
                "close_b": p_b,
                "pb_a": float(row["pb_a"]),
                "pb_b": float(row["pb_b"]),
                "r": r_val,
                "ma10": ma_val,
                "tier": tier,
                "safety_dir": safety_dir,
                "target_tier": target_tier,
                "signal_today": signal_today,
                "executed_today": executed_today,
                "nav": nav_after,
                "nav_a": p_a / p_a0,
                "nav_b": p_b / p_b0,
                "action_note": action_note,
            }
        )

    res_df = pd.DataFrame(daily_records)
    metrics = compute_metrics(res_df, trades)
    # 直接从状态机变量构造最新状态，避免 pandas DataFrame 把 None 转成 float NaN
    last_rec = daily_records[-1]
    latest = {
        **last_rec,
        "tier": int(tier),
        "safety_dir": safety_dir,
        "target_tier": int(target_tier) if target_tier is not None else None,
        "armed_date": armed_date_str,
        "pending_next_day": pending,
    }
    return {
        "cfg": cfg,
        "daily": res_df,
        "trades": trades,
        "metrics": metrics,
        "latest": latest,
        "skipped_days": int(len(df[df["trade_date"] >= start_date]) - len(bt)),
    }


def _calc_stats(nav_series, dates):
    nav = np.asarray(nav_series, dtype=float)
    rets = pd.Series(nav).pct_change().dropna()
    n_days = len(nav)
    total_ret = nav[-1] / nav[0] - 1.0
    # 日历年化与 252 交易日年化
    d0 = date.fromisoformat(str(dates.iloc[0]))
    d1 = date.fromisoformat(str(dates.iloc[-1]))
    cal_years = max((d1 - d0).days / 365.25, 1e-6)
    cagr_cal = (nav[-1] / nav[0]) ** (1.0 / cal_years) - 1.0
    cagr_252 = (nav[-1] / nav[0]) ** (252.0 / max(n_days - 1, 1)) - 1.0
    ann_vol = float(rets.std(ddof=1) * math.sqrt(252.0)) if len(rets) > 1 else 0.0
    sharpe_arith = float((rets.mean() * 252.0) / ann_vol) if ann_vol > 0 else 0.0
    sharpe_cagr = float(cagr_cal / ann_vol) if ann_vol > 0 else 0.0
    peak = np.maximum.accumulate(nav)
    dd = nav / peak - 1.0
    max_dd = float(dd.min())
    return {
        "total_ret": total_ret,
        "cagr_cal": cagr_cal,
        "cagr_252": cagr_252,
        "ann_vol": ann_vol,
        "sharpe_arith": sharpe_arith,
        "sharpe_cagr": sharpe_cagr,
        "max_dd": max_dd,
        "end_nav": float(nav[-1]),
    }


def compute_metrics(res_df, trades):
    strat = _calc_stats(res_df["nav"], res_df["trade_date"])
    bench_a = _calc_stats(res_df["nav_a"], res_df["trade_date"])
    bench_b = _calc_stats(res_df["nav_b"], res_df["trade_date"])
    # 50:50 买入持有基准
    nav_5050 = 0.5 * res_df["nav_a"] + 0.5 * res_df["nav_b"]
    bench_5050 = _calc_stats(nav_5050, res_df["trade_date"])
    return {
        "start_date": str(res_df["trade_date"].iloc[0]),
        "end_date": str(res_df["trade_date"].iloc[-1]),
        "trading_days": int(len(res_df)),
        "trade_count": int(len(trades)),
        "strategy": strat,
        "bench_a": bench_a,
        "bench_b": bench_b,
        "bench_5050": bench_5050,
    }


def attach_no_ma_baseline(res, df_raw):
    """附带不含 MA10 因子的纯阈值对照回测结果，便于直接对比 MA10 过滤的增益。"""
    res_no_ma = run_rotation_backtest(df_raw, cfg=res["cfg"], use_ma=False)
    st = {**res_no_ma["metrics"]["strategy"], "trade_count": res_no_ma["metrics"]["trade_count"]}
    res["metrics"]["no_ma"] = st
    res["no_ma_nav"] = res_no_ma["daily"]["nav"].tolist()
    res["no_ma_trades"] = res_no_ma["trades"]
    return res


def print_report(result):
    m = result["metrics"]
    cfg = result["cfg"]
    s = m["strategy"]
    ba = m["bench_a"]
    bb = m["bench_b"]
    b50 = m["bench_5050"]

    print("\n" + "=" * 76)
    print(f"策略回测报告：{cfg['name']}")
    print(f"回测区间：{m['start_date']} ~ {m['end_date']}（共 {m['trading_days']} 个双正常交易日，跳过停牌/缺数 {result['skipped_days']} 日）")
    print(f"交易成本：单边 {cfg['one_way_fee']*100:.2f}% / 双边 {cfg['one_way_fee']*200:.2f}%（T+1 收盘成交）")
    print("-" * 76)
    hdr = f"{'组合':<18} {'期末净值':>9} {'累计收益':>10} {'年化(日历)':>10} {'年化波动':>9} {'夏普(算术)':>10} {'夏普(CAGR)':>10} {'最大回撤':>9}"
    print(hdr)
    rows_show = [("轮动策略(含MA10)", s)]
    if m.get("no_ma"):
        rows_show.append((f"纯阈值(无MA10,{m['no_ma']['trade_count']}笔)", m["no_ma"]))
    rows_show += [
        (f"单持{cfg['name_a']}", ba),
        (f"单持{cfg['name_b']}", bb),
        ("50:50持有", b50),
    ]
    for label, st in rows_show:
        print(
            f"{label:<16} {st['end_nav']:>9.3f} {st['total_ret']*100:>9.2f}% "
            f"{st['cagr_cal']*100:>9.2f}% {st['ann_vol']*100:>8.2f}% "
            f"{st['sharpe_arith']:>10.3f} {st['sharpe_cagr']:>10.3f} {st['max_dd']*100:>8.2f}%"
        )
    print("-" * 76)
    print(f"历史换仓明细（共 {m['trade_count']} 笔）：")
    print(f"{'#':>2} {'拉栓日':<10} {'信号日':<10} {'成交日':<10} {'变动':<8} {'信号R':>7} {'MA10':>7} {'换手':>6} {'扣费%':>6} {'成交后净值':>10}")
    for t in result["trades"]:
        chg = f"{t['from_tier']}→{t['to_tier']}"
        print(
            f"{t['trade_no']:>2} {str(t['armed_date'] or '-'):<10} {t['signal_date']:<10} {t['exec_date']:<10} "
            f"{chg:<8} {t['signal_r']:>7.4f} {t['signal_ma10']:>7.4f} "
            f"{t['turnover']*100:>5.1f}% {t['fee_pct']:>5.2f}% {t['nav_after']:>10.4f}"
        )
    print("-" * 76)
    lat = result["latest"]
    s_txt = "无警戒" if not lat["safety_dir"] else f"{'向上' if lat['safety_dir']=='up' else '向下'}保险栓 → 目标档位{lat['target_tier']}"
    print(
        f"最新状态 ({lat['trade_date']})："
        f"中芯PB={lat['pb_a']:.4f}，华虹PB={lat['pb_b']:.4f}，R={lat['r']:.4f}，MA10={lat['ma10']:.4f}"
    )
    print(f"当前持仓：{TIER_LABELS[lat['tier']]} | 保险栓：{s_txt}")
    if lat["pending_next_day"]:
        p = lat["pending_next_day"]
        print(f"明日指令：T+1 收盘调仓至 {TIER_LABELS[p['to_tier']]}（信号日 {p['signal_date']}）")
    print("=" * 76 + "\n")


# ==================== 离线自检 ====================
def run_selftest():
    """验证全部 5 条关键边界规则（不联网）。"""
    dates = pd.bdate_range("2020-01-01", periods=25).strftime("%Y-%m-%d").tolist()
    # 构造场景：
    # 0..9: R = 0.75（档位 0，MA10 = 0.75）
    # 10:   R = 1.10 → 拉开向上保险栓 (target=1)，当日 R > MA10 不触发
    # 11:   R = 1.02（掉回 1.05 内侧）且假设 MA10 ≈ 0.812 → 仍在 MA10 上方，保险栓保留！
    # 12:   R = 0.78（跌破 MA10）→ 触发换仓至档位 1！
    # 13:   T+1 停牌（vol_b = 0）→ 顺延！
    # 14:   恢复交易 → 执行档位 0 → 1，单边 0.20% × 2 × 0.5 = 0.20% 扣费，并复位保险栓
    # 15:   R = 1.35 → 在档位 1 拉开向上保险栓 (target=2)
    # 16:   R = 0.75 → 未触发向上拐头却反向击穿 0.80 → 覆盖为向下保险栓 (target=0)，且当日不触发
    # 17:   R = 0.95 → 若 > MA10 则触发换仓至档位 0
    r_seq = [0.75] * 10 + [1.10, 1.02, 0.78, 0.78, 0.85, 1.35, 0.75, 1.15] + [1.00] * 7
    rows = []
    for i, (d, r) in enumerate(zip(dates, r_seq)):
        vol_b = 0.0 if i == 13 else 1000.0
        rows.append(
            {
                "trade_date": d,
                "close_a": 10.0,
                "vol_a": 1000.0,
                "pb_a": 1.0,
                "close_b": 10.0,
                "vol_b": vol_b,
                "pb_b": r,
            }
        )
    df = pd.DataFrame(rows)
    cfg = {**DEFAULT_PAIR, "start_date": dates[9]}
    res = run_rotation_backtest(df, cfg=cfg)
    trades = res["trades"]

    assert len(trades) >= 2, f"预期至少 2 笔交易，实际 {len(trades)}"
    # 第 1 笔：验证掉回 1.05 内侧后保留保险栓并触发，且因 i=13 停牌顺延至 i=14 执行
    t1 = trades[0]
    assert t1["signal_date"] == dates[12], f"信号日应为 {dates[12]}，实际 {t1['signal_date']}"
    assert t1["exec_date"] == dates[14], f"因停牌顺延，成交日应为 {dates[14]}，实际 {t1['exec_date']}"
    assert t1["from_tier"] == 0 and t1["to_tier"] == 1
    assert abs(t1["fee_pct"] - 0.20) < 1e-6, f"半仓换手双边费率应为 0.20%，实际 {t1['fee_pct']}%"

    # 第 2 笔：验证反向击穿 0.80 覆盖向上保险栓，且当日不触发、次日触发
    t2 = trades[1]
    assert t2["armed_date"] == dates[16], f"反向覆盖拉栓日应为 {dates[16]}，实际 {t2['armed_date']}"
    assert t2["signal_date"] == dates[17], f"应次日 {dates[17]} 触发，实际 {t2['signal_date']}"
    assert t2["from_tier"] == 1 and t2["to_tier"] == 0

    # 校验最新状态无 NaN，且附带无 MA10 对照并导出无报错
    attach_no_ma_baseline(res, df)
    assert res["metrics"].get("no_ma") is not None and len(res["no_ma_nav"]) == len(res["daily"])
    assert res["latest"]["safety_dir"] is None, f"预期末尾无警戒，实际 {res['latest']['safety_dir']!r}"
    assert res["latest"]["target_tier"] is None, f"预期末尾 target_tier 为 None，实际 {res['latest']['target_tier']!r}"
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        export_json(res, os.path.join(td, "smic_hh.json"))
        write_summary_md(res, os.path.join(td, "summary.md"))

    print("[selftest] 全部边界规则校验通过 ✓（保险栓保留、停牌跳过与顺延、反向覆盖、次日拐头、费用实扣、无MA10对照、导出无 NaN）")


def export_json(result, out_path):
    """导出静态 JSON 供后续量化前端页面读取。"""
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    df = result["daily"]
    lat = result["latest"]
    series_obj = {
        "dates": df["trade_date"].tolist(),
        "r": [round(float(x), 4) for x in df["r"]],
        "ma10": [round(float(x), 4) for x in df["ma10"]],
        "pb_a": [round(float(x), 4) for x in df["pb_a"]],
        "pb_b": [round(float(x), 4) for x in df["pb_b"]],
        "close_a": [round(float(x), 4) for x in df["close_a"]],
        "close_b": [round(float(x), 4) for x in df["close_b"]],
        "tier": [int(x) for x in df["tier"]],
        "nav": [round(float(x), 4) for x in df["nav"]],
        "nav_a": [round(float(x), 4) for x in df["nav_a"]],
        "nav_b": [round(float(x), 4) for x in df["nav_b"]],
    }
    if result.get("no_ma_nav"):
        series_obj["nav_no_ma"] = [round(float(x), 4) for x in result["no_ma_nav"]]
    payload = {
        "updated_at": datetime.now(CN_TZ).isoformat(timespec="seconds"),
        "cfg": result["cfg"],
        "metrics": result["metrics"],
        "latest": {
            "trade_date": str(lat["trade_date"]),
            "close_a": round(float(lat["close_a"]), 4),
            "close_b": round(float(lat["close_b"]), 4),
            "pb_a": round(float(lat["pb_a"]), 4),
            "pb_b": round(float(lat["pb_b"]), 4),
            "r": round(float(lat["r"]), 4),
            "ma10": round(float(lat["ma10"]), 4),
            "tier": int(lat["tier"]),
            "tier_label": TIER_LABELS[int(lat["tier"])],
            "safety_dir": lat["safety_dir"],
            "target_tier": int(lat["target_tier"]) if lat["target_tier"] is not None else None,
            "armed_date": lat.get("armed_date"),
            "pending_next_day": lat["pending_next_day"],
        },
        "trades": result["trades"],
        "trades_no_ma": result.get("no_ma_trades", []),
        "series": series_obj,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[导出] 已写入 {out_path} ({os.path.getsize(out_path) / 1024:.1f} KB)")


def write_summary_md(result, md_path):
    """生成 Markdown 回测报告（可直接输出到 GitHub Actions Step Summary）。"""
    m = result["metrics"]
    cfg = result["cfg"]
    lat = result["latest"]
    s_txt = "无警戒" if not lat["safety_dir"] else f"{'向上' if lat['safety_dir']=='up' else '向下'}保险栓 → 目标档位{lat['target_tier']}"
    lines = [
        f"## 量化回测报告：{cfg['name']}",
        "",
        f"- **回测区间**：`{m['start_date']}` ~ `{m['end_date']}`（共 {m['trading_days']} 个双正常交易日，跳过停牌/缺数 {result['skipped_days']} 日）",
        f"- **交易成本**：单边 `{cfg['one_way_fee']*100:.2f}%` / 双边 `{cfg['one_way_fee']*200:.2f}%`（T+1 收盘成交，按实际换手逐笔实扣）",
        f"- **最新状态**（`{lat['trade_date']}`）：中芯 PB `{lat['pb_a']:.4f}`，华虹 PB `{lat['pb_b']:.4f}`，**R = `{lat['r']:.4f}`**，**MA10 = `{lat['ma10']:.4f}`**",
        f"- **当前持仓**：**{TIER_LABELS[int(lat['tier'])]}** ｜ **保险栓**：{s_txt}",
    ]
    if lat["pending_next_day"]:
        p = lat["pending_next_day"]
        lines.append(f"- **明日指令**：T+1 收盘调仓至 **{TIER_LABELS[int(p['to_tier'])]}**（信号日 `{p['signal_date']}`）")
    lines += [
        "",
        "### 收益与风险对比",
        "| 组合 | 期末净值 | 累计收益 | 年化(日历) | 年化波动 | 夏普(算术) | 夏普(CAGR) | 最大回撤 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    md_rows = [("**轮动策略(含MA10)**", m["strategy"])]
    if m.get("no_ma"):
        md_rows.append((f"纯阈值(无MA10，{m['no_ma']['trade_count']}笔)", m["no_ma"]))
    md_rows += [
        (f"单持{cfg['name_a']}", m["bench_a"]),
        (f"单持{cfg['name_b']}", m["bench_b"]),
        ("50:50持有", m["bench_5050"]),
    ]
    for label, st in md_rows:
        lines.append(
            f"| {label} | {st['end_nav']:.3f} | {st['total_ret']*100:.2f}% | {st['cagr_cal']*100:.2f}% | "
            f"{st['ann_vol']*100:.2f}% | {st['sharpe_arith']:.3f} | {st['sharpe_cagr']:.3f} | {st['max_dd']*100:.2f}% |"
        )
    lines += [
        "",
        f"### 历史换仓明细（共 {m['trade_count']} 笔）",
        "| # | 拉栓日 | 信号日 | 成交日 | 变动 | 信号 R | MA10 | 换手 | 扣费 | 成交后净值 |",
        "|---:|---|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for t in result["trades"]:
        lines.append(
            f"| {t['trade_no']} | {t['armed_date'] or '-'} | {t['signal_date']} | {t['exec_date']} | "
            f"档位{t['from_tier']}→档位{t['to_tier']} | {t['signal_r']:.4f} | {t['signal_ma10']:.4f} | "
            f"{t['turnover']*100:.1f}% | {t['fee_pct']:.2f}% | {t['nav_after']:.4f} |"
        )
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser(description="中芯国际H / 华虹半导体H PB 比值轮动回测")
    ap.add_argument("--selftest", action="store_true", help="运行离线边界测试")
    ap.add_argument("--backtest", action="store_true", help="运行历史回测")
    ap.add_argument("--no-fetch", action="store_true", help="不联网，仅用本地 data/quant.db")
    ap.add_argument("--full-refresh", action="store_true", help="强制全量重拉 PB 历史")
    ap.add_argument("--pb-source", choices=["auto", "lixinger", "eniu", "baidu"], default="auto")
    ap.add_argument("--start", default=DEFAULT_PAIR["start_date"], help="回测起始日 YYYY-MM-DD")
    ap.add_argument("--export", default="", help="导出 JSON 文件路径（如 quant_api/smic_hh.json）")
    ap.add_argument("--summary-md", default="", help="导出 Markdown 摘要报告路径")
    args = ap.parse_args()

    if args.selftest:
        run_selftest()
        return

    cfg = {**DEFAULT_PAIR, "start_date": args.start}
    conn = init_db(DB_PATH)
    try:
        if not args.no_fetch:
            sync_data(conn, cfg, pb_source=args.pb_source, full_refresh=args.full_refresh)
        df = load_pair_from_db(conn, cfg["code_a"], cfg["code_b"])
        res = run_rotation_backtest(df, cfg=cfg)
        attach_no_ma_baseline(res, df)
        print_report(res)
        if args.export:
            export_json(res, args.export)
        if args.summary_md:
            write_summary_md(res, args.summary_md)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
