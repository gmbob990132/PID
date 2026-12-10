#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
资金·情绪模块（公开版）· 每日盘后采集脚本 → data/flow.db

涵盖 4 个独立子模块（任一子模块失败只记 run_log，绝不阻断其余模块）：
  1. 情绪温度（sentiment）：涨停/跌停/炸板/封板率/最高连板/昨涨停溢价 + 同花顺90行业成交占比(拥挤度)与全市场涨跌家数
  2. 南向资金（southbound）：沪/深港股通每日净流入历史 + 十大活跃成交股（东方财富 datacenter）
  3. 龙虎榜（lhb）：每日上榜个股明细 + 机构净买汇总 + 净买前15只席位明细（东方财富 datacenter）
  4. 衍生品·大宗（derivatives）：四大股指期货(IF/IH/IC/IM)升贴水历史（新浪+腾讯）+ 上交所ETF期权PCR + 大宗交易与机构接盘（东财）

用法：
  python3 flow_ingest.py               # 正常增量采集（首次自动回填历史）
  python3 flow_ingest.py --selftest    # 离线自检（不联网）
"""
import argparse
import json
import os
import sqlite3
import time
import traceback
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.request import Request, urlopen

import pandas as pd

CN_TZ = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "data", "flow.db")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def _now():
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _get_json(url, timeout=20):
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def _num(v, default=0.0):
    try:
        x = float(str(v).replace(",", "").replace("%", "").strip())
        return default if (x != x) else x
    except (TypeError, ValueError):
        return default


# ==================== 数据库 ====================
def init_db(db_path=DB_PATH):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sentiment_daily (
            trade_date TEXT PRIMARY KEY,
            zt_cnt INTEGER,
            dt_cnt INTEGER,
            zb_cnt INTEGER,
            seal_rate REAL,
            max_lb INTEGER,
            prev_zt_cnt INTEGER,
            prev_zt_avg_chg REAL,
            up_cnt INTEGER,
            down_cnt INTEGER,
            total_amt_yi REAL,
            lb_dist_json TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS industry_daily (
            trade_date TEXT NOT NULL,
            name TEXT NOT NULL,
            pct_chg REAL,
            amt_yi REAL,
            net_flow_yi REAL,
            up_cnt INTEGER,
            down_cnt INTEGER,
            amt_share_pct REAL,
            PRIMARY KEY (trade_date, name)
        );
        CREATE TABLE IF NOT EXISTS southbound_daily (
            trade_date TEXT PRIMARY KEY,
            sh_net REAL,
            sz_net REAL,
            total_net REAL,
            sh_buy REAL,
            sh_sell REAL,
            sz_buy REAL,
            sz_sell REAL
        );
        CREATE TABLE IF NOT EXISTS southbound_top10 (
            trade_date TEXT NOT NULL,
            market TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            close_px REAL,
            pct_chg REAL,
            net_buy REAL,
            buy_amt REAL,
            sell_amt REAL,
            PRIMARY KEY (trade_date, market, code)
        );
        CREATE TABLE IF NOT EXISTS lhb_daily (
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            close_px REAL,
            pct_chg REAL,
            net_amt REAL,
            buy_amt REAL,
            sell_amt REAL,
            explain TEXT,
            inst_net REAL,
            inst_buy_cnt INTEGER,
            inst_sell_cnt INTEGER,
            seats_json TEXT,
            PRIMARY KEY (trade_date, code)
        );
        CREATE TABLE IF NOT EXISTS futures_basis (
            trade_date TEXT NOT NULL,
            sym TEXT NOT NULL,
            fut_close REAL,
            spot_close REAL,
            basis_pts REAL,
            basis_pct REAL,
            PRIMARY KEY (trade_date, sym)
        );
        CREATE TABLE IF NOT EXISTS option_pcr (
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            vol_pcr REAL,
            oi_pcr REAL,
            total_vol REAL,
            total_oi REAL,
            PRIMARY KEY (trade_date, code)
        );
        CREATE TABLE IF NOT EXISTS block_trade (
            trade_date TEXT NOT NULL,
            seq INTEGER NOT NULL,
            code TEXT,
            name TEXT,
            deal_px REAL,
            close_px REAL,
            prem_pct REAL,
            deal_amt_wan REAL,
            buyer TEXT,
            seller TEXT,
            is_inst_buy INTEGER,
            PRIMARY KEY (trade_date, seq)
        );
        CREATE TABLE IF NOT EXISTS main_fund_flow (
            trade_date TEXT PRIMARY KEY,
            main_net_yi REAL,
            super_net_yi REAL,
            big_net_yi REAL,
            mid_net_yi REAL,
            small_net_yi REAL,
            main_ratio_pct REAL
        );
        CREATE TABLE IF NOT EXISTS style_index (
            trade_date TEXT NOT NULL,
            sym TEXT NOT NULL,
            close_px REAL,
            pct_chg REAL,
            PRIMARY KEY (trade_date, sym)
        );
        CREATE TABLE IF NOT EXISTS run_log (
            module TEXT PRIMARY KEY,
            last_ok_date TEXT,
            status TEXT,
            message TEXT,
            updated_at TEXT
        );
        """
    )
    conn.commit()
    return conn


