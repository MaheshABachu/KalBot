#!/usr/bin/env python3
"""
kalshi_btc15m_scan.py — When was a cheap contract available in Kalshi's
BTC 15-minute up/down markets (series KXBTC15M)?

For every settled 15-minute window in the lookback period it pulls 1-minute
candlesticks and checks, minute by minute, whether the best ask on YES and/or
NO was at or below your price. It then reports:

  * how often that price was available at your chosen "minutes left",
  * how those windows settled (win rate vs. the break-even rate = price),
  * hypothetical P&L per contract after fees,
  * an availability profile for every minute of the window (15 → 1 left),
  * a CSV with one row per window.

Only public market-data endpoints are used — no API key, no orders, no money.

Examples
--------
  # Default: last 30 days, 2¢ or cheaper, 10 minutes left, either side
  python3 kalshi_btc15m_scan.py

  # 5 minutes left, 3¢ or cheaper, only the NO side
  python3 kalshi_btc15m_scan.py --minutes-left 5 --price 3 --side no

  # Exactly 2¢ (not 1¢), allowing the minute before/after too
  python3 kalshi_btc15m_scan.py --price 2 --min-price 2 --tolerance 1

  # Re-runs are fast: candles are cached in ./kalshi_cache/
  python3 kalshi_btc15m_scan.py --minutes-left 3 --price 5

Data caveats
------------
* Candles are 1-minute OHLC of the best bid/ask. "Available" means the best
  ask touched your price at some moment in that minute — not for how long,
  and not how many contracts were offered.
* NO ask is derived as 1 - YES bid (Kalshi's book is bids-only on each side).
* P&L assumes you paid your --price (your limit), which is conservative when
  the ask was even lower.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"
TAKER_RATE = 0.07
MAKER_RATE = 0.0175


# --------------------------------------------------------------------------
# HTTP with rate limiting, retries and an on-disk cache
# --------------------------------------------------------------------------
class Api:
    def __init__(self, base_url: str, rps: float, cache_dir: Path, verbose: bool):
        self.base = base_url.rstrip("/")
        self.min_interval = 1.0 / rps if rps > 0 else 0
        self.last = 0.0
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.verbose = verbose
        self.calls = 0

    def get(self, path: str, params: dict | None = None, retries: int = 5):
        """GET a JSON endpoint. Returns (status, json_or_None)."""
        qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{self.base}{path}" + (f"?{qs}" if qs else "")
        delay = 1.0
        for attempt in range(retries):
            wait = self.min_interval - (time.monotonic() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            self.calls += 1
            req = urllib.request.Request(url, headers={
                "Accept": "application/json",
                "User-Agent": "kalshi-btc15m-scan/1.0",
            })
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    if self.verbose:
                        print(f"  HTTP {e.code} on {path}; retry in {delay:.0f}s", file=sys.stderr)
                    time.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                body = e.read().decode(errors="replace")[:300]
                if self.verbose:
                    print(f"  HTTP {e.code} on {url}: {body}", file=sys.stderr)
                return e.code, None
            except urllib.error.URLError as e:
                if attempt == retries - 1:
                    raise SystemExit(f"Network error reaching Kalshi: {e}")
                time.sleep(delay)
                delay = min(delay * 2, 30)
        return 429, None

    # cache helpers ---------------------------------------------------------
    def cache_path(self, kind: str, key: str) -> Path:
        safe = key.replace("/", "_")
        return self.cache_dir / kind / f"{safe}.json"

    def cache_load(self, kind: str, key: str):
        p = self.cache_path(kind, key)
        if p.exists():
            try:
                return json.loads(p.read_text())
            except json.JSONDecodeError:
                return None
        return None

    def cache_save(self, kind: str, key: str, data) -> None:
        p = self.cache_path(kind, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data))


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------
def parse_ts(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    s = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def dollars(dist: dict | None, field: str) -> float | None:
    """Read e.g. yes_ask.low as dollars. Prefers `<field>_dollars` (string),
    falls back to the legacy integer-cents field."""
    if not dist:
        return None
    v = dist.get(f"{field}_dollars")
    if v not in (None, ""):
        try:
            return float(v)
        except (TypeError, ValueError):
            pass
    v = dist.get(field)
    if v is None:
        return None
    try:
        return float(v) / 100.0
    except (TypeError, ValueError):
        return None


def fee(rate: float, contracts: int, price: float) -> float:
    """Kalshi fee: round_up(rate * C * P * (1-P)) to the cent, per order."""
    raw = rate * contracts * price * (1 - price)
    return math.ceil(round(raw * 100, 9)) / 100.0


# --------------------------------------------------------------------------
# Fetching markets and candles
# --------------------------------------------------------------------------
def list_markets(api: Api, start: datetime, end: datetime, use_cache: bool) -> list[dict]:
    """All KXBTC15M markets that closed in [start, end], from both the live and
    the historical tier, de-duplicated by ticker."""
    min_ts, max_ts = int(start.timestamp()), int(end.timestamp())
    found: dict[str, dict] = {}

    def page_through(path: str, params: dict, label: str, max_pages: int = 200):
        cursor = None
        pages = 0
        while pages < max_pages:
            p = dict(params, limit=1000, cursor=cursor)
            status, data = api.get(path, p)
            if status != 200 or data is None:
                return status
            batch = data.get("markets", []) or []
            for m in batch:
                close = parse_ts(m.get("close_time"))
                if close and start <= close <= end and m.get("ticker", "").upper().startswith(SERIES):
                    found[m["ticker"]] = m
            pages += 1
            cursor = data.get("cursor")
            if api.verbose:
                print(f"  {label}: page {pages}, {len(batch)} markets, {len(found)} in range", file=sys.stderr)
            if not cursor or not batch:
                break
        return 200

    print("Listing markets (live tier)…", file=sys.stderr)
    status = page_through("/markets", {"series_ticker": SERIES, "min_close_ts": min_ts,
                                       "max_close_ts": max_ts}, "live")
    if status != 200:  # some filter combos are rejected — fall back to series only
        page_through("/markets", {"series_ticker": SERIES}, "live")

    # Historical tier: settled markets older than the cutoff live here.
    status, cutoff = api.get("/historical/cutoff")
    settled_cutoff = parse_ts((cutoff or {}).get("market_settled_ts")) if status == 200 else None
    if settled_cutoff is None or settled_cutoff > start:
        print("Listing markets (historical tier)…", file=sys.stderr)
        status = page_through("/historical/markets", {"series_ticker": SERIES, "min_close_ts": min_ts,
                                                      "max_close_ts": max_ts}, "historical")
        if status != 200:
            page_through("/historical/markets", {"series_ticker": SERIES}, "historical")

    markets = sorted(found.values(), key=lambda m: m["close_time"])
    return markets, settled_cutoff


def get_candles(api: Api, market: dict, settled_cutoff: datetime | None, use_cache: bool) -> list[dict]:
    ticker = market["ticker"]
    if use_cache:
        cached = api.cache_load("candles", ticker)
        if cached is not None:
            return cached

    close = parse_ts(market["close_time"])
    open_ = parse_ts(market.get("open_time")) or (close - timedelta(minutes=15))
    params = {
        "start_ts": int((open_ - timedelta(minutes=1)).timestamp()),
        "end_ts": int(close.timestamp()),
        "period_interval": 1,
    }
    live_path = f"/series/{SERIES}/markets/{ticker}/candlesticks"
    hist_path = f"/historical/markets/{ticker}/candlesticks"
    settled = parse_ts(market.get("settlement_ts")) or close
    order = [hist_path, live_path] if (settled_cutoff and settled < settled_cutoff) else [live_path, hist_path]

    candles: list[dict] = []
    for path in order:
        status, data = api.get(path, params)
        if status == 200 and data and data.get("candlesticks"):
            candles = data["candlesticks"]
            break

    # Only cache finished markets with data (settled markets never change).
    if candles and market.get("result") in ("yes", "no"):
        api.cache_save("candles", ticker, candles)
    return candles


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------
def minute_rows(market: dict, candles: list[dict]) -> list[dict]:
    """One row per 1-minute candle, labelled by minutes left at the START of
    that minute (15 = first minute of the window, 1 = last)."""
    close = parse_ts(market["close_time"])
    rows = []
    for c in candles:
        end = c.get("end_period_ts")
        if end is None:
            continue
        start_dt = datetime.fromtimestamp(end - 60, tz=timezone.utc)
        mins_left = round((close - start_dt).total_seconds() / 60)
        if mins_left < 1 or mins_left > 60:
            continue
        yes_ask_low = dollars(c.get("yes_ask"), "low")
        yes_bid_high = dollars(c.get("yes_bid"), "high")
        # Best NO ask in the minute = 1 - highest YES bid.
        no_ask_low = (1 - yes_bid_high) if yes_bid_high not in (None, 0) else None
        # A YES ask of 0 or >=1 means "no ask on the book"
        if yes_ask_low is not None and (yes_ask_low <= 0 or yes_ask_low >= 1):
            yes_ask_low = None
        rows.append({
            "minutes_left": mins_left,
            "minute_start": start_dt,
            "yes_ask_low": yes_ask_low,
            "no_ask_low": no_ask_low,
            "volume": c.get("volume_fp", c.get("volume")),
        })
    return rows


def hits_in_row(row: dict, lo: float, hi: float, side: str) -> list[tuple[str, float]]:
    out = []
    eps = 1e-9
    if side in ("yes", "either") and row["yes_ask_low"] is not None and lo - eps <= row["yes_ask_low"] <= hi + eps:
        out.append(("yes", row["yes_ask_low"]))
    if side in ("no", "either") and row["no_ask_low"] is not None and lo - eps <= row["no_ask_low"] <= hi + eps:
        out.append(("no", row["no_ask_low"]))
    return out


def analyze(markets_with_candles, args, tz):
    lo = args.min_price / 100.0
    hi = args.price / 100.0
    target_band = set(range(args.minutes_left - args.tolerance, args.minutes_left + args.tolerance + 1))

    per_window = []
    profile = defaultdict(lambda: [0, 0, 0])  # minutes_left -> [windows_with_data, windows_hit, hits_that_won]

    for market, candles in markets_with_candles:
        result = market.get("result")
        rows = minute_rows(market, candles)
        if not rows:
            continue
        by_min = {r["minutes_left"]: r for r in rows}
        close = parse_ts(market["close_time"])

        # availability profile across the whole window
        all_hit_minutes = []
        for m, r in sorted(by_min.items(), reverse=True):
            h = hits_in_row(r, lo, hi, args.side)
            profile[m][0] += 1
            if h:
                profile[m][1] += 1
                all_hit_minutes.append(m)
                if any(s == result for s, _ in h):
                    profile[m][2] += 1

        # the decision point: earliest matching minute inside the target band
        entry = None
        for m in sorted(target_band, reverse=True):
            r = by_min.get(m)
            if not r:
                continue
            h = hits_in_row(r, lo, hi, args.side)
            if h:
                s, ask = min(h, key=lambda x: x[1])
                entry = (m, s, ask, r["minute_start"])
                break

        have_target = any(m in by_min for m in target_band)
        per_window.append({
            "ticker": market["ticker"],
            "close_local": close.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
            "result": result or "",
            "has_target_minute": have_target,
            "hit": entry is not None,
            "hit_minutes_left": entry[0] if entry else "",
            "hit_time_local": entry[3].astimezone(tz).strftime("%Y-%m-%d %H:%M") if entry else "",
            "hit_side": entry[1] if entry else "",
            "best_ask_cents": round(entry[2] * 100, 2) if entry else "",
            "won": (entry[1] == result) if entry else "",
            "all_minutes_left_at_or_below_price": " ".join(str(m) for m in all_hit_minutes),
        })
    return per_window, profile


def report(per_window, profile, args, n_markets, tz_name):
    hi = args.price / 100.0
    entry_price = hi  # conservative: assume you paid your limit
    eligible = [w for w in per_window if w["has_target_minute"] and w["result"] in ("yes", "no")]
    hits = [w for w in eligible if w["hit"]]
    wins = [w for w in hits if w["won"] is True]

    price_txt = (f"{args.min_price:g}¢–{args.price:g}¢" if args.min_price > 0 else f"≤ {args.price:g}¢")
    band = (f"{args.minutes_left} min left" if args.tolerance == 0
            else f"{args.minutes_left}±{args.tolerance} min left")

    print()
    print("=" * 66)
    print(f" KXBTC15M  |  last {args.days} days  |  ask {price_txt}  |  {band}  |  side: {args.side}")
    print("=" * 66)
    print(f" Markets found:                    {n_markets}")
    print(f" Settled windows with candle data: {len(eligible)}")
    if not eligible:
        print("\n No usable windows — check the date range or run with --verbose.")
        return
    print(f" Windows where price was available:{len(hits):>5}  ({len(hits)/len(eligible):.1%})")
    if hits:
        wr = len(wins) / len(hits)
        print(f" …of those, the cheap side WON:    {len(wins):>5}  ({wr:.1%})")
        print(f" Break-even win rate at {args.price:g}¢:      {entry_price:.1%}  (before fees)")

        n = args.contracts
        buy_fee = 0.0 if args.fee_mode == "maker" else fee(TAKER_RATE, n, entry_price)
        cost = n * entry_price + buy_fee
        gross = len(wins) * n * 1.0 - len(hits) * cost
        per_contract = gross / (len(hits) * n)
        print()
        print(f" Hypothetical: buy {n} contract(s) at {args.price:g}¢ ({args.fee_mode}) every time it was available,")
        print(f" hold to settlement (no fee on settlement).")
        print(f"   fee per order:          ${buy_fee:.2f}   (cost per order ${cost:.2f})")
        print(f"   total P&L:              ${gross:,.2f} over {len(hits)} trades")
        print(f"   P&L per contract:       {per_contract*100:+.2f}¢")

    print()
    print(f" Availability by minutes left (ask {price_txt}, side: {args.side})")
    print("   min_left  windows  available   avail%   cheap-side won")
    for m in sorted(profile.keys(), reverse=True):
        if m > 15:
            continue
        tot, hit, won = profile[m]
        mark = "  <-- target" if abs(m - args.minutes_left) <= args.tolerance else ""
        won_txt = f"{won}/{hit} ({won/hit:.0%})" if hit else "-"
        print(f"   {m:>8}  {tot:>7}  {hit:>9}   {hit/tot if tot else 0:>6.1%}   {won_txt}{mark}")

    if hits:
        print()
        print(f" Most recent windows where it was available (times in {tz_name}):")
        for w in hits[-10:]:
            print(f"   {w['hit_time_local']}  {w['ticker']:<28} {w['hit_side'].upper():<3} "
                  f"ask {w['best_ask_cents']:>5}¢  → settled {w['result'].upper()}"
                  f"{'  WIN' if w['won'] else ''}")


# --------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Scan Kalshi BTC 15-minute markets for cheap contracts at a given time left.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--days", type=int, default=30, help="lookback period in days")
    ap.add_argument("--minutes-left", type=int, default=10,
                    help="minutes remaining in the window at decision time (1–15)")
    ap.add_argument("--tolerance", type=int, default=0,
                    help="also accept minutes within ± this many of --minutes-left")
    ap.add_argument("--price", type=float, default=2,
                    help="max ask price in cents (e.g. 2 = 2¢; decimals allowed)")
    ap.add_argument("--min-price", type=float, default=0,
                    help="min ask price in cents (set equal to --price for an exact price)")
    ap.add_argument("--side", choices=["yes", "no", "either"], default="either",
                    help="which contract side to look for")
    ap.add_argument("--contracts", type=int, default=1, help="order size for the fee/P&L calc")
    ap.add_argument("--fee-mode", choices=["taker", "maker"], default="taker",
                    help="taker pays round_up(0.07·C·P·(1−P)); maker assumed free on KXBTC15M")
    ap.add_argument("--csv", default="kxbtc15m_scan.csv", help="per-window output CSV path")
    ap.add_argument("--tz", default="America/Chicago", help="timezone for displayed times")
    ap.add_argument("--rps", type=float, default=8.0, help="max API requests per second")
    ap.add_argument("--cache-dir", default="kalshi_cache", help="where to cache candle data")
    ap.add_argument("--no-cache", action="store_true", help="ignore and don't write the cache")
    ap.add_argument("--base-url", default=os.environ.get("KALSHI_BASE_URL", BASE_URL))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    if not 1 <= args.minutes_left <= 15:
        ap.error("--minutes-left must be between 1 and 15")
    if not 0 < args.price < 100 or args.min_price > args.price:
        ap.error("need 0 < --price < 100 and --min-price <= --price")

    tz = ZoneInfo(args.tz) if ZoneInfo else timezone.utc
    api = Api(args.base_url, args.rps, Path(args.cache_dir), args.verbose)

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    markets, settled_cutoff = list_markets(api, start, end, not args.no_cache)
    markets = [m for m in markets if m.get("result") in ("yes", "no")]
    print(f"Found {len(markets)} settled windows. Fetching 1-minute candles…", file=sys.stderr)

    data = []
    t0 = time.monotonic()
    for i, m in enumerate(markets, 1):
        data.append((m, get_candles(api, m, settled_cutoff, not args.no_cache)))
        if i % 100 == 0 or i == len(markets):
            el = time.monotonic() - t0
            print(f"  {i}/{len(markets)} windows  ({el:.0f}s, {api.calls} API calls)", file=sys.stderr)

    per_window, profile = analyze(data, args, tz)
    report(per_window, profile, args, len(markets), args.tz)

    if per_window:
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(per_window[0].keys()))
            w.writeheader()
            w.writerows(per_window)
        print(f"\n Per-window detail written to {args.csv}")


if __name__ == "__main__":
    main()