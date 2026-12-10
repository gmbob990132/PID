#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
资金·情绪模块（公开版）· 静态 JSON 导出脚本
读 data/flow.db → 写 flow_api/{sentiment,southbound,lhb,derivatives}.json
"""
import argparse
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "data", "flow.db")
OUT_DIR = os.path.join(HERE, "flow_api")


def _now():
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _write(out_dir, name, obj):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[导出] {path} ({os.path.getsize(path) / 1024:.1f} KB)")


def _run_status(conn, module):
    row = conn.execute(
        "SELECT last_ok_date, status, message, updated_at FROM run_log WHERE module=?", (module,)
    ).fetchone()
    if not row:
        return {"last_ok_date": None, "status": "unknown", "message": "", "updated_at": None}
    return {"last_ok_date": row[0], "status": row[1], "message": row[2], "updated_at": row[3]}


def export_sentiment(conn, out_dir):
    rows = conn.execute(
        """
        SELECT trade_date, zt_cnt, dt_cnt, zb_cnt, seal_rate, max_lb,
               prev_zt_cnt, prev_zt_avg_chg, up_cnt, down_cnt, total_amt_yi, lb_dist_json
        FROM sentiment_daily ORDER BY trade_date ASC
        """
    ).fetchall()
    # 最多保留近 180 个交易日历史
    rows = rows[-180:]
    latest = None
    if rows:
        r = rows[-1]
        latest = {
            "trade_date": r[0], "zt_cnt": r[1], "dt_cnt": r[2], "zb_cnt": r[3],
            "seal_rate": r[4], "max_lb": r[5], "prev_zt_cnt": r[6], "prev_zt_avg_chg": r[7],
            "up_cnt": r[8], "down_cnt": r[9], "total_amt_yi": r[10],
            "lb_dist": json.loads(r[11]) if r[11] else {},
        }
    ind_date = latest["trade_date"] if latest else None
    industries = []
    if ind_date:
        # 若最新一日无行业数据，回退到最近有行业数据的交易日
        chk = conn.execute("SELECT MAX(trade_date) FROM industry_daily").fetchone()[0]
        ind_date = chk or ind_date
        for r in conn.execute(
            """
            SELECT name, pct_chg, amt_yi, net_flow_yi, up_cnt, down_cnt, amt_share_pct
            FROM industry_daily WHERE trade_date=? ORDER BY amt_yi DESC
            """,
            (ind_date,),
        ).fetchall():
            industries.append({
                "name": r[0], "pct_chg": r[1], "amt_yi": r[2], "net_flow_yi": r[3],
                "up_cnt": r[4], "down_cnt": r[5], "amt_share_pct": r[6],
            })

    # 主力资金净流入（近 120 交易日）
    main_flow = None
    try:
        ff_rows = conn.execute(
            "SELECT trade_date, main_net_yi, super_net_yi, big_net_yi, mid_net_yi, small_net_yi, main_ratio_pct FROM main_fund_flow ORDER BY trade_date ASC"
        ).fetchall()[-120:]
        if ff_rows:
            last_f = ff_rows[-1]
            main_flow = {
                "latest": {
                    "trade_date": last_f[0], "main_net_yi": last_f[1],
                    "super_net_yi": last_f[2], "big_net_yi": last_f[3],
                    "mid_net_yi": last_f[4], "small_net_yi": last_f[5],
                    "main_ratio_pct": last_f[6],
                    "sum_5d": round(sum(x[1] or 0.0 for x in ff_rows[-5:]), 2),
                    "sum_20d": round(sum(x[1] or 0.0 for x in ff_rows[-20:]), 2),
                },
                "dates": [x[0] for x in ff_rows],
                "main_net": [x[1] for x in ff_rows],
                "super_net": [x[2] for x in ff_rows],
                "big_net": [x[3] for x in ff_rows],
            }
    except sqlite3.OperationalError:
        pass

    # 大盘股 vs 小盘股风格对比（沪深300/上证50/中证500/中证1000/国证2000）
    style = None
    try:
        st_meta = [
            ("sh000016", "上证50", "超大盘"),
            ("sh000300", "沪深300", "大盘"),
            ("sh000905", "中证500", "中盘"),
            ("sh000852", "中证1000", "小盘"),
            ("sz399303", "国证2000", "微盘/小盘"),
        ]
        st_map = {s[0]: {} for s in st_meta}
        for r in conn.execute("SELECT trade_date, sym, close_px, pct_chg FROM style_index ORDER BY trade_date ASC").fetchall():
            if r[1] in st_map:
                st_map[r[1]][r[0]] = (r[2], r[3])
        all_st_dates = sorted(set().union(*[set(m.keys()) for m in st_map.values()]))[-250:]
        if all_st_dates:
            summary = []
            for sym, nm, grp in st_meta:
                mp = st_map[sym]
                ds = sorted(mp.keys())
                if not ds:
                    continue
                ld = ds[-1]
                c_now, pct_1d = mp[ld]
                def _ret_n(n):
                    if len(ds) <= n:
                        return None
                    c0 = mp[ds[-1 - n]][0]
                    return round((c_now / c0 - 1.0) * 100.0, 2) if c0 > 0 else None
                summary.append({
                    "sym": sym, "name": nm, "group": grp, "trade_date": ld,
                    "close": c_now, "pct_1d": pct_1d,
                    "pct_5d": _ret_n(5), "pct_20d": _ret_n(20), "pct_60d": _ret_n(60),
                })
            # 构造近 1 年归一化净值（起点 = 100）及小盘/大盘比值 (中证1000 / 沪深300)
            def _norm100(sym):
                vals = [st_map[sym].get(d, (None, None))[0] for d in all_st_dates]
                base = next((v for v in vals if v and v > 0), None)
                if not base:
                    return [None] * len(all_st_dates)
                return [round(v / base * 100.0, 2) if v else None for v in vals]
            n300 = _norm100("sh000300")
            n1000 = _norm100("sh000852")
            n2000 = _norm100("sz399303")
            ratio_1000_300 = [
                round(a / b * 100.0, 2) if (a and b) else None
                for a, b in zip(n1000, n300)
            ]
            style = {
                "trade_date": all_st_dates[-1],
                "summary": summary,
                "dates": all_st_dates,
                "norm_300": n300,
                "norm_1000": n1000,
                "norm_2000": n2000,
                "ratio_1000_300": ratio_1000_300,
            }
    except sqlite3.OperationalError:
        pass

    payload = {
        "updated_at": _now(),
        "status": _run_status(conn, "sentiment"),
        "latest": latest,
        "industry_date": ind_date,
        "industries_top_amt": industries[:20],
        "industries_top_flow": sorted(industries, key=lambda x: x["net_flow_yi"], reverse=True)[:12],
        "industries_bot_flow": sorted(industries, key=lambda x: x["net_flow_yi"])[:12],
        "main_flow": main_flow,
        "style": style,
        "series": {
            "dates": [r[0] for r in rows],
            "zt": [r[1] for r in rows],
            "dt": [r[2] for r in rows],
            "zb": [r[3] for r in rows],
            "seal_rate": [r[4] for r in rows],
            "max_lb": [r[5] for r in rows],
            "prev_zt_avg": [r[7] for r in rows],
        },
    }
    _write(out_dir, "sentiment.json", payload)


def export_southbound(conn, out_dir):
    rows = conn.execute(
        "SELECT trade_date, sh_net, sz_net, total_net, sh_buy, sh_sell, sz_buy, sz_sell FROM southbound_daily ORDER BY trade_date ASC"
    ).fetchall()
    rows = rows[-750:]  # 近 3 年
    dates = [r[0] for r in rows]
    tot = [r[3] for r in rows]
    cum = []
    acc = 0.0
    for v in tot:
        acc = round(acc + (v or 0.0), 2)
        cum.append(acc)

    latest = None
    if rows:
        r = rows[-1]
        sum_5 = round(sum(x[3] or 0.0 for x in rows[-5:]), 2)
        sum_20 = round(sum(x[3] or 0.0 for x in rows[-20:]), 2)
        sum_60 = round(sum(x[3] or 0.0 for x in rows[-60:]), 2)
        latest = {
            "trade_date": r[0], "sh_net": r[1], "sz_net": r[2], "total_net": r[3],
            "sum_5d": sum_5, "sum_20d": sum_20, "sum_60d": sum_60,
        }

    top_date = conn.execute("SELECT MAX(trade_date) FROM southbound_top10").fetchone()[0]
    top10 = []
    if top_date:
        # 同一只港股可能同时上沪港通和深港通十大活跃，合并汇总净买额
        merged = {}
        for r in conn.execute(
            "SELECT market, code, name, close_px, pct_chg, net_buy, buy_amt, sell_amt FROM southbound_top10 WHERE trade_date=?",
            (top_date,),
        ).fetchall():
            code = r[1]
            if code not in merged:
                merged[code] = {
                    "code": code, "name": r[2], "close_px": r[3], "pct_chg": r[4],
                    "net_buy": r[5], "buy_amt": r[6], "sell_amt": r[7], "markets": [r[0]],
                }
            else:
                merged[code]["net_buy"] = round(merged[code]["net_buy"] + r[5], 2)
                merged[code]["buy_amt"] = round(merged[code]["buy_amt"] + r[6], 2)
                merged[code]["sell_amt"] = round(merged[code]["sell_amt"] + r[7], 2)
                merged[code]["markets"].append(r[0])
        top10 = sorted(merged.values(), key=lambda x: x["net_buy"], reverse=True)

    payload = {
        "updated_at": _now(),
        "status": _run_status(conn, "southbound"),
        "latest": latest,
        "top10_date": top_date,
        "top10": top10,
        "series": {
            "dates": dates,
            "sh_net": [r[1] for r in rows],
            "sz_net": [r[2] for r in rows],
            "total_net": tot,
            "cum_net": cum,
        },
    }
    _write(out_dir, "southbound.json", payload)


def export_lhb(conn, out_dir):
    # 导出最近 5 个交易日的龙虎榜，供页面切换日期查看
    td_rows = conn.execute(
        "SELECT DISTINCT trade_date FROM lhb_daily ORDER BY trade_date DESC LIMIT 5"
    ).fetchall()
    dates = [r[0] for r in td_rows]
    by_date = {}
    for d in dates:
        items = []
        for r in conn.execute(
            """
            SELECT code, name, close_px, pct_chg, net_amt, buy_amt, sell_amt,
                   explain, inst_net, inst_buy_cnt, inst_sell_cnt, seats_json
            FROM lhb_daily WHERE trade_date=? ORDER BY net_amt DESC
            """,
            (d,),
        ).fetchall():
            items.append({
                "code": r[0], "name": r[1], "close_px": r[2], "pct_chg": r[3],
                "net_amt": r[4], "buy_amt": r[5], "sell_amt": r[6], "explain": r[7],
                "inst_net": r[8], "inst_buy_cnt": r[9], "inst_sell_cnt": r[10],
                "seats": json.loads(r[11]) if r[11] else None,
            })
        inst_list = sorted([x for x in items if x["inst_net"] is not None], key=lambda x: x["inst_net"], reverse=True)
        by_date[d] = {
            "count": len(items),
            "inst_count": len(inst_list),
            "total_net_wan": round(sum(x["net_amt"] or 0.0 for x in items), 1),
            "inst_net_wan": round(sum(x["inst_net"] or 0.0 for x in inst_list), 1),
            "items": items,
        }
    payload = {
        "updated_at": _now(),
        "status": _run_status(conn, "lhb"),
        "dates": dates,
        "by_date": by_date,
    }
    _write(out_dir, "lhb.json", payload)


def export_derivatives(conn, out_dir):
    # 1) 股指期货升贴水
    f_dates = [r[0] for r in conn.execute("SELECT DISTINCT trade_date FROM futures_basis ORDER BY trade_date ASC").fetchall()][-365:]
    f_map = {sym: {} for sym in ("IF", "IH", "IC", "IM")}
    for r in conn.execute("SELECT trade_date, sym, fut_close, spot_close, basis_pts, basis_pct FROM futures_basis").fetchall():
        if r[1] in f_map:
            f_map[r[1]][r[0]] = {"fut": r[2], "spot": r[3], "pts": r[4], "pct": r[5]}

    fut_latest = {}
    for sym in ("IF", "IH", "IC", "IM"):
        if f_map[sym]:
            ld = max(f_map[sym].keys())
            fut_latest[sym] = {"trade_date": ld, **f_map[sym][ld]}

    # 2) 上交所 ETF 期权 PCR
    p_dates = [r[0] for r in conn.execute("SELECT DISTINCT trade_date FROM option_pcr ORDER BY trade_date ASC").fetchall()][-120:]
    p_map = {c: {} for c in ("510050", "510300", "510500", "588000")}
    for r in conn.execute("SELECT trade_date, code, name, vol_pcr, oi_pcr, total_vol, total_oi FROM option_pcr").fetchall():
        if r[1] in p_map:
            p_map[r[1]][r[0]] = {"name": r[2], "vol_pcr": r[3], "oi_pcr": r[4], "vol": r[5], "oi": r[6]}

    pcr_latest = {}
    for c in ("510050", "510300", "510500", "588000"):
        if p_map[c]:
            ld = max(p_map[c].keys())
            pcr_latest[c] = {"trade_date": ld, **p_map[c][ld]}

    # 3) 大宗交易（最新交易日汇总 + 机构接盘/溢价精选）
    bt_date = conn.execute("SELECT MAX(trade_date) FROM block_trade").fetchone()[0]
    bt_items = []
    if bt_date:
        for r in conn.execute(
            """
            SELECT code, name, deal_px, close_px, prem_pct, deal_amt_wan, buyer, seller, is_inst_buy
            FROM block_trade WHERE trade_date=? ORDER BY deal_amt_wan DESC
            """,
            (bt_date,),
        ).fetchall():
            bt_items.append({
                "code": r[0], "name": r[1], "deal_px": r[2], "close_px": r[3],
                "prem_pct": r[4], "deal_amt_wan": r[5], "buyer": r[6], "seller": r[7],
                "is_inst_buy": bool(r[8]),
            })
    bt_tot_yi = round(sum(x["deal_amt_wan"] for x in bt_items) / 1e4, 2)
    bt_avg_prem = round(sum(x["prem_pct"] for x in bt_items) / len(bt_items), 2) if bt_items else 0.0
    bt_inst = [x for x in bt_items if x["is_inst_buy"]]
    bt_prem = [x for x in bt_items if x["prem_pct"] >= -1.0]

    payload = {
        "updated_at": _now(),
        "status": _run_status(conn, "derivatives"),
        "futures": {
            "latest": fut_latest,
            "dates": f_dates,
            "pct": {sym: [f_map[sym].get(d, {}).get("pct") for d in f_dates] for sym in ("IF", "IH", "IC", "IM")},
            "pts": {sym: [f_map[sym].get(d, {}).get("pts") for d in f_dates] for sym in ("IF", "IH", "IC", "IM")},
        },
        "options": {
            "latest": pcr_latest,
            "dates": p_dates,
            "vol_pcr": {c: [p_map[c].get(d, {}).get("vol_pcr") for d in p_dates] for c in ("510050", "510300", "510500", "588000")},
            "oi_pcr": {c: [p_map[c].get(d, {}).get("oi_pcr") for d in p_dates] for c in ("510050", "510300", "510500", "588000")},
        },
        "block_trade": {
            "trade_date": bt_date,
            "count": len(bt_items),
            "total_amt_yi": bt_tot_yi,
            "avg_prem_pct": bt_avg_prem,
            "inst_count": len(bt_inst),
            "inst_amt_yi": round(sum(x["deal_amt_wan"] for x in bt_inst) / 1e4, 2),
            "inst_items": bt_inst[:30],
            "prem_items": bt_prem[:30],
            "top_items": bt_items[:40],
        },
    }
    _write(out_dir, "derivatives.json", payload)


def run_export(db_path=DB_PATH, out_dir=OUT_DIR):
    conn = sqlite3.connect(db_path)
    try:
        export_sentiment(conn, out_dir)
        export_southbound(conn, out_dir)
        export_lhb(conn, out_dir)
        export_derivatives(conn, out_dir)
    finally:
        conn.close()


def run_selftest():
    import tempfile
    import flow_ingest as FI

    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "flow.db")
        out = os.path.join(td, "flow_api")
        conn = FI.init_db(db)
        conn.execute("INSERT INTO sentiment_daily VALUES ('2026-12-08',108,4,25,81.2,7,51,2.35,3420,1780,18500.5,'{\"1\":80,\"2\":20}',?)", (_now(),))
        conn.execute("INSERT INTO industry_daily VALUES ('2026-12-08','半导体',3.5,1420.5,48.2,110,25,7.68)")
        conn.execute("INSERT INTO southbound_daily VALUES ('2026-12-08',71.63,26.69,98.32,291.0,219.4,142.2,115.6)")
        conn.execute("INSERT INTO southbound_top10 VALUES ('2026-12-08','深港通','00700','腾讯控股',349.4,3.01,3.83,8.97,5.14)")
        conn.execute("INSERT INTO lhb_daily VALUES ('2026-12-08','002261','拓维信息',35.56,7.76,41825.8,127119.2,85293.3,'1家机构买入',15391.1,1,0,'{\"buy\":[{\"dept\":\"机构专用\",\"buy\":15000,\"sell\":0,\"net\":15000}],\"sell\":[]}')")
        conn.execute("INSERT INTO futures_basis VALUES ('2026-12-08','IC',6402.8,6479.9,-77.1,-1.19)")
        conn.execute("INSERT INTO option_pcr VALUES ('2026-12-08','510300','沪深300ETF',74.89,73.36,535892,1264883)")
        conn.execute("INSERT INTO block_trade VALUES ('2026-12-08',1,'600519','贵州茅台',1520.0,1510.0,0.66,5200.0,'机构专用','华泰证券',1)")
        conn.execute("INSERT INTO main_fund_flow VALUES ('2026-12-08',-275.34,-102.08,-173.26,22.60,252.74,-4.01)")
        conn.execute("INSERT INTO style_index VALUES ('2026-12-08','sh000300',3995.85,-0.45)")
        conn.execute("INSERT INTO style_index VALUES ('2026-12-08','sh000852',6115.92,-0.96)")
        conn.commit()
        conn.close()
        run_export(db, out)
        for fn in ("sentiment.json", "southbound.json", "lhb.json", "derivatives.json"):
            p = os.path.join(out, fn)
            assert os.path.exists(p) and os.path.getsize(p) > 20, f"导出缺失 {fn}"
    print("[selftest] flow_export 4 个静态 JSON 导出校验通过 ✓")


def main():
    ap = argparse.ArgumentParser(description="资金·情绪模块静态 JSON 导出")
    ap.add_argument("--selftest", action="store_true", help="离线自检")
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--out", default=OUT_DIR)
    args = ap.parse_args()
    if args.selftest:
        run_selftest()
        return
    run_export(args.db, args.out)


if __name__ == "__main__":
    main()
