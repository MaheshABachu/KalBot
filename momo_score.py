#!/usr/bin/env python3
"""
momo_score.py — Score the momo bot's signals against how the markets settled.

Reads momo_signals.csv (written by kalshi_momo_bot.py, dry-run or live), looks
up each signalled market's result on Kalshi's public API (no key needed), and
reports win rate and P&L per contract vs. the backtest.

  python3 momo_score.py                 # summary + per-day table
  python3 momo_score.py --last 20       # also list the last 20 signals
  python3 momo_score.py --slippage 2    # assume you pay ask + 2c instead of +1c

Settled results are cached in momo_results.json so re-runs are fast.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

from kalshi_trade import Kalshi, fnum

HERE = Path(__file__).resolve().parent
SIGNALS = HERE / "momo_signals.csv"
CACHE = HERE / "momo_results.json"
PROD_HOST = "https://api.elections.kalshi.com"
BACKTEST = dict(win=0.475, ev_cents=4.3, per_day=17.6)  # +1c slippage, Oct 6 - Nov 6 2026


def fee_pc(p: float, size: int = 100) -> float:
    return math.ceil(round(0.07 * size * p * (1 - p) * 100, 9)) / 100 / size


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--slippage", type=float, default=1, help="cents paid above ask (default 1)")
    ap.add_argument("--last", type=int, default=0, help="list the last N signals")
    ap.add_argument("--host", default=PROD_HOST)
    a = ap.parse_args()

    if not SIGNALS.exists():
        sys.exit("No momo_signals.csv yet — no signal has fired. Signals only happen 5-2 min before a "
                 "window closes on a qualifying move (~17/day). Check back later.")
    rows = [r for r in csv.DictReader(SIGNALS.open(newline=""))
            if r["action"].startswith(("dry-run: would buy", "ordered"))]
    skipped = sum(1 for r in csv.DictReader(SIGNALS.open(newline="")) if r["action"].startswith("skip"))
    if not rows:
        sys.exit(f"No tradeable signals yet ({skipped} skipped for spread/risk). Check back later.")

    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    api = Kalshi(None, None, a.host)
    for r in rows:
        tk = r["ticker"]
        if cache.get(tk) in ("yes", "no"):
            continue
        try:
            api_res = api.get(f"/markets/{tk}")["market"].get("result")
        except SystemExit as e:
            print(f"warn: lookup failed for {tk}: {e}", file=sys.stderr)
            continue
        if api_res in ("yes", "no"):
            cache[tk] = api_res
    CACHE.write_text(json.dumps(cache))

    trades, pending = [], 0
    for r in rows:
        res = cache.get(r["ticker"])
        if res not in ("yes", "no"):
            pending += 1
            continue
        entry = min(fnum(r["ask"]) + a.slippage / 100, 0.99)
        won = res == r["side"]
        pnl = (1.0 if won else 0.0) - entry - fee_pc(entry)
        trades.append(dict(day=r["time_local"][:10], time=r["time_local"], ticker=r["ticker"],
                           side=r["side"], entry=entry, won=won, pnl=pnl, mom=r["mom_cents"]))

    print(f"\nSignals: {len(rows)} tradeable  ({len(trades)} settled, {pending} pending)   "
          f"{skipped} skipped (spread/risk)")
    if not trades:
        print("Nothing settled yet — windows settle a few minutes after close.")
        return
    n = len(trades)
    wins = sum(t["won"] for t in trades)
    ev = sum(t["pnl"] for t in trades) / n
    sd = (sum((t["pnl"] - ev) ** 2 for t in trades) / n) ** 0.5
    ci = 1.96 * sd / math.sqrt(n)
    days = sorted({t["day"] for t in trades})
    eq = peak = mdd = 0.0
    for t in trades:
        eq += t["pnl"]
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)

    print(f"\n                    LIVE (paper)        BACKTEST")
    print(f"  trades/day        {n/len(days):6.1f}              {BACKTEST['per_day']:.1f}")
    print(f"  win rate          {wins/n:6.1%}              {BACKTEST['win']:.1%}")
    print(f"  avg entry         {sum(t['entry'] for t in trades)/n*100:6.1f}c")
    print(f"  EV / contract     {ev*100:+6.2f}c  ±{ci*100:.1f}c     {BACKTEST['ev_cents']:+.1f}c")
    print(f"  total / contract  ${eq:+.2f}   max drawdown ${mdd:.2f}")
    print(f"  at 10 contracts   ${eq*10:+.2f}      at 60 contracts ${eq*60:+.2f}")

    print("\n  day          trades  wins  P&L/contract")
    by = defaultdict(list)
    for t in trades:
        by[t["day"]].append(t)
    for d in days:
        ts = by[d]
        print(f"  {d}   {len(ts):5d}  {sum(t['won'] for t in ts):4d}   ${sum(t['pnl'] for t in ts):+.2f}")

    print("\nVerdict:", end=" ")
    if n < 100:
        print(f"too early ({n} trades). Need ~300 before judging; noise is ±{ci*100:.0f}c right now.")
    elif ev - ci > 0:
        print("edge looks real so far (whole confidence range above 0).")
    elif ev + ci < 0:
        print("losing — confidence range entirely below 0. Do not go live.")
    elif ev >= 0.03:
        print("tracking the backtest; keep collecting.")
    else:
        print("weaker than backtest; keep collecting before risking money.")

    if a.last:
        print(f"\nLast {a.last}:")
        for t in trades[-a.last:]:
            print(f"  {t['time']}  {t['ticker']}  {t['side'].upper():3s} @ {t['entry']*100:4.1f}c  "
                  f"mom +{t['mom']}c  {'WIN ' if t['won'] else 'loss'}  {t['pnl']*100:+5.1f}c")


if __name__ == "__main__":
    main()
