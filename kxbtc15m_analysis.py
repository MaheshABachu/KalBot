#!/usr/bin/env python3
"""
kxbtc15m_analysis.py — Strategy research on cached KXBTC15M 1-minute candles.

Reads every window in ./kalshi_cache/candles/ (written by kalshi_btc15m_scan.py) and tests:

  HOLD  : at a decision point (r minutes left), buy a side at its ask and hold
          to settlement. Win rate / EV by price bucket, minutes left, momentum,
          spread, time of day.
  SCALP : buy a side at its ask, exit at its bid after k minutes or on a
          take-profit / stop-loss trigger. Win rate / EV by the same features.

Realism rules
-------------
* Decisions use only data up to the CLOSE of a minute candle; entry = that
  candle's closing ask (no peeking at the minute's low/high).
* Exits use closing bids of later candles (TP/SL checked on closes only).
* Taker fee on every fill: ceil(0.07 * C * P * (1-P)) per order, computed for
  a 100-contract order and expressed per contract. Settlement is free.
* Results are split chronologically: first 70% of windows = TRAIN (pick
  rules), last 30% = TEST (out-of-sample check).

Settlement is inferred from the last candle's quotes (bid >= 0.90 -> YES,
ask <= 0.10 -> NO) and cross-checked against kxbtc15m_scan.csv.
"""
from __future__ import annotations

import csv
import glob
import json
import math
import os
import re
from collections import defaultdict
from datetime import datetime

CACHE = "kalshi_cache/candles"
FEE_RATE = 0.07
ORDER_SIZE = 100
MON = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}


def fee_pc(p: float) -> float:
    """Per-contract taker fee for a 100-lot at price p (dollars)."""
    return math.ceil(round(FEE_RATE * ORDER_SIZE * p * (1 - p) * 100, 9)) / 100 / ORDER_SIZE


def f(d, k):
    try:
        v = d.get(k + "_dollars")
        return float(v) if v not in (None, "") else None
    except (AttributeError, ValueError):
        return None


def close_et(ticker: str) -> datetime:
    m = re.match(r"KXBTC15M-(\d\d)([A-Z]{3})(\d\d)(\d\d)(\d\d)", ticker)
    yy, mon, dd, hh, mi = m.groups()
    return datetime(2000 + int(yy), MON[mon], int(dd), int(hh), int(mi))


def load():
    known = {}
    if os.path.exists("kxbtc15m_scan.csv"):
        for r in csv.DictReader(open("kxbtc15m_scan.csv")):
            known[r["ticker"]] = r["result"]
    wins, agree, checked, dropped = [], 0, 0, 0
    for path in glob.glob(os.path.join(CACHE, "*.json")):
        tk = os.path.basename(path)[:-5]
        cs = sorted(json.load(open(path)), key=lambda c: c["end_period_ts"])
        if len(cs) != 15:
            dropped += 1
            continue
        bids = [f(c.get("yes_bid", {}), "close") for c in cs]
        asks = [f(c.get("yes_ask", {}), "close") for c in cs]
        vols = [float(c.get("volume_fp") or 0) for c in cs]
        lb, la = bids[-1] or 0, asks[-1] or 1
        res = "yes" if lb >= 0.90 else "no" if la <= 0.10 else None
        if tk in known:
            checked += 1
            agree += res == known[tk]
            res = known[tk]
        if res is None:
            dropped += 1
            continue
        wins.append(dict(ticker=tk, close=close_et(tk), res=res, bid=bids, ask=asks, vol=vols))
    wins.sort(key=lambda w: w["close"])
    print(f"windows loaded: {len(wins)}  (dropped {dropped})  "
          f"result inference agrees with scan CSV: {agree}/{checked}")
    print(f"range (ET close): {wins[0]['close']} -> {wins[-1]['close']}\n")
    return wins


def side_quotes(w, i, side):
    """(ask, bid) for a side at candle i close. NO ask = 1 - YES bid."""
    yb, ya = w["bid"][i], w["ask"][i]
    if yb is None or ya is None or ya <= 0 or ya >= 1:
        return None, None
    return (ya, yb) if side == "yes" else (1 - yb, 1 - ya)


# ---------------------------------------------------------------- features
def bucket(p):
    for lo, hi in [(0, .05), (.05, .10), (.10, .20), (.20, .35), (.35, .50), (.50, .65),
                   (.65, .80), (.80, .90), (.90, .95), (.95, 1.0)]:
        if lo <= p < hi:
            return f"{int(lo*100):02d}-{int(hi*100):02d}c"
    return "na"