def log_run(conn, module, status, last_ok_date=None, message=""):
    old = conn.execute("SELECT last_ok_date FROM run_log WHERE module=?", (module,)).fetchone()
    ok_d = last_ok_date or (old[0] if old else None)
    conn.execute(
        """
        INSERT INTO run_log (module, last_ok_date, status, message, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(module) DO UPDATE SET
            last_ok_date = COALESCE(excluded.last_ok_date, run_log.last_ok_date),
            status = excluded.status,
            message = excluded.message,
            updated_at = excluded.updated_at
        """,
        (module, ok_d, status, str(message)[:300], _now()),
    )
    conn.commit()


def recent_weekdays(n=10):
    """返回截至今日（含）最近 n 个工作日日期字符串 YYYYMMDD（按时间倒序）。"""
    today = datetime.now(CN_TZ).date()
    out = []
    cur = today
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur -= timedelta(days=1)
    return out


# ==================== 模块 1：情绪温度 + 行业拥挤度 ====================
def ingest_sentiment(conn):
    import akshare as ak

    # 1) 寻找最近有涨停池数据的交易日（首次回填近 15 个工作日；之后始终刷新最近 3 个工作日，确保午盘快照在盘后被收盘覆盖）
    existing = {r[0] for r in conn.execute("SELECT trade_date FROM sentiment_daily").fetchall()}
    scan_days = recent_weekdays(15 if len(existing) < 5 else 4)
    latest_td = None

    for idx_d, ymd in enumerate(scan_days):
        td = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
        if idx_d >= 3 and td in existing and latest_td is not None:
            continue
        try:
            df_zt = ak.stock_zt_pool_em(date=ymd)
        except Exception:
            continue
        if df_zt is None or df_zt.empty:
            continue
        if latest_td is None:
            latest_td = td

        zt_cnt = len(df_zt)
        # 连板统计
        lb_col = next((c for c in df_zt.columns if "连板" in str(c)), None)
        lb_dist = defaultdict(int)
        max_lb = 1
        if lb_col:
            for v in df_zt[lb_col]:
                n_lb = max(1, int(_num(v, 1)))
                lb_dist[str(n_lb)] += 1
                if n_lb > max_lb:
                    max_lb = n_lb

        # 炸板池
        zb_cnt = 0
        try:
            df_zb = ak.stock_zt_pool_zbgc_em(date=ymd)
            zb_cnt = 0 if df_zb is None else len(df_zb)
        except Exception:
            pass
        seal_rate = round(zt_cnt / (zt_cnt + zb_cnt) * 100.0, 1) if (zt_cnt + zb_cnt) > 0 else 0.0

        # 跌停池
        dt_cnt = 0
        try:
            df_dt = ak.stock_zt_pool_dtgc_em(date=ymd)
            dt_cnt = 0 if df_dt is None else len(df_dt)
        except Exception:
            pass

        # 昨日涨停今日表现（溢价率）
        prev_zt_cnt, prev_zt_avg = 0, None
        try:
            df_prev = ak.stock_zt_pool_previous_em(date=ymd)
            if df_prev is not None and not df_prev.empty:
                prev_zt_cnt = len(df_prev)
                chg_c = next((c for c in df_prev.columns if "涨跌幅" in str(c)), None)
                if chg_c:
                    vals = pd.to_numeric(df_prev[chg_c], errors="coerce").dropna()
                    if len(vals):
                        prev_zt_avg = round(float(vals.mean()), 2)
        except Exception:
            pass

        conn.execute(
            """
            INSERT INTO sentiment_daily (
                trade_date, zt_cnt, dt_cnt, zb_cnt, seal_rate, max_lb,
                prev_zt_cnt, prev_zt_avg_chg, lb_dist_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date) DO UPDATE SET
                zt_cnt=excluded.zt_cnt, dt_cnt=excluded.dt_cnt, zb_cnt=excluded.zb_cnt,
                seal_rate=excluded.seal_rate, max_lb=excluded.max_lb,
                prev_zt_cnt=excluded.prev_zt_cnt, prev_zt_avg_chg=excluded.prev_zt_avg_chg,
                lb_dist_json=excluded.lb_dist_json, updated_at=excluded.updated_at
            """,
            (td, zt_cnt, dt_cnt, zb_cnt, seal_rate, max_lb, prev_zt_cnt, prev_zt_avg,
             json.dumps(dict(sorted(lb_dist.items(), key=lambda x: int(x[0]))), ensure_ascii=False), _now()),
        )
        conn.commit()
        time.sleep(0.25)

    # 2) 同花顺 90 个行业板块（仅对应最新交易日：全市场涨跌家数 + 成交额占比拥挤度）
    if latest_td:
        try:
            df_ind = ak.stock_board_industry_summary_ths()
            if df_ind is not None and not df_ind.empty:
                tot_amt = sum(_num(x) for x in df_ind["总成交额"])
                up_sum = int(sum(_num(x) for x in df_ind["上涨家数"]))
                dn_sum = int(sum(_num(x) for x in df_ind["下跌家数"]))
                ind_rows = []
                for _, r in df_ind.iterrows():
                    amt = _num(r.get("总成交额"))
                    share = round(amt / tot_amt * 100.0, 2) if tot_amt > 0 else 0.0
                    ind_rows.append((
                        latest_td, str(r.get("板块", "")), round(_num(r.get("涨跌幅")), 2),
                        round(amt, 2), round(_num(r.get("净流入")), 2),
                        int(_num(r.get("上涨家数"))), int(_num(r.get("下跌家数"))), share
                    ))
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO industry_daily
                    (trade_date, name, pct_chg, amt_yi, net_flow_yi, up_cnt, down_cnt, amt_share_pct)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ind_rows,
                )
                conn.execute(
                    "UPDATE sentiment_daily SET up_cnt=?, down_cnt=?, total_amt_yi=? WHERE trade_date=?",
                    (up_sum, dn_sum, round(tot_amt, 1), latest_td),
                )
                conn.commit()
        except Exception as e:
            print(f"  [情绪] 同花顺行业板块获取失败（不阻断）: {e}")

    # 3) 两市主力资金净流入（东方财富 fflow/daykline，近 120 交易日 + 午盘实时）
    try:
        u_ff = (
            "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
            "?lmt=120&klt=101&secid=1.000001&secid2=0.399001"
            "&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57"
        )
        r_ff = _get_json(u_ff, timeout=15)
        ff_rows = []
        for line in ((r_ff.get("data") or {}).get("klines")) or []:
            p = line.split(",")
            if len(p) >= 7:
                ff_rows.append((
                    p[0][:10],
                    round(_num(p[1]) / 1e8, 2),  # 主力净流入(亿)
                    round(_num(p[5]) / 1e8, 2),  # 超大单(亿)
                    round(_num(p[4]) / 1e8, 2),  # 大单(亿)
                    round(_num(p[3]) / 1e8, 2),  # 中单(亿)
                    round(_num(p[2]) / 1e8, 2),  # 小单(亿)
                    round(_num(p[6]), 2),        # 主力净流入占比(%)
                ))
        if ff_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO main_fund_flow VALUES (?, ?, ?, ?, ?, ?, ?)",
                ff_rows,
            )
            conn.commit()
            print(f"  [主力资金] 入库 {len(ff_rows)} 日，最新 {ff_rows[-1][0]} 主力 {ff_rows[-1][1]:+.2f} 亿")
    except Exception as e:
        print(f"  [主力资金] 获取失败（不阻断）: {e}")

    # 4) 大盘股 vs 小盘股风格指数（沪深300/上证50/中证500/中证1000/国证2000，近 1 年历史 + 午盘实时）
    try:
        style_syms = ["sh000300", "sh000016", "sh000905", "sh000852", "sz399303"]
        start_st = (datetime.now(CN_TZ).date() - timedelta(days=400)).isoformat()
        st_rows = []
        for sym in style_syms:
            mp = _fetch_tencent_index(sym, start_st)
            sds = sorted(mp.keys())
            for i_s, d_s in enumerate(sds):
                px = mp[d_s]
                prev_px = mp[sds[i_s - 1]] if i_s > 0 else 0.0
                pct = round((px / prev_px - 1.0) * 100.0, 2) if prev_px > 0 else 0.0
                st_rows.append((d_s, sym, round(px, 2), pct))
        # 叠加腾讯实时行情（确保 12:05 午盘有当日最新涨跌幅）
        req_q = Request("https://qt.gtimg.cn/q=" + ",".join(style_syms), headers={"User-Agent": UA})
        with urlopen(req_q, timeout=12) as rq:
            txt_q = rq.read().decode("gbk", "ignore")
        for line in txt_q.strip().splitlines():
            p = line.split("~")
            if len(p) > 32:
                sym = line.split("=")[0].replace("v_", "").strip()
                d_raw = p[30][:8]
                if len(d_raw) == 8 and d_raw.isdigit():
                    d_iso = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
                    px = _num(p[3])
                    pct = round(_num(p[32]), 2)
                    if px > 0 and sym in style_syms:
                        st_rows.append((d_iso, sym, round(px, 2), pct))
        if st_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO style_index (trade_date, sym, close_px, pct_chg) VALUES (?, ?, ?, ?)",
                st_rows,
            )
            conn.commit()
            print(f"  [大小盘对比] 入库 {len(st_rows)} 条，最新 {max(x[0] for x in st_rows)}")
    except Exception as e:
        print(f"  [大小盘对比] 获取失败（不阻断）: {e}")

    if not latest_td:
        raise RuntimeError("未获取到任何涨停池交易日数据")
    log_run(conn, "sentiment", "ok", latest_td, f"最新情绪日 {latest_td}")
    print(f"[情绪温度] 更新完成，最新交易日 {latest_td}")


