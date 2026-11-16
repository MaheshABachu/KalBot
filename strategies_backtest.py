#!/usr/bin/env python3
"""
strategies_backtest.py — Three KXBTC15M strategies found in the per-second
trade data, backtested with realistic fills. Research only (needs numpy).

Data: kalshi_cache/kxbtc15m_1s.csv.gz (kalshi_trades_scan.py) — one row per
window-second. YES bid/ask are the last NO-taker / YES-taker prints; checked
against Kalshi's minute-candle quotes they match exactly 93% of the time and
within 1c 99%. A second is tradable only if both sides printed within 5 s and
bid < ask. NO side: ask = 1 - YES bid, bid = 1 - YES ask.

Execution model (same for every strategy)
-----------------------------------------
Signal at second t uses only data up to t. Order = IOC limit at side ask(t)+1c,
filled at second t+1's ask if it is <= the limit; otherwise MISSED (no
position; the bot keeps watching and may fire again — --no-retry ends the window). One trade per window,
hold to settlement. Taker fee ceil(0.07*C*P*(1-P)) at C=10 contracts.

Strategies (all symmetric: they trade YES or NO)
-----------------------------------------------
SURGE_HOLD   180-60 s left: side's mid jumped > 10c within 10 s, then HELD
             (moved <= 2c) for the next 10 s; side ask 25-75c -> buy it. (Late
             in the window a fast move usually means BTC crossed the strike with
             little time left to come back, and moves continue: +7c vs price on
             average. Chasing the jump itself loses that to bad fills — the real
             moves run away before a 1 s-late order fills. Waiting for the new
             price to hold filters out spikes and gets a calm fill.)
FINAL_TREND  60-15 s left: side's mid is up > 10c over the last 60 s and its ask
             is 60-92c -> buy it. (With under a minute left, a side that has
             been winning for a minute rarely loses it; the price lags.)
FLOW_FADE    180-60 s left: over the last 60 s takers bought >= 200 contracts
             and >= 65% of them were one side, yet that side's mid moved
             < +3c -> buy the OTHER side if its ask is 25-75c. (Aggressive
             buying absorbed without moving price = informed liquidity on the
             other side; the over-bought side underperforms.)

Train = first 70% of windows (rules were found here), test = last 30% (unseen).

  python strategies_backtest.py              # all three, train/test/all
  python strategies_backtest.py --list 10    # plus last 10 trades of each
  python strategies_backtest.py --delay 2    # stress: slower fills
"""
from __future__ import annotations

import argparse
import os
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
# --data / KALBOT_DATA: recent = Aug 12-Nov 12 (93 days, rules tuned here), older = Jun 15-Aug 11,
# all = both merged (14,287 windows)
DATASETS = {"recent": "kxbtc15m_1s.csv.gz", "older": "kxbtc15m_1s_older.csv.gz", "all": "kxbtc15m_1s_all.csv.gz"}
DATASET = HERE / "kalshi_cache" / DATASETS[os.environ.get("KALBOT_DATA", "recent")]
MARKETS = HERE / "kalshi_cache" / "markets.json"
MAX_AGE = 5


# ------------------------------------------------------------------ data
def ticker_close_time(tickers: pd.Series) -> pd.Series:
    """KXBTC15M-26AUG121500-00 -> 2026-08-12 15:00 New York time (UTC). The repeated
    1 AM hour on DST fall-back carries an 'EST' suffix. Matches markets.json 100%."""
    code = tickers.str.split("-").str[1]
    est = code.str.endswith("EST").to_numpy()
    t = pd.to_datetime(code.str[:11], format="%y%b%d%H%M")
    return t.dt.tz_localize("America/New_York", ambiguous=~est).dt.tz_convert("UTC")


def load() -> dict:
    df = pd.read_csv(DATASET)
    df["close_time"] = ticker_close_time(df["ticker"])
    if MARKETS.exists():  # prefer Kalshi's own close_time where we have it (identical in practice)
        m = pd.DataFrame(json.loads(MARKETS.read_text(encoding="utf-8")))[["ticker", "close_time"]]
        known = df["ticker"].map(pd.Series(pd.to_datetime(m["close_time"]).to_numpy(), index=m["ticker"]))
        df["close_time"] = known.fillna(df["close_time"])
    df = df.sort_values(["close_time", "sec_left"], ascending=[True, False]).reset_index(drop=True)
    w = int(df["ticker"].nunique())
    if len(df) != w * 900:
        raise SystemExit("dataset is not 900 rows per window; rebuild with kalshi_trades_scan.py --consolidate-only")
    g = lambda c: df[c].to_numpy(float).reshape(w, 900)
    bid, ask = g("bid"), g("ask")
    ok = (g("bid_age") <= MAX_AGE) & (g("ask_age") <= MAX_AGE) & (bid < ask)
    mid = np.where(ok, (bid + ask) / 2, np.nan)
    midf = pd.DataFrame(mid).ffill(axis=1).to_numpy()  # last usable mid (for features only)
    first = lambda c: df[c].to_numpy().reshape(w, 900)[:, 0]
    return dict(bid=bid, ask=ask, ok=ok, midf=midf, yc=np.cumsum(g("yes_ct"), 1), nc=np.cumsum(g("no_ct"), 1),
                yes=(first("result") == "yes"), ticker=first("ticker"),
                close=pd.to_datetime(first("close_time")).tz_convert("America/Chicago"))


def side_ask(d, w, t, side):
    return d["ask"][w, t] if side == "yes" else 1 - d["bid"][w, t]


def side_mid(d, w, t, side):
    m = d["midf"][w, t]
    return m if side == "yes" else 1 - m


