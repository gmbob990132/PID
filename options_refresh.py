#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
期权作战台（内部版）· 美股股价自动刷新脚本
读取 options_data/options_data.json 中的所有标的，通过腾讯财经美股接口批量拉取最新收盘价，
仅更新拉取成功的标的（失败保留原价，绝不清空），写回 options_data/options_data.json。

用法：
  python3 options_refresh.py             # 拉取最新美股股价并写回
  python3 options_refresh.py --selftest  # 离线自检
"""
import argparse
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

CN_TZ = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(HERE, "options_data", "options_data.json")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def fetch_us_prices_tencent(tickers):
    """通过腾讯财经 qt.gtimg.cn 批量拉取美股最新价格，返回 {TICKER: float_price}。"""
    clean = [str(t).strip().upper() for t in tickers if str(t).strip()]
    if not clean:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join("us" + t for t in clean)
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=20) as r:
        txt = r.read().decode("gbk", "ignore")
    out = {}
    for line in txt.strip().splitlines():
        if "=" not in line or "~" not in line:
            continue
        var = line.split("=")[0].replace("v_us", "").strip().upper()
        parts = line.split("~")
        if len(parts) > 3:
            try:
                px = float(parts[3])
                if px > 0:
                    out[var] = round(px, 2)
            except (TypeError, ValueError):
                pass
    return out


def refresh_file(path=DATA_PATH, fetcher=fetch_us_prices_tencent):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    pool = data.get("pool") or []
    tickers = [x.get("ticker") for x in pool if x.get("ticker")]
    prices = fetcher(tickers)
    updated = 0
    for item in pool:
        tk = str(item.get("ticker", "")).strip().upper()
        if tk in prices and prices[tk] > 0:
            item["price"] = prices[tk]
            updated += 1
    if updated > 0:
        data.setdefault("settings", {})["updated_at"] = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"[期权作战台] 已刷新 {updated}/{len(pool)} 只美股最新价格（失败标的保留原价）")
    return updated


def run_selftest():
    sample = {
        "settings": {"total_capital": 80000, "updated_at": "2026-12-25"},
        "pool": [
            {"id": "NVDA", "ticker": "NVDA", "price": 140.0},
            {"id": "XLE", "ticker": "XLE", "price": 60.0},
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "options_data.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(sample, f)
        # 模拟仅 NVDA 成功、XLE 失败 → XLE 必须保留原价 60.0
        n = refresh_file(p, fetcher=lambda tks: {"NVDA": 145.5})
        assert n == 1
        res = json.load(open(p, encoding="utf-8"))
        assert res["pool"][0]["price"] == 145.5
        assert res["pool"][1]["price"] == 60.0
    print("[selftest] options_refresh 离线自检通过 ✓（成功更新 + 失败保留原价）")


def main():
    ap = argparse.ArgumentParser(description="期权作战台美股股价定时刷新")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--file", default=DATA_PATH)
    args = ap.parse_args()
    if args.selftest:
        run_selftest()
        return
    refresh_file(args.file)


if __name__ == "__main__":
    main()
