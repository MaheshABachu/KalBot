#!/usr/bin/env python3
"""
momo_backtest.py — Replay the live momo rule second by second on trade data
from kalshi_trades_scan.py (kalshi_cache/kxbtc15m_1s.csv.gz, one row per
window-second, + kalshi_cache/markets.json for close times).

Quote model
-----------
Kalshi has no historical order book, so quotes are rebuilt from the tape:
  YES ask ~ last price paid by a YES-taker, YES bid ~ last price hit by a
  NO-taker (forward-filled). A quote is usable only if both sides traded within
  --max-age seconds and bid < ask. NO side: ask = 1 - YES bid, bid = 1 - YES ask.

Rule (same defaults as kalshi_momo_bot.py)
------------------------------------------
Poll every --poll seconds. With 300..120 s left, for YES then NO:
  ask in [30c, 50c), side's mid change over the last 180 s > +5c
  (closest poll at/before t-180, within 45 s), spread <= 2c  -> buy.
One trade per window. Fill: IOC limit at ask + 1c, executed --delay seconds
later at that moment's ask; if the ask moved above the limit -> no fill
(that window is used up, like the live bot). Hold to settlement.
Taker fee ceil(0.07 * C * P * (1-P)) per order at --contracts, per contract.

Usage
-----
  python momo_backtest.py                 # live settings: poll 3s, delay 1s
  python momo_backtest.py --poll 60       # once a minute, like the old candle backtest
  python momo_backtest.py --list 20       # also print the last 20 trades
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    LOCAL = ZoneInfo("America/Chicago")
except Exception:  # pragma: no cover
    LOCAL = None

HERE = Path(__file__).resolve().parent
DATASET = HERE / "kalshi_cache" / "kxbtc15m_1s.csv.gz"  # built by kalshi_trades_scan.py
MARKETS = HERE / "kalshi_cache" / "markets.json"


def fee_pc(price: float, contracts: int) -> float:
    raw = 0.07 * contracts * price * (1 - price)
    return math.ceil(round(raw * 100, 9)) / 100 / contracts


def ticker_close(ticker: str) -> datetime:
    """KXBTC15M-26AUG121500-00 -> 2026-08-12 15:00 New York time. The repeated 1 AM hour
    on DST fall-back carries an 'EST' suffix (second occurrence -> fold=1)."""
    code = ticker.split("-")[1]
    t = datetime.strptime(code[:11], "%y%b%d%H%M")
    return t.replace(tzinfo=ZoneInfo("America/New_York"), fold=1 if code.endswith("EST") else 0)


def windows(max_age: int):
    """Yield (market, quotes) per window from the consolidated DATASET.
    quotes[i] = (yes_bid, yes_ask) at i seconds after open, or None if unusable."""
    closes = ({m["ticker"]: m["close_time"] for m in json.loads(MARKETS.read_text(encoding="utf-8"))}
              if MARKETS.exists() else {})
    cur, res, quotes = None, None, []

    def done():
        close = (datetime.fromisoformat(closes[cur].replace("Z", "+00:00")) if cur in closes
                 else ticker_close(cur))
        return dict(ticker=cur, result=res, close=close.astimezone(LOCAL) if LOCAL else close), quotes

    for r in csv.DictReader(gzip.open(DATASET, "rt")):
        if r["ticker"] != cur:
            if cur:
                yield done()
            cur, res, quotes = r["ticker"], r["result"], []
        ok = (r["bid"] and r["ask"] and int(r["bid_age"]) <= max_age and int(r["ask_age"]) <= max_age
              and float(r["bid"]) < float(r["ask"]))
        quotes.append((float(r["bid"]), float(r["ask"])) if ok else None)
    if cur:
        yield done()


def side_q(q, side):
    yb, ya = q
    return (yb, ya) if side == "yes" else (round(1 - ya, 4), round(1 - yb, 4))


def simulate(m: dict, quotes: list, a) -> dict | None:
    """Returns a trade dict, a miss dict, or None."""
    hist = []  # (t, yes_mid) at polls with a usable quote
    for t in range(a.phase, 900, a.poll):
        q = quotes[t]
        if q is None:
            continue
        hist.append((t, (q[0] + q[1]) / 2))
        left = 900 - t
        if not (a.min_left <= left <= a.max_left):
            continue
        target, past = t - a.lookback, None
        for ht, hm in hist:
            if ht <= target:
                past = (ht, hm)
            else:
                break
        if past is None or target - past[0] > 45:
            continue
        d = hist[-1][1] - past[1]
        for side, mom in (("yes", d), ("no", -d)):
            bid, ask = side_q(q, side)
            if not (a.lo / 100 <= ask < a.hi / 100) or mom * 100 <= a.mom:
                continue
            if (ask - bid) * 100 > a.spread + 1e-9:
                continue  # live bot skips this poll, keeps watching
            limit = round(min(ask, a.hi / 100) + a.slip / 100, 2)
            tf = min(t + a.delay, 899)
            qf = quotes[tf]
            fill = side_q(qf, side)[1] if qf else None
            base = dict(ticker=m["ticker"], close=m["close"], side=side, secs_left=left, ask=ask,
                        mom=round(mom * 100, 1))
            if fill is None or fill > limit + 1e-9:
                return dict(base, filled=False)
            won = m["result"] == side
            pnl = (1 if won else 0) - fill - fee_pc(fill, a.contracts)
            out = dict(base, filled=True, fill=fill, won=won, pnl=pnl, stopped=False, hold_pnl=pnl)
            if a.stop_pct:
                stop_out(m, quotes, a, out, side, fill, tf)
            return out
    return None


def stop_out(m, quotes, a, out, side, fill, tf):
    """Stop-loss: at each poll after the fill, if the side's bid <= fill * (1 - stop_pct%),
    sell IOC at bid - slip (filled --delay s later at that moment's bid if still >= limit;
    otherwise retry next poll). Optional --flip: then buy the other side IOC at ask + slip."""
    trigger = fill * (1 - a.stop_pct / 100)
    t = tf + a.poll
    while t < 900 - a.stop_stop:
        q = quotes[t]
        if q is not None and side_q(q, side)[0] <= trigger + 1e-9:
            bid = side_q(q, side)[0]
            limit = round(bid - a.slip / 100, 2)
            tx = min(t + a.delay, 899)
            qx = quotes[tx]
            sell = side_q(qx, side)[0] if qx else None
            if sell is not None and sell >= limit - 1e-9 and sell > 0:
                pnl = sell - fill - fee_pc(fill, a.contracts) - fee_pc(sell, a.contracts)
                out.update(stopped=True, sell=sell, stop_left=900 - t, pnl=pnl, won=False)
                if a.flip:
                    other = "no" if side == "yes" else "yes"
                    oask = side_q(qx, other)[1]
                    olim = round(oask + a.slip / 100, 2)
                    ty = min(tx + a.delay, 899)
                    qy = quotes[ty]
                    ofill = side_q(qy, other)[1] if qy else None
                    if ofill is not None and ofill <= olim + 1e-9 and ofill < 1:
                        fpnl = (1 if m["result"] == other else 0) - ofill - fee_pc(ofill, a.contracts)
                        out.update(flip_fill=ofill, flip_pnl=fpnl, pnl=pnl + fpnl)
                return
        t += a.poll
    return None


def summarize(trades: list[dict], label: str) -> None:
    n = len(trades)
    if not n:
        print(f"  {label:<28} no trades")
        return
    pcs = [t["pnl"] for t in trades]
    ev = sum(pcs) / n
    sd = (sum((x - ev) ** 2 for x in pcs) / max(n - 1, 1)) ** 0.5
    wr = sum(t["won"] for t in trades) / n
    ent = sum(t["fill"] for t in trades) / n
    print(f"  {label:<28} {n:5d} trades  win {wr*100:5.1f}%  entry {ent*100:4.1f}c  "
          f"EV {ev*100:+5.1f}c +/- {sd/n**0.5*100:4.1f}c  "
          f"P&L @10 ${sum(pcs)*10:+8.2f}  @60 ${sum(pcs)*60:+9.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--poll", type=int, default=3, help="seconds between checks (live bot: 3)")
    ap.add_argument("--phase", type=int, default=0, help="first poll second within the window")
    ap.add_argument("--delay", type=int, default=1, help="seconds from signal to fill (default 1)")
    ap.add_argument("--max-age", type=int, default=5, help="max seconds since each side last traded")
    ap.add_argument("--lo", type=float, default=30)
    ap.add_argument("--hi", type=float, default=50)
    ap.add_argument("--min-left", type=int, default=120)
    ap.add_argument("--max-left", type=int, default=300)
    ap.add_argument("--lookback", type=int, default=180)
    ap.add_argument("--mom", type=float, default=5)
    ap.add_argument("--spread", type=float, default=2)
    ap.add_argument("--slip", type=float, default=1, help="IOC limit = ask + this (cents)")
    ap.add_argument("--contracts", type=int, default=10)
    ap.add_argument("--list", type=int, default=0, help="print the last N trades")
    ap.add_argument("--stop-pct", type=float, default=0,
                    help="sell when the side's bid falls this %% below the fill (0 = hold, live bot: 50)")
    ap.add_argument("--stop-stop", type=int, default=0, help="no stop-loss sells in the last N seconds")
    ap.add_argument("--flip", action="store_true", help="after a stop-loss sell, buy the other side")
    a = ap.parse_args()

    if not DATASET.exists():
        raise SystemExit("No data. Run kalshi_trades_scan.py first.")
    trades, misses, nwin = [], 0, 0
    for m, quotes in windows(a.max_age):
        nwin += 1
        r = simulate(m, quotes, a)
        if r is None:
            continue
        if r["filled"]:
            trades.append(r)
        else:
            misses += 1
    if not nwin:
        raise SystemExit("No data. Run kalshi_trades_scan.py first.")

    days = (max(t["close"] for t in trades) - min(t["close"] for t in trades)).days + 1 if trades else 1
    print(f"{nwin} windows  poll {a.poll}s  delay {a.delay}s  ask {a.lo:.0f}-{a.hi:.0f}c  "
          f"mom >{a.mom:.0f}c/{a.lookback}s  spread <={a.spread:.0f}c  limit ask+{a.slip:.0f}c")
    print(f"signals {len(trades) + misses}, filled {len(trades)} (~{len(trades)/days:.1f}/day), "
          f"IOC misses {misses} (ask jumped past limit before fill)\n")
    summarize(trades, "ALL")
    if a.stop_pct:
        st = [t for t in trades if t["stopped"]]
        print(f"  stop-loss {a.stop_pct:g}%: {len(st)} trades stopped out")
        if st:
            saved = sum(t["pnl"] - t["hold_pnl"] for t in st) / len(st)
            would_win = sum(t["hold_pnl"] > 0 for t in st)
            print(f"    of those, {would_win} would have WON if held; avg effect per stopped trade "
                  f"{saved*100:+.1f}c (vs holding)")
            if a.flip:
                fl = [t for t in st if "flip_pnl" in t]
                if fl:
                    print(f"    flips filled {len(fl)}/{len(st)}, flip leg alone EV "
                          f"{sum(t['flip_pnl'] for t in fl)/len(fl)*100:+.1f}c, "
                          f"win {sum(t['flip_pnl'] > 0 for t in fl)}/{len(fl)}")
    half = len(trades) // 2
    summarize(trades[:half], "first half")
    summarize(trades[half:], "second half")
    print()
    weeks = defaultdict(list)
    for t in trades:
        wk = (t["close"] - timedelta(days=t["close"].weekday())).strftime("week of %b %d")
        weeks[wk].append(t)
    for wk, ts in weeks.items():
        summarize(ts, wk)
    print()
    for s in ("yes", "no"):
        summarize([t for t in trades if t["side"] == s], f"side {s.upper()}")
    for lo, hi in ((30, 35), (35, 40), (40, 45), (45, 51)):
        summarize([t for t in trades if lo <= round(t["fill"] * 100) < hi], f"fill {lo}-{hi - 1}c")
    if a.list:
        print()
        for t in trades[-a.list:]:
            print(f"  {t['close']:%m-%d %H:%M} {t['ticker']:<26} {t['side']:<3} {t['secs_left']:3d}s left  "
                  f"ask {t['ask']*100:4.1f} fill {t['fill']*100:4.1f}  mom +{t['mom']:4.1f}c  "
                  f"{'WIN ' if t['won'] else 'loss'} {t['pnl']*100:+6.1f}c")


if __name__ == "__main__":
    main()
