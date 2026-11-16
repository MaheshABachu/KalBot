#!/usr/bin/env python3
"""btc_spot_scan.py - Download BTC-USD 1-minute candles from Coinbase's public API
(no key) into kalshi_cache/btc_1m.csv.gz (columns: ts,open,high,low,close,volume;
ts = minute start, unix seconds UTC). Resumable: re-running only fetches missing
days. Used to test whether momo works better when Bitcoin is trending.

  python btc_spot_scan.py                         # 2026-06-14 .. today
  python btc_spot_scan.py --start 2026-06-14 --end 2026-11-13
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "kalshi_cache" / "btc_1m.csv.gz"
DAYS = HERE / "kalshi_cache" / "btc_1m_days"
URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60&start={}&end={}"


def get(url: str) -> list:
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kalbot-research/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except Exception as e:  # rate limit / network: back off and retry
            wait = 2 ** attempt
            print(f"  retry in {wait}s: {e}")
            time.sleep(wait)
    raise SystemExit(f"giving up on {url}")


def fetch_day(day: datetime) -> list[list]:
    rows = {}
    for part in range(5):  # 300 candles max per call -> 5 x 288 min
        s = day + timedelta(minutes=288 * part)
        e = min(s + timedelta(minutes=287), day + timedelta(minutes=1439))
        for c in get(URL.format(s.isoformat(), e.isoformat())):
            rows[int(c[0])] = [int(c[0]), c[3], c[2], c[1], c[4], c[5]]  # ts, open, high, low, close, vol
        time.sleep(0.35)
    return [rows[k] for k in sorted(rows)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2026-06-14")
    ap.add_argument("--end", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    a = ap.parse_args()
    DAYS.mkdir(parents=True, exist_ok=True)
    d = datetime.strptime(a.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(a.end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    while d <= end:
        f = DAYS / f"{d:%Y-%m-%d}.csv"
        if not f.exists():
            rows = fetch_day(d)
            with f.open("w", newline="") as fh:
                csv.writer(fh).writerows(rows)
            print(f"{d:%Y-%m-%d}: {len(rows)} minutes")
        d += timedelta(days=1)
    n = 0
    with gzip.open(OUT, "wt", newline="") as fo:
        w = csv.writer(fo)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        for f in sorted(DAYS.glob("*.csv")):
            for row in csv.reader(f.open()):
                w.writerow(row); n += 1
    print(f"wrote {n:,} minutes -> {OUT}")


if __name__ == "__main__":
    main()