def fee_pc(p: float, c: int = 10) -> float:
    return math.ceil(round(0.07 * c * p * (1 - p) * 100, 9)) / 100 / c


# ------------------------------------------------------------ strategies
# Each returns the side to buy at (window w, second t) or None.
def surge_hold(d, w, t):
    if not (60 <= 900 - t <= 180):
        return None
    for side in ("yes", "no"):
        jump = side_mid(d, w, t - 10, side) - side_mid(d, w, t - 20, side)  # the surge: 20..10 s ago
        drift = side_mid(d, w, t, side) - side_mid(d, w, t - 10, side)      # then held for 10 s
        if jump > 0.10 and abs(drift) <= 0.02 and 0.25 <= side_ask(d, w, t, side) <= 0.75:
            return side
    return None


def final_trend(d, w, t):
    if not (15 <= 900 - t <= 60):
        return None
    for side in ("yes", "no"):
        if side_mid(d, w, t, side) - side_mid(d, w, t - 60, side) > 0.10 and 0.60 <= side_ask(d, w, t, side) <= 0.92:
            return side
    return None


def flow_fade(d, w, t):
    if not (60 <= 900 - t <= 180):
        return None
    y = d["yc"][w, t] - d["yc"][w, t - 60]
    n = d["nc"][w, t] - d["nc"][w, t - 60]
    if y + n < 200:
        return None
    heavy = "yes" if y / (y + n) >= 0.65 else "no" if n / (y + n) >= 0.65 else None
    if heavy is None or side_mid(d, w, t, heavy) - side_mid(d, w, t - 60, heavy) >= 0.03:
        return None
    other = "no" if heavy == "yes" else "yes"
    return other if 0.25 <= side_ask(d, w, t, other) <= 0.75 else None


STRATEGIES = {"SURGE_HOLD": surge_hold, "FINAL_TREND": final_trend, "FLOW_FADE": flow_fade}


# -------------------------------------------------------------- engine
def run(d, fn, windows, delay=1, slip=0.01, contracts=10, retry=True):
    trades, misses = [], 0
    for w in windows:
        for t in range(180, 900 - delay):
            if not d["ok"][w, t] or np.isnan(d["midf"][w, t - 60]):
                continue
            side = fn(d, w, t)
            if side is None:
                continue
            limit = side_ask(d, w, t, side) + slip
            tf = t + delay
            fill = side_ask(d, w, tf, side) if d["ok"][w, tf] else None
            if fill is None or fill > limit + 1e-9:
                misses += 1
                if retry:
                    continue  # IOC did not fill: no position, keep watching
            else:
                won = bool(d["yes"][w]) == (side == "yes")
                trades.append(dict(w=w, close=d["close"][w], ticker=d["ticker"][w], side=side, left=900 - t,
                                   fill=fill, won=won, pnl=(1.0 if won else 0.0) - fill - fee_pc(fill, contracts)))
            break  # one position per window
    return trades, misses


def line(label, trades, misses, days):
    n = len(trades)
    if not n:
        return f"  {label:<14} no trades"
    p = np.array([t["pnl"] for t in trades])
    se = p.std(ddof=1) / math.sqrt(n) if n > 1 else 0
    wr = np.mean([t["won"] for t in trades])
    ent = np.mean([t["fill"] for t in trades])
    return (f"  {label:<14}{n:5d} trades ({n / days:4.1f}/day, {misses} missed)  win {wr * 100:5.1f}%  "
            f"entry {ent * 100:4.1f}c  EV {p.mean() * 100:+5.1f}c +/-{1.96 * se * 100:4.1f}c  "
            f"$@10 {p.sum() * 10:+8.2f}  $@60 {p.sum() * 60:+9.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--delay", type=int, default=1, help="seconds from signal to fill (default 1)")
    ap.add_argument("--data", choices=list(DATASETS), help="dataset (default recent, or env KALBOT_DATA)")
    ap.add_argument("--slip", type=float, default=1, help="IOC limit = ask + this many cents (default 1)")
    ap.add_argument("--list", type=int, default=0, help="print the last N trades per strategy")
    ap.add_argument("--no-retry", action="store_true", help="a missed fill uses up the window (stricter)")
    a = ap.parse_args()
    global DATASET
    if a.data:
        DATASET = HERE / "kalshi_cache" / DATASETS[a.data]
    print(f"data: {DATASET.name}")
    d = load()
    W = len(d["yes"])
    cut = int(W * 0.7)
    span = lambda ws: len(ws) / 96  # 96 windows per day
    print(f"{W} windows {d['close'][0]:%b %d} - {d['close'][-1]:%b %d %H:%M}  train {cut} / test {W - cut}  "
          f"fill delay {a.delay}s, limit ask+{a.slip:.0f}c, fee @10 contracts. EV range = 95%.\n")
    for name, fn in STRATEGIES.items():
        print(name)
        for label, ws in (("train", range(0, cut)), ("TEST (unseen)", range(cut, W)), ("all", range(0, W))):
            tr, ms = run(d, fn, ws, a.delay, a.slip / 100, retry=not a.no_retry)
            print(line(label, tr, ms, span(list(ws))))
        if a.list:
            tr, _ = run(d, fn, range(W), a.delay, a.slip / 100, retry=not a.no_retry)
            for t in tr[-a.list:]:
                print(f"    {t['close']:%m-%d %H:%M} {t['side']:<3} {t['left']:3d}s left fill {t['fill'] * 100:4.1f}c "
                      f"{'WIN ' if t['won'] else 'loss'} {t['pnl'] * 100:+6.1f}c")
        print()


if __name__ == "__main__":
    main()
