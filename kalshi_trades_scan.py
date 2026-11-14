#!/usr/bin/env python3
"""
kalshi_trades_scan.py — Download every trade for settled KXBTC15M windows and
store them as second-by-second bars (public API, no key needed).

Why trades: Kalshi's candlesticks are 1-minute only and there is no historical
order book. The trade tape has millisecond timestamps, and each trade tells us
which side crossed the spread:
  * taker bought YES  -> trade printed at the YES ask
  * taker bought NO   -> trade printed at the YES bid (NO ask = 1 - YES bid)
So the most recent YES-taker / NO-taker prints give a second-by-second
estimate of the YES ask / bid.

Output (gitignored):
  kalshi_cache/markets.json              one entry per window: ticker, open/close, result
  kalshi_cache/trades_1s/<ticker>.csv.gz one row per second that had trades:
      ts        unix second
      ask_lo    lowest YES price paid by YES-takers this second (best ask hit)
      ask_last  last YES-taker price this second
      bid_hi    highest YES price hit by NO-takers this second (best bid hit)
      bid_last  last NO-taker price this second
      yes_ct    contracts bought by YES-takers;  no_ct  by NO-takers
      n         number of trades

Usage:
  python kalshi_trades_scan.py --days 92          # last ~3 months, resumable
  python kalshi_trades_scan.py --days 92 --workers 8 --rps 15
  python kalshi_trades_scan.py --start 2025-12-10 --end 2026-03-01   # a date range (split across VMs)
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://external-api.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"
HERE = Path(__file__).resolve().parent
CACHE = HERE / "kalshi_cache"
BARS = CACHE / "trades_1s"
MARKETS = CACHE / "markets.json"
FIELDS = ["ts", "ask_lo", "ask_last", "bid_hi", "bid_last", "yes_ct", "no_ct", "n"]
# The one file analysis reads (see consolidate()).
DATASET = CACHE / "kxbtc15m_1s.csv.gz"
DATASET_FIELDS = ["ticker", "result", "sec_left", "bid", "ask", "bid_age", "ask_age", "yes_ct", "no_ct", "n"]


class Limiter:
    """Global requests-per-second cap shared by all threads."""

    def __init__(self, rps: float):
        self.gap = 1.0 / rps
        self.next = time.monotonic()
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + self.gap
        if t > now:
            time.sleep(t - now)


LIMIT: Limiter
CALLS = 0
NET_BYTES = 0   # bytes actually received over the network
RAW_BYTES = 0   # bytes after decompression


def get(path: str, params: dict) -> dict:
    global CALLS, NET_BYTES, RAW_BYTES
    url = f"{BASE}{path}?{urllib.parse.urlencode({k: v for k, v in params.items() if v})}"
    delay = 1.0
    for _ in range(8):
        LIMIT.wait()
        CALLS += 1
        req = urllib.request.Request(url, headers={"Accept": "application/json", "Accept-Encoding": "gzip",
                                                   "User-Agent": "kalbot-research/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read()
                NET_BYTES += len(body)
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                RAW_BYTES += len(body)
                return json.loads(body.decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            raise RuntimeError(f"HTTP {e.code} {url}: {e.read().decode(errors='replace')[:200]}")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(delay)
            delay = min(delay * 2, 30)
    raise RuntimeError(f"gave up on {url}")


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def list_markets(start: datetime, end: datetime) -> list[dict]:
    found = {}
    for path in ("/markets", "/historical/markets"):
        cursor = None
        while True:
            d = get(path, {"series_ticker": SERIES, "status": "settled" if path == "/markets" else None,
                           "min_close_ts": int(start.timestamp()), "max_close_ts": int(end.timestamp()),
                           "limit": 1000, "cursor": cursor})
            batch = d.get("markets") or []
            for m in batch:
                close = ts(m["close_time"])
                if start <= close <= end and m.get("result") in ("yes", "no"):
                    found[m["ticker"]] = dict(ticker=m["ticker"], open_time=m.get("open_time"),
                                              close_time=m["close_time"], result=m["result"])
            print(f"  {path}: {len(found)} windows so far", file=sys.stderr)
            cursor = d.get("cursor")
            if not cursor or not batch:
                break
    return sorted(found.values(), key=lambda m: m["close_time"])


def fetch_trades(ticker: str, historical: bool) -> list[dict]:
    paths = ["/historical/trades", "/markets/trades"] if historical else ["/markets/trades", "/historical/trades"]
    for path in paths:
        out, cursor = [], None
        while True:
            d = get(path, {"ticker": ticker, "limit": 1000, "cursor": cursor})
            out += d.get("trades") or []
            cursor = d.get("cursor")
            if not cursor or not d.get("trades"):
                break
        if out:
            return out
    return []


def to_bars(trades: list[dict]) -> list[dict]:
    secs: dict[int, dict] = {}
    for t in sorted(trades, key=lambda t: t["created_time"]):
        s = int(ts(t["created_time"]).timestamp())
        p = float(t["yes_price_dollars"])
        c = float(t.get("count_fp") or 0)
        b = secs.setdefault(s, dict(ts=s, ask_lo="", ask_last="", bid_hi="", bid_last="", yes_ct=0.0, no_ct=0.0, n=0))
        b["n"] += 1
        if t["taker_side"] == "yes":
            b["ask_lo"] = p if b["ask_lo"] == "" else min(b["ask_lo"], p)
            b["ask_last"] = p
            b["yes_ct"] += c
        else:
            b["bid_hi"] = p if b["bid_hi"] == "" else max(b["bid_hi"], p)
            b["bid_last"] = p
            b["no_ct"] += c
    rows = [secs[k] for k in sorted(secs)]
    for r in rows:
        r["yes_ct"], r["no_ct"] = round(r["yes_ct"], 2), round(r["no_ct"], 2)
    return rows


def do_window(m: dict, cutoff: datetime) -> tuple[str, int]:
    out = BARS / f"{m['ticker']}.csv.gz"
    if out.exists():
        return m["ticker"], -1
    trades = fetch_trades(m["ticker"], historical=ts(m["close_time"]) < cutoff)
    rows = to_bars(trades)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS)
    w.writeheader()
    w.writerows(rows)
    tmp = out.with_suffix(".tmp")
    tmp.write_bytes(gzip.compress(buf.getvalue().encode()))
    tmp.replace(out)  # atomic: a half-written file never looks finished
    return m["ticker"], len(trades)


def consolidate() -> None:
    """Merge every per-window file into ONE clean file, DATASET: exactly one row
    per window-second, bid/ask carried forward from the last print, plus how
    stale each side is and the window's settlement result."""
    markets = json.loads(MARKETS.read_text())
    nwin = nrow = 0
    tmp = DATASET.with_suffix(".tmp")
    with gzip.open(tmp, "wt", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(DATASET_FIELDS)
        for m in markets:
            p = BARS / f"{m['ticker']}.csv.gz"
            if not p.exists():
                continue
            close = int(ts(m["close_time"]).timestamp())
            by = {int(r["ts"]): r for r in csv.DictReader(gzip.open(p, "rt"))}
            bid = ask = None
            bid_t = ask_t = None
            for sec_left in range(900, 0, -1):
                t = close - sec_left
                r = by.get(t)
                yc = nc = n = 0
                if r:
                    if r["ask_last"]:
                        ask, ask_t = r["ask_last"], t
                    if r["bid_last"]:
                        bid, bid_t = r["bid_last"], t
                    yc, nc, n = r["yes_ct"], r["no_ct"], r["n"]
                w.writerow([m["ticker"], m["result"], sec_left,
                            bid if bid is not None else "", ask if ask is not None else "",
                            t - bid_t if bid_t is not None else "", t - ask_t if ask_t is not None else "",
                            yc, nc, n])
                nrow += 1
            nwin += 1
    tmp.replace(DATASET)
    print(f"Consolidated {nwin} windows, {nrow:,} rows -> {DATASET} ({DATASET.stat().st_size/1e6:.1f} MB)",
          file=sys.stderr)


def main():
    global LIMIT
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=float, default=92)
    ap.add_argument("--start", help="first close date YYYY-MM-DD (UTC); overrides --days")
    ap.add_argument("--end", help="last close date YYYY-MM-DD (UTC, exclusive; default now)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--rps", type=float, default=15, help="max requests/second across all workers")
    ap.add_argument("--consolidate-only", action="store_true", help="skip downloading; just rebuild DATASET")
    a = ap.parse_args()
    if a.consolidate_only:
        return consolidate()
    LIMIT = Limiter(a.rps)
    BARS.mkdir(parents=True, exist_ok=True)

    day = lambda d: datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = day(a.end) - timedelta(seconds=1) if a.end else datetime.now(timezone.utc)
    start = day(a.start) if a.start else end - timedelta(days=a.days)
    print(f"Listing windows {start:%Y-%m-%d %H:%M} -> {end:%Y-%m-%d %H:%M} UTC", file=sys.stderr)
    markets = list_markets(start, end)
    MARKETS.write_text(json.dumps(markets, indent=0))
    cutoff = ts(get("/historical/cutoff", {})["trades_created_ts"])
    todo = [m for m in markets if not (BARS / f"{m['ticker']}.csv.gz").exists()]
    print(f"{len(markets)} settled windows; {len(markets) - len(todo)} already cached; "
          f"{len(todo)} to fetch. Historical cutoff {cutoff:%Y-%m-%d}", file=sys.stderr)

    t0, done, ntr = time.time(), 0, 0
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(do_window, m, cutoff): m["ticker"] for m in todo}
        for f in as_completed(futs):
            try:
                _, n = f.result()
                ntr += max(n, 0)
            except Exception as e:  # keep going; rerun picks up failures
                print(f"  FAILED {futs[f]}: {e}", file=sys.stderr)
            done += 1
            if done % 25 == 0 or done == len(todo):
                el = time.time() - t0
                eta = el / done * (len(todo) - done)
                print(f"  {done}/{len(todo)} windows, {ntr:,} trades, {CALLS:,} requests, "
                      f"{NET_BYTES/1e6:,.0f} MB downloaded, {el/60:.0f} min elapsed, ~{eta/60:.0f} min left", file=sys.stderr, flush=True)
    have = sum(1 for m in markets if (BARS / f"{m['ticker']}.csv.gz").exists())
    disk = sum(f.stat().st_size for f in BARS.glob("*.csv.gz"))
    print(f"Done: {have}/{len(markets)} windows cached in {BARS}", file=sys.stderr)
    print(f"Network: {NET_BYTES/1e6:,.1f} MB received ({RAW_BYTES/1e6:,.1f} MB uncompressed), "
          f"{CALLS:,} requests, {(time.time()-t0)/60:.1f} min. Disk: {disk/1e6:,.2f} MB", file=sys.stderr)
    consolidate()


if __name__ == "__main__":
    main()