# ==================== 模块 2：南向资金（净流入历史 + 十大活跃股） ====================
def ingest_southbound(conn):
    existing = conn.execute("SELECT COUNT(*) FROM southbound_daily").fetchone()[0]
    pages = 3 if existing < 100 else 1  # 每页 500 条 ≈ 250 交易日（沪+深各 1 条），3 页 ≈ 3 年历史
    by_day = defaultdict(dict)
    for pg in range(1, pages + 1):
        u = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get"
            "?reportName=RPT_MUTUAL_DEAL_HISTORY"
            "&columns=TRADE_DATE,MUTUAL_TYPE,NET_DEAL_AMT,BUY_AMT,SELL_AMT"
            "&filter=(MUTUAL_TYPE%20in%20(%22002%22,%22004%22))"
            f"&pageNumber={pg}&pageSize=500&sortColumns=TRADE_DATE&sortTypes=-1"
        )
        res = _get_json(u)
        rows = ((res.get("result") or {}).get("data")) or []
        if not rows:
            break
        for r in rows:
            d = str(r.get("TRADE_DATE", ""))[:10]
            mt = str(r.get("MUTUAL_TYPE", ""))
            # 接口单位为百万港元，除以 100 转换为亿港元
            if d and mt in ("002", "004"):
                by_day[d][mt] = (
                    round(_num(r.get("NET_DEAL_AMT")) / 100.0, 2),
                    round(_num(r.get("BUY_AMT")) / 100.0, 2),
                    round(_num(r.get("SELL_AMT")) / 100.0, 2),
                )
        time.sleep(0.15)

    if not by_day:
        raise RuntimeError("南向资金历史接口返回空")

    sb_rows = []
    for d, m in sorted(by_day.items()):
        sh = m.get("002", (0.0, 0.0, 0.0))
        sz = m.get("004", (0.0, 0.0, 0.0))
        sb_rows.append((d, sh[0], sz[0], round(sh[0] + sz[0], 2), sh[1], sh[2], sz[1], sz[2]))
    conn.executemany(
        """
        INSERT OR REPLACE INTO southbound_daily
        (trade_date, sh_net, sz_net, total_net, sh_buy, sh_sell, sz_buy, sz_sell)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        sb_rows,
    )
    conn.commit()
    latest_td = max(by_day.keys())

    # 叠加东财实时南向净流入（支持 12:05 午盘实时更新当日数据，盘后由历史接口覆盖）
    try:
        r_rt = _get_json(
            "https://push2.eastmoney.com/api/qt/kamt/get?fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55,f56,f62,f63",
            timeout=12,
        )
        rt_d = r_rt.get("data") or {}
        sh_rt = rt_d.get("sh2hk") or {}
        sz_rt = rt_d.get("sz2hk") or {}
        d_sh = str(sh_rt.get("date2") or "")[:10]
        d_sz = str(sz_rt.get("date2") or "")[:10]
        # 只有盘中或当日已有成交（buySellAmt > 0）且日期比历史接口更新时才写入午盘实时值
        if d_sh and d_sh == d_sz and d_sh > latest_td and (_num(sh_rt.get("buySellAmt")) > 0 or _num(sz_rt.get("buySellAmt")) > 0):
            # netBuyAmt 单位为万元，除以 10000 转为亿港元
            sh_n = round(_num(sh_rt.get("netBuyAmt")) / 10000.0, 2)
            sz_n = round(_num(sz_rt.get("netBuyAmt")) / 10000.0, 2)
            tot_n = round(sh_n + sz_n, 2)
            conn.execute(
                "INSERT OR REPLACE INTO southbound_daily (trade_date, sh_net, sz_net, total_net, sh_buy, sh_sell, sz_buy, sz_sell) VALUES (?, ?, ?, ?, NULL, NULL, NULL, NULL)",
                (d_sh, sh_n, sz_n, tot_n),
            )
            conn.commit()
            latest_td = d_sh
            print(f"  [南向午盘实时] {d_sh} 合计 {tot_n:+.2f} 亿港元（沪 {sh_n:+.2f} / 深 {sz_n:+.2f}）")
    except Exception as e:
        print(f"  [南向实时] 获取失败（不阻断）: {e}")

    # 南向十大活跃成交股（拉最近 100 条 ≈ 最近 5 个交易日）
    u_top = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_MUTUAL_TOP10DEAL"
        "&columns=TRADE_DATE,MUTUAL_TYPE,SECURITY_CODE,SECURITY_NAME,CLOSE_PRICE,CHANGE_RATE,NET_BUY_AMT,BUY_AMT,SELL_AMT"
        "&filter=(MUTUAL_TYPE%20in%20(%22002%22,%22004%22))"
        "&pageNumber=1&pageSize=120&sortColumns=TRADE_DATE&sortTypes=-1"
    )
    res_t = _get_json(u_top)
    t_rows = []
    for r in ((res_t.get("result") or {}).get("data")) or []:
        d = str(r.get("TRADE_DATE", ""))[:10]
        mt = "沪港通" if str(r.get("MUTUAL_TYPE")) == "002" else "深港通"
        code = str(r.get("SECURITY_CODE", ""))
        if d and code:
            # 单位为港元，除以 1e8 转为亿港元
            t_rows.append((
                d, mt, code, str(r.get("SECURITY_NAME", "")),
                round(_num(r.get("CLOSE_PRICE")), 2), round(_num(r.get("CHANGE_RATE")), 2),
                round(_num(r.get("NET_BUY_AMT")) / 1e8, 2),
                round(_num(r.get("BUY_AMT")) / 1e8, 2),
                round(_num(r.get("SELL_AMT")) / 1e8, 2),
            ))
    if t_rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO southbound_top10
            (trade_date, market, code, name, close_px, pct_chg, net_buy, buy_amt, sell_amt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            t_rows,
        )
        conn.commit()

    log_run(conn, "southbound", "ok", latest_td, f"入库 {len(sb_rows)} 日，最新 {latest_td}")
    print(f"[南向资金] 入库 {len(sb_rows)} 日 + 活跃股 {len(t_rows)} 条，最新 {latest_td}")


# ==================== 模块 3：龙虎榜（个股明细 + 机构净买 + 重点席位） ====================
def ingest_lhb(conn):
    u = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_DAILYBILLBOARD_DETAILSNEW"
        "&columns=SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,EXPLAIN,CLOSE_PRICE,CHANGE_RATE,BILLBOARD_NET_AMT,BILLBOARD_BUY_AMT,BILLBOARD_SELL_AMT"
        "&pageNumber=1&pageSize=300&sortColumns=TRADE_DATE,BILLBOARD_NET_AMT&sortTypes=-1,-1"
    )
    res = _get_json(u)
    raw_rows = ((res.get("result") or {}).get("data")) or []
    if not raw_rows:
        raise RuntimeError("龙虎榜接口返回空")

    # 机构买卖统计（最近 200 条）
    u_inst = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_ORGANIZATION_TRADE_DETAILS"
        "&columns=TRADE_DATE,SECURITY_CODE,NET_BUY_AMT,BUY_TIMES,SELL_TIMES"
        "&pageNumber=1&pageSize=200&sortColumns=TRADE_DATE,NET_BUY_AMT&sortTypes=-1,-1"
    )
    inst_map = {}
    try:
        r_inst = _get_json(u_inst)
        for x in ((r_inst.get("result") or {}).get("data")) or []:
            k = (str(x.get("TRADE_DATE", ""))[:10], str(x.get("SECURITY_CODE", "")))
            inst_map[k] = (
                round(_num(x.get("NET_BUY_AMT")) / 1e4, 1),  # 万元
                int(_num(x.get("BUY_TIMES"))),
                int(_num(x.get("SELL_TIMES"))),
            )
    except Exception as e:
        print(f"  [龙虎榜] 机构统计拉取失败（不阻断）: {e}")

    # 同一天同一股票可能多理由上榜，保留净买绝对值最大的一条
    dedup = {}
    for r in raw_rows:
        d = str(r.get("TRADE_DATE", ""))[:10]
        code = str(r.get("SECURITY_CODE", ""))
        if not d or not code:
            continue
        net_w = round(_num(r.get("BILLBOARD_NET_AMT")) / 1e4, 1)
        k = (d, code)
        if k not in dedup or abs(net_w) > abs(dedup[k]["net_amt"]):
            dedup[k] = {
                "trade_date": d, "code": code, "name": str(r.get("SECURITY_NAME_ABBR", "")),
                "close_px": round(_num(r.get("CLOSE_PRICE")), 2),
                "pct_chg": round(_num(r.get("CHANGE_RATE")), 2),
                "net_amt": net_w,
                "buy_amt": round(_num(r.get("BILLBOARD_BUY_AMT")) / 1e4, 1),
                "sell_amt": round(_num(r.get("BILLBOARD_SELL_AMT")) / 1e4, 1),
                "explain": str(r.get("EXPLAIN") or ""),
            }

    latest_td = max(k[0] for k in dedup.keys())
    # 只为最新交易日净买绝对值前 15 只个股抓取买卖前五席位（避免过多请求）
    latest_items = sorted([v for v in dedup.values() if v["trade_date"] == latest_td],
                          key=lambda x: abs(x["net_amt"]), reverse=True)[:15]
    seats_by_code = {}
    for it in latest_items:
        sc = it["code"]
        seats = {"buy": [], "sell": []}
        for side, rep in [("buy", "RPT_BILLBOARD_DAILYDETAILSBUY"), ("sell", "RPT_BILLBOARD_DAILYDETAILSSELL")]:
            try:
                us = (
                    f"https://datacenter-web.eastmoney.com/api/data/v1/get?reportName={rep}"
                    f"&columns=OPERATEDEPT_NAME,BUY,SELL,NET"
                    f"&filter=(SECURITY_CODE%3D%22{sc}%22)(TRADE_DATE%3D%27{latest_td}%27)&pageNumber=1&pageSize=5"
                )
                rs = _get_json(us, timeout=12)
                for sx in ((rs.get("result") or {}).get("data")) or []:
                    seats[side].append({
                        "dept": str(sx.get("OPERATEDEPT_NAME", "")),
                        "buy": round(_num(sx.get("BUY")) / 1e4, 1),
                        "sell": round(_num(sx.get("SELL")) / 1e4, 1),
                        "net": round(_num(sx.get("NET")) / 1e4, 1),
                    })
            except Exception:
                pass
        seats_by_code[sc] = seats
        time.sleep(0.08)

    db_rows = []
    for (d, code), v in dedup.items():
        inst = inst_map.get((d, code), (None, 0, 0))
        sj = json.dumps(seats_by_code[code], ensure_ascii=False) if (d == latest_td and code in seats_by_code) else None
        db_rows.append((
            d, code, v["name"], v["close_px"], v["pct_chg"],
            v["net_amt"], v["buy_amt"], v["sell_amt"], v["explain"],
            inst[0], inst[1], inst[2], sj,
        ))
    conn.executemany(
        """
        INSERT INTO lhb_daily (
            trade_date, code, name, close_px, pct_chg, net_amt, buy_amt, sell_amt,
            explain, inst_net, inst_buy_cnt, inst_sell_cnt, seats_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_date, code) DO UPDATE SET
            close_px=excluded.close_px, pct_chg=excluded.pct_chg,
            net_amt=excluded.net_amt, buy_amt=excluded.buy_amt, sell_amt=excluded.sell_amt,
            explain=excluded.explain, inst_net=excluded.inst_net,
            inst_buy_cnt=excluded.inst_buy_cnt, inst_sell_cnt=excluded.inst_sell_cnt,
            seats_json=COALESCE(excluded.seats_json, lhb_daily.seats_json)
        """,
        db_rows,
    )
    conn.commit()
    log_run(conn, "lhb", "ok", latest_td, f"最新 {latest_td}，共 {sum(1 for k in dedup if k[0]==latest_td)} 只上榜")
    print(f"[龙虎榜] 入库 {len(db_rows)} 条，最新 {latest_td}")


# ==================== 模块 4：衍生品（股指期货贴水 + 期权 PCR）与大宗交易 ====================
def _fetch_tencent_index(sym, start_date):
    ed = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    y0, y1 = int(start_date[:4]), int(ed[:4])
    out = {}
    for y in range(y0, y1 + 1):
        sd_y, ed_y = max(start_date, f"{y}-01-01"), min(ed, f"{y}-12-31")
        if sd_y > ed_y:
            continue
        u = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={sym},day,{sd_y},{ed_y},400"
        d = _get_json(u, timeout=20)
        kl = ((d.get("data") or {}).get(sym) or {}).get("day") or []
        for row in kl:
            if len(row) >= 3:
                out[str(row[0])[:10]] = _num(row[2])
        time.sleep(0.08)
    return out


def ingest_derivatives_and_block(conn):
    import akshare as ak

    ok_dates = []

    # 4A) 四大股指期货主力升贴水（近 1.5 年历史）
    try:
        start_d = (datetime.now(CN_TZ).date() - timedelta(days=550)).isoformat()
        pairs = [("IF", "IF0", "sh000300"), ("IH", "IH0", "sh000016"), ("IC", "IC0", "sh000905"), ("IM", "IM0", "sh000852")]
        basis_rows = []
        for sym, fut_code, spot_code in pairs:
            df_f = ak.futures_zh_daily_sina(symbol=fut_code)
            spot_map = _fetch_tencent_index(spot_code, start_d)
            if df_f is None or df_f.empty or not spot_map:
                continue
            df_f["date"] = pd.to_datetime(df_f["date"]).dt.strftime("%Y-%m-%d")
            df_f = df_f[df_f["date"] >= start_d]
            for _, r in df_f.iterrows():
                td = str(r["date"])
                fc = _num(r.get("close"))
                sc = spot_map.get(td, 0.0)
                if fc > 0 and sc > 0:
                    pts = round(fc - sc, 2)
                    pct = round((fc / sc - 1.0) * 100.0, 3)
                    basis_rows.append((td, sym, round(fc, 2), round(sc, 2), pts, pct))
            time.sleep(0.15)
        if basis_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO futures_basis (trade_date, sym, fut_close, spot_close, basis_pts, basis_pct) VALUES (?, ?, ?, ?, ?, ?)",
                basis_rows,
            )
            conn.commit()
            d_max = max(x[0] for x in basis_rows)
            ok_dates.append(d_max)
            print(f"[股指期货贴水] 入库 {len(basis_rows)} 条，最新 {d_max}")

        # 叠加新浪实时股指期货 & 现货行情（确保 12:05 午盘实时刷新当日升贴水）
        try:
            u_rt = "https://hq.sinajs.cn/list=CFF_RE_IF0,CFF_RE_IH0,CFF_RE_IC0,CFF_RE_IM0,sh000300,sh000016,sh000905,sh000852"
            req_rt = Request(u_rt, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn"})
            with urlopen(req_rt, timeout=12) as rr:
                lines_rt = rr.read().decode("gbk", "ignore").strip().splitlines()
            rt_vals = {}
            rt_date = None
            for ln in lines_rt:
                if "=" not in ln or '"' not in ln:
                    continue
                k = ln.split("=")[0].replace("var hq_str_", "").strip()
                parts = ln.split('"')[1].split(",")
                if k.startswith("CFF_RE_") and len(parts) > 36:
                    px = _num(parts[3])
                    if px > 0:
                        rt_vals[k] = px
                        if parts[36] and len(parts[36]) == 10:
                            rt_date = parts[36]
                elif k.startswith("sh") and len(parts) > 30:
                    px = _num(parts[3])
                    if px > 0:
                        rt_vals[k] = px
                        if not rt_date and parts[30] and len(parts[30]) == 10:
                            rt_date = parts[30]
            if rt_date:
                rt_rows = []
                for sym, fc_k, sc_k in [("IF", "CFF_RE_IF0", "sh000300"), ("IH", "CFF_RE_IH0", "sh000016"), ("IC", "CFF_RE_IC0", "sh000905"), ("IM", "CFF_RE_IM0", "sh000852")]:
                    fc, sc = rt_vals.get(fc_k, 0.0), rt_vals.get(sc_k, 0.0)
                    if fc > 0 and sc > 0:
                        rt_rows.append((rt_date, sym, round(fc, 2), round(sc, 2), round(fc - sc, 2), round((fc / sc - 1.0) * 100.0, 3)))
                if rt_rows:
                    conn.executemany(
                        "INSERT OR REPLACE INTO futures_basis (trade_date, sym, fut_close, spot_close, basis_pts, basis_pct) VALUES (?, ?, ?, ?, ?, ?)",
                        rt_rows,
                    )
                    conn.commit()
                    ok_dates.append(rt_date)
                    print(f"  [期指午盘实时] {rt_date} 已刷新 {len(rt_rows)} 个主力合约升贴水")
        except Exception as e_rt:
            print(f"  [期指实时] 刷新失败（不阻断）: {e_rt}")
    except Exception as e:
        print(f"  [股指期货贴水] 失败: {e}")

    # 4B) 上交所 ETF 期权每日 PCR（首次回填最近 45 个工作日，之后增量补最近 5 个工作日）
    try:
        exist_pcr = {r[0] for r in conn.execute("SELECT DISTINCT trade_date FROM option_pcr").fetchall()}
        days_pcr = recent_weekdays(45 if len(exist_pcr) < 20 else 5)
        pcr_rows = []
        for ymd in days_pcr:
            td = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
            if td in exist_pcr:
                continue
            try:
                df_o = ak.option_daily_stats_sse(date=ymd)
            except Exception:
                continue
            if df_o is None or df_o.empty:
                continue
            for _, r in df_o.iterrows():
                code = str(r.get("合约标的代码", "")).strip()
                if code not in ("510050", "510300", "510500", "588000"):
                    continue
                vol_pcr = round(_num(r.get("认沽/认购")), 2)
                oi_c = _num(r.get("未平仓认购合约数"))
                oi_p = _num(r.get("未平仓认沽合约数"))
                oi_pcr = round(oi_p / oi_c * 100.0, 2) if oi_c > 0 else 0.0
                pcr_rows.append((
                    td, code, str(r.get("合约标的名称", "")),
                    vol_pcr, oi_pcr, _num(r.get("总成交量")), _num(r.get("未平仓合约总数"))
                ))
            time.sleep(0.15)
        if pcr_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO option_pcr (trade_date, code, name, vol_pcr, oi_pcr, total_vol, total_oi) VALUES (?, ?, ?, ?, ?, ?, ?)",
                pcr_rows,
            )
            conn.commit()
            d_max = max(x[0] for x in pcr_rows)
            ok_dates.append(d_max)
            print(f"[期权 PCR] 新增 {len(pcr_rows)} 条，最新 {d_max}")
    except Exception as e:
        print(f"  [期权 PCR] 失败: {e}")

    # 4C) 大宗交易（拉最近 300 条，过滤 A 股正股，剔除货币 ETF 等基金）
    try:
        u_bt = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get"
            "?reportName=RPT_DATA_BLOCKTRADE"
            "&columns=TRADE_DATE,SECURITY_CODE,SECURITY_NAME_ABBR,DEAL_PRICE,CLOSE_PRICE,PREMIUM_RATIO,DEAL_AMT,BUYER_NAME,SELLER_NAME"
            "&pageNumber=1&pageSize=300&sortColumns=TRADE_DATE,DEAL_AMT&sortTypes=-1,-1"
        )
        res_bt = _get_json(u_bt)
        raw_bt = ((res_bt.get("result") or {}).get("data")) or []
        by_d = defaultdict(list)
        for r in raw_bt:
            code = str(r.get("SECURITY_CODE", ""))
            # 仅保留 A 股正股（排除 5/1 开头 ETF 基金）
            if not code or code[0] not in ("0", "3", "6", "8", "9"):
                continue
            d = str(r.get("TRADE_DATE", ""))[:10]
            if d:
                by_d[d].append(r)
        bt_rows = []
        for d, items in by_d.items():
            for seq, r in enumerate(items, 1):
                buyer = str(r.get("BUYER_NAME") or "")
                seller = str(r.get("SELLER_NAME") or "")
                is_inst = 1 if ("机构专用" in buyer) else 0
                bt_rows.append((
                    d, seq, str(r.get("SECURITY_CODE", "")), str(r.get("SECURITY_NAME_ABBR", "")),
                    round(_num(r.get("DEAL_PRICE")), 2), round(_num(r.get("CLOSE_PRICE")), 2),
                    round(_num(r.get("PREMIUM_RATIO")) * 100.0, 2),
                    round(_num(r.get("DEAL_AMT")) / 1e4, 1),  # 万元
                    buyer, seller, is_inst,
                ))
        if bt_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO block_trade
                (trade_date, seq, code, name, deal_px, close_px, prem_pct, deal_amt_wan, buyer, seller, is_inst_buy)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                bt_rows,
            )
            conn.commit()
            d_max = max(x[0] for x in bt_rows)
            ok_dates.append(d_max)
            print(f"[大宗交易] 入库 {len(bt_rows)} 条，最新 {d_max}")
    except Exception as e:
        print(f"  [大宗交易] 失败: {e}")

    if not ok_dates:
        raise RuntimeError("衍生品与大宗交易三个子源均未成功")
    log_run(conn, "derivatives", "ok", max(ok_dates), f"最新 {max(ok_dates)}")


# ==================== 离线自检 ====================
def run_selftest():
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "flow_test.db")
        conn = init_db(db)
        conn.execute(
            "INSERT INTO sentiment_daily VALUES ('2026-12-08',108,4,25,81.2,7,51,2.35,3420,1780,18500.5,'{\"1\":80,\"2\":20}',?)",
            (_now(),),
        )
        conn.execute(
            "INSERT INTO industry_daily VALUES ('2026-12-08','半导体',3.5,1420.5,48.2,110,25,7.68)"
        )
        conn.execute("INSERT INTO southbound_daily VALUES ('2026-12-08',71.63,26.69,98.32,291.0,219.4,142.2,115.6)")
        conn.execute("INSERT INTO southbound_top10 VALUES ('2026-12-08','深港通','00700','腾讯控股',349.4,3.01,3.83,8.97,5.14)")
        conn.execute("INSERT INTO lhb_daily VALUES ('2026-12-08','002261','拓维信息',35.56,7.76,41825.8,127119.2,85293.3,'1家机构买入',15391.1,1,0,'{\"buy\":[],\"sell\":[]}')")
        conn.execute("INSERT INTO futures_basis VALUES ('2026-12-08','IC',6402.8,6479.9,-77.1,-1.19)")
        conn.execute("INSERT INTO option_pcr VALUES ('2026-12-08','510300','沪深300ETF',74.89,73.36,535892,1264883)")
        conn.execute("INSERT INTO block_trade VALUES ('2026-12-08',1,'600519','贵州茅台',1520.0,1510.0,0.66,5200.0,'机构专用','华泰证券',1)")
        conn.execute("INSERT INTO main_fund_flow VALUES ('2026-12-08',-275.34,-102.08,-173.26,22.60,252.74,-4.01)")
        conn.execute("INSERT INTO style_index VALUES ('2026-12-08','sh000300',3995.85,-0.45)")
        conn.execute("INSERT INTO style_index VALUES ('2026-12-08','sh000852',6115.92,-0.96)")
        log_run(conn, "sentiment", "ok", "2026-12-08", "selftest")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM sentiment_daily").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM main_fund_flow").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM style_index").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM futures_basis").fetchone()[0] == 1
        conn.close()
    print("[selftest] flow_ingest 数据库建表与读写自检通过 ✓")


def main():
    ap = argparse.ArgumentParser(description="资金·情绪模块每日采集脚本")
    ap.add_argument("--selftest", action="store_true", help="离线自检")
    ap.add_argument("--midday", action="store_true", help="午盘模式（仅跑情绪温度、南向资金、衍生品大宗，跳过盘后龙虎榜）")
    args = ap.parse_args()
    if args.selftest:
        run_selftest()
        return

    tasks = [
        ("sentiment", ingest_sentiment),
        ("southbound", ingest_southbound),
        ("derivatives", ingest_derivatives_and_block),
    ]
    if not args.midday:
        tasks.insert(2, ("lhb", ingest_lhb))

    conn = init_db(DB_PATH)
    try:
        for mod_name, fn in tasks:
            try:
                fn(conn)
            except Exception as e:
                print(f"[错误] 模块 {mod_name} 失败（其余模块继续）：{e}")
                traceback.print_exc()
                log_run(conn, mod_name, "error", message=f"{type(e).__name__}: {e}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
