"""Read-only Kalshi public market data, cached to parquet.

No API keys, no auth, no orders -- every endpoint here is public market data.

Endpoints confirmed against docs.kalshi.com (2026-11-06):
  GET /markets         series_ticker, status, min_close_ts, max_close_ts, cursor, limit<=1000
  GET /markets/trades  ticker, min_ts, max_ts, cursor, limit<=1000  (newest first)

Prices arrive as sub-penny decimal strings (`yes_price_dollars`), and sizes as
fractional strings (`count_fp`) -- Kalshi fills sub-contract quantities.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
# KALBOT_DATA_DIR lets git worktrees share one cache instead of copying it.
DATA_DIR = Path(os.environ.get("KALBOT_DATA_DIR")
                or Path(__file__).resolve().parent.parent / "data")
MIN_INTERVAL = 0.25  # s between requests; unauthenticated reads 429 above ~4/s

_session = requests.Session()
_session.headers["User-Agent"] = "kalbot/0.1 (read-only market data)"
_last_request = 0.0


def _get(path: str, params: dict, retries: int = 6) -> dict:
    """GET a public endpoint, throttled, with backoff on 429/5xx."""
    global _last_request
    delay = 1.0
    for attempt in range(retries):
        wait = MIN_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        r = _session.get(BASE_URL + path, params=params, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            if attempt == retries - 1:
                r.raise_for_status()
            time.sleep(float(r.headers.get("Retry-After") or delay))
            delay = min(delay * 2, 30)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"giving up on {path}")


def paginate(path: str, key: str, params: dict, page_limit: int = 100_000) -> list[dict]:
    """Follow Kalshi's `cursor` until it runs out, collecting response[key]."""
    out: list[dict] = []
    cursor, seen = None, set()
    for _ in range(page_limit):
        page = dict(params, cursor=cursor) if cursor else dict(params)
        body = _get(path, page)
        items = body.get(key) or []
        out.extend(items)
        cursor = body.get("cursor")
        # empty page, no cursor, or a cursor we've already followed = done
        if not items or not cursor or cursor in seen:
            break
        seen.add(cursor)
    return out


def _num(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def load_markets(series: str, days: int = 7, refresh: bool = False) -> pd.DataFrame:
    """Settled markets in `series` that closed in the last `days`.

    Columns: ticker, open_time, close_time, target, result, volume.
    `target` is floor_strike (for KXBTC15M, the 60s BRTI average before the
    window opened -- i.e. the level settlement is compared against).
    """
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    path = DATA_DIR / "markets" / f"{series}_{start:%Y%m%d}_{end:%Y%m%d}.parquet"
    if path.exists() and not refresh:
        return pd.read_parquet(path)

    raw = paginate("/markets", "markets", {
        "series_ticker": series,
        "status": "settled",
        "min_close_ts": int(start.timestamp()),
        "max_close_ts": int(end.timestamp()),
        "limit": 1000,
    })
    # `status=settled` comes back as determined/finalized; result is the real test.
    rows = [{
        "ticker": m["ticker"],
        "open_time": m.get("open_time"),
        "close_time": m.get("close_time"),
        "target": _num(m.get("floor_strike", m.get("cap_strike"))),
        "result": m.get("result"),
        "volume": _num(m.get("volume_fp")),
    } for m in raw if m.get("result") in ("yes", "no")]

    df = pd.DataFrame(rows, columns=["ticker", "open_time", "close_time", "target", "result", "volume"])
    for col in ("open_time", "close_time"):
        df[col] = pd.to_datetime(df[col], utc=True, format="ISO8601")
    df = df.sort_values("close_time", ignore_index=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)
    return df


def load_trades(ticker: str, since=None, refresh: bool = False) -> pd.DataFrame:
    """Public trade prints for one market, oldest first.

    Columns: ts, yes_price, no_price, count, taker_side, is_block_trade.
    `since` (a UTC datetime) fetches only trades at or after that time -- the
    tape runs ~47k prints per 15-minute window, so the last few minutes before
    close cost a fraction of the full history.

    A closed market's tape never changes, so the cache is permanent; pass
    refresh=True to re-pull a market that was still open when first fetched.
    """
    trades_dir = DATA_DIR / "trades"
    full = trades_dir / f"{ticker}.parquet"
    path = full if since is None else trades_dir / f"{ticker}_from{int(since.timestamp())}.parquet"
    if path.exists() and not refresh:
        return pd.read_parquet(path)
    # a cached full tape already contains the window -- slice it, don't re-download
    if since is not None and full.exists() and not refresh:
        return pd.read_parquet(full).query("ts >= @since").reset_index(drop=True)
    # Asked for the full tape with only a window cached: hand back the widest
    # window we have. Re-pulling full depth is ~47 requests per market, so a
    # caller that just wants "the trades" should not trip an hours-long
    # download by accident. Pass refresh=True to force the real thing.
    if since is None and not refresh:
        windows = list(trades_dir.glob(f"{ticker}_from*.parquet"))
        if windows:
            widest = min(windows, key=lambda w: int(w.stem.split("_from")[1]))
            print(f"{ticker}: no full tape cached, using {widest.name}", file=sys.stderr)
            return pd.read_parquet(widest)

    params = {"ticker": ticker, "limit": 1000}
    if since is not None:
        params["min_ts"] = int(since.timestamp())
    raw = paginate("/markets/trades", "trades", params)
    df = pd.DataFrame([{
        "ts": t["created_time"],
        "yes_price": _num(t.get("yes_price_dollars")),
        "no_price": _num(t.get("no_price_dollars")),
        "count": _num(t.get("count_fp")),
        "taker_side": t.get("taker_side"),
        # off-book prints; keep the flag so strategies can exclude them
        "is_block_trade": bool(t.get("is_block_trade")),
    } for t in raw], columns=["ts", "yes_price", "no_price", "count", "taker_side", "is_block_trade"])
    df["ts"] = pd.to_datetime(df["ts"], utc=True, format="ISO8601")
    df = df.sort_values("ts", ignore_index=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)
    return df


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Download and cache a Kalshi series to data/")
    ap.add_argument("--series", default="KXBTC15M")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--minutes", type=float, default=5,
                    help="only fetch trades in the last N minutes before close; 0 = full tape")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args(argv)

    markets = load_markets(args.series, args.days, args.refresh)
    print(f"{len(markets)} settled markets", flush=True)
    window = timedelta(minutes=args.minutes) if args.minutes else None
    total = 0
    for i, row in enumerate(markets.itertuples(), 1):
        since = row.close_time - window if window else None
        total += len(load_trades(row.ticker, since, args.refresh))
        print(f"[{i}/{len(markets)}] {row.ticker} cumulative trades={total:,}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