def mom_tag(w, i, side, look=3):
    """Did this side's mid rise or fall over the last `look` minutes?"""
    if i - look < 0:
        return "na"
    a0, b0 = side_quotes(w, i - look, side)
    a1, b1 = side_quotes(w, i, side)
    if a0 is None or a1 is None:
        return "na"
    d = (a1 + b1) / 2 - (a0 + b0) / 2
    return "up>5c" if d > .05 else "down>5c" if d < -.05 else "flat"


class Stat:
    __slots__ = ("n", "w", "pnl")

    def __init__(self):
        self.n = self.w = 0
        self.pnl = 0.0

    def add(self, win, pnl):
        self.n += 1
        self.w += win
        self.pnl += pnl

    def row(self):
        if not self.n:
            return "n=0"
        return f"n={self.n:5d}  win={self.w/self.n:6.1%}  EV/contract={self.pnl/self.n*100:+6.2f}c"


def table(title, groups, min_n=30, sort_ev=False, top=None):
    print(f"--- {title}")
    items = [(k, s) for k, s in groups.items() if s.n >= min_n]
    items.sort(key=(lambda kv: -kv[1].pnl / kv[1].n) if sort_ev else (lambda kv: kv[0]))
    for k, s in items[:top]:
        print(f"  {str(k):38s} {s.row()}")
    print()


# ---------------------------------------------------------------- HOLD
def hold_trades(wins, r_set=range(1, 15)):
    """Yield (window, r, side, entry, won, pnl, features) for every decision
    point r (minutes left after candle close) and both sides."""
    for w in wins:
        for r in r_set:
            i = 14 - r
            for side in ("yes", "no"):
                a, b = side_quotes(w, i, side)
                if a is None or a < .01 or a > .99:
                    continue
                won = w["res"] == side
                pnl = (1 if won else 0) - a - fee_pc(a)
                yield w, r, side, a, won, pnl, dict(
                    bucket=bucket(a), mom=mom_tag(w, i, side), spread=round((a - b) * 100),
                    hour=w["close"].hour)


def run_hold(wins, label):
    print(f"================ HOLD TO SETTLEMENT [{label}] ================")
    by_b, by_rb, by_bm, by_hr, by_sp = (defaultdict(Stat) for _ in range(5))
    for w, r, side, a, won, pnl, ft in hold_trades(wins):
        by_b[ft["bucket"]].add(won, pnl)
        rgrp = "r=1-2" if r <= 2 else "r=3-5" if r <= 5 else "r=6-9" if r <= 9 else "r=10-14"
        by_rb[(rgrp, ft["bucket"])].add(won, pnl)
        by_bm[(ft["bucket"], ft["mom"])].add(won, pnl)
        if .80 <= a < .95:
            by_hr[ft["hour"]].add(won, pnl)
        by_sp[(ft["bucket"], "spread<=1c" if ft["spread"] <= 1 else "spread>1c")].add(won, pnl)
    table("calibration by entry price (all minutes, both sides)", by_b)
    table("by minutes-left x price — top 15 by EV", by_rb, sort_ev=True, top=15)
    table("by minutes-left x price — bottom 8 by EV", {k: v for k, v in sorted(
        by_rb.items(), key=lambda kv: kv[1].pnl / max(kv[1].n, 1))[:8]}, sort_ev=True)
    table("by price x 3-min momentum — top 12 by EV", by_bm, sort_ev=True, top=12)
    table("favorites 80-95c by hour (ET close)", by_hr, min_n=20)
    return by_rb, by_bm


# ---------------------------------------------------------------- SCALP
def scalp_trade(w, i, side, hold, tp=None, sl=None):
    """Enter at ask on candle i close, exit at bid at TP/SL trigger or after
    `hold` minutes (or at the last tradeable candle, index 13)."""
    a, _ = side_quotes(w, i, side)
    if a is None or a < .03 or a > .97:
        return None
    last = min(i + hold, 13)
    for j in range(i + 1, last + 1):
        _, b = side_quotes(w, j, side)
        if b is None:
            continue
        if (tp and b >= a + tp) or (sl and b <= a - sl) or j == last:
            pnl = b - a - fee_pc(a) - fee_pc(b) if b > 0 else -a - fee_pc(a)
            return pnl
    return None


def run_scalp(wins, label):
    print(f"================ SCALP (enter ask, exit bid) [{label}] ================")
    by_hold, by_cfg = defaultdict(Stat), defaultdict(Stat)
    for w in wins:
        for i in range(0, 13):
            for side in ("yes", "no"):
                a, _ = side_quotes(w, i, side)
                if a is None:
                    continue
                bk, mm = bucket(a), mom_tag(w, i, side, look=2)
                for hold in (1, 2, 3, 5):
                    p = scalp_trade(w, i, side, hold)
                    if p is not None:
                        by_hold[(f"hold={hold}m", bk)].add(p > 0, p)
                for tp, sl in ((.05, .05), (.10, .05), (.10, .10), (.15, .10), (.20, .10)):
                    p = scalp_trade(w, i, side, 13, tp, sl)
                    if p is not None:
                        by_cfg[(f"TP{int(tp*100)}/SL{int(sl*100)}", bk, mm)].add(p > 0, p)
    table("fixed hold by entry price — top 12 by EV", by_hold, sort_ev=True, top=12)
    agg = defaultdict(Stat)
    for (h, _), s in by_hold.items():
        agg[h].n += s.n; agg[h].w += s.w; agg[h].pnl += s.pnl
    table("fixed hold, all prices", agg)
    table("TP/SL x price x 2-min momentum — top 15 by EV", by_cfg, sort_ev=True, top=15, min_n=50)
    return by_cfg


# ---------------------------------------------------------------- candidate bot
def bot_rule(w, r, side, a, ft, lo, hi, rmax, rmin, mom_ok):
    return lo <= a < hi and rmin <= r <= rmax and ft["mom"] in mom_ok and ft["spread"] <= 2


def simulate_bot(wins, params, label):
    """One trade max per window: first decision point that matches."""
    lo, hi, rmax, rmin, mom_ok = params
    trades = []
    for w in wins:
        done = False
        for r in range(14, 0, -1):
            if done:
                break
            i = 14 - r
            for side in ("yes", "no"):
                a, b = side_quotes(w, i, side)
                if a is None:
                    continue
                ft = dict(mom=mom_tag(w, i, side), spread=round((a - b) * 100))
                if bot_rule(w, r, side, a, ft, lo, hi, rmax, rmin, mom_ok):
                    won = w["res"] == side
                    trades.append((w["close"], a, won, (1 if won else 0) - a - fee_pc(a)))
                    done = True
                    break
    if not trades:
        print(f"  [{label}] no trades")
        return trades
    n = len(trades)
    wr = sum(t[2] for t in trades) / n
    ev = sum(t[3] for t in trades) / n
    eq, peak, mdd, losestreak, cur = 0, 0, 0, 0, 0
    for t in trades:
        eq += t[3]
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
        cur = 0 if t[2] else cur + 1
        losestreak = max(losestreak, cur)
    days = (wins[-1]["close"] - wins[0]["close"]).total_seconds() / 86400
    avg_px = sum(t[1] for t in trades) / n
    print(f"  [{label}] trades={n} ({n/days:.1f}/day)  win={wr:.1%}  avg entry={avg_px*100:.1f}c  "
          f"EV={ev*100:+.2f}c/contract  total={eq*100:+.0f}c/contract  maxDD={mdd*100:.0f}c  "
          f"worst losing streak={losestreak}")
    return trades


def main():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    wins = load()
    cut = int(len(wins) * 0.7)
    train, test = wins[:cut], wins[cut:]
    print(f"TRAIN {train[0]['close']} -> {train[-1]['close']} ({len(train)})   "
          f"TEST {test[0]['close']} -> {test[-1]['close']} ({len(test)})\n")
    base = sum(w["res"] == "yes" for w in wins) / len(wins)
    print(f"base rate YES: {base:.1%}\n")

    run_hold(train, "TRAIN")
    run_scalp(train, "TRAIN")

    # Grid-search simple bot rules on TRAIN, report the best few on TEST.
    print("================ BOT RULE SEARCH (one trade / window, hold to settle) ================")
    grid = []
    for lo, hi in [(.60, .80), (.70, .85), (.75, .90), (.80, .90), (.80, .95), (.85, .95), (.90, .97),
                   (.05, .20), (.10, .30), (.30, .50)]:
        for rmin, rmax in [(1, 3), (2, 5), (3, 7), (5, 10), (8, 14), (1, 14)]:
            for mom in (("up>5c", "flat", "down>5c", "na"), ("up>5c",), ("flat",), ("up>5c", "flat"), ("down>5c",)):
                grid.append((lo, hi, rmax, rmin, mom))
    import io, contextlib
    scored = []
    for p in grid:
        with contextlib.redirect_stdout(io.StringIO()):
            t = simulate_bot(train, p, "")
        if len(t) >= 60:
            scored.append((sum(x[3] for x in t) / len(t), p))
    scored.sort(reverse=True)
    print("top TRAIN rules -> TEST:")
    for ev, p in scored[:8]:
        lo, hi, rmax, rmin, mom = p
        lab = f"{int(lo*100)}-{int(hi*100)}c r{rmin}-{rmax} mom={'/'.join(mom)}"
        simulate_bot(train, p, "TRAIN " + lab)
        simulate_bot(test, p, "TEST  " + lab)
        print()


if __name__ == "__main__":
    main()
