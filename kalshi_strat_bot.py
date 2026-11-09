#!/usr/bin/env python3
"""
kalshi_strat_bot.py — PAPER-trades the two strategies from strategies_backtest.py
on live KXBTC15M order books, side by side. Never sends orders (real orders
need the Kalshi V2 order endpoint first). Public data only — no API key.

Every ~1 s it reads the live order book and:
  * logs the quote to strat_ticks_<date>.csv (bid/ask + size at each) — this is
    the real per-second quote recording needed to re-test strategies later;
  * checks each strategy (same rules as the backtest):
      FINAL_TREND  60-15 s left: side's mid up > 10c over the last 60 s,
                   side ask 60-92c -> buy.
      SURGE_HOLD   180-60 s left: side's mid jumped > 10c within 10 s (20..10 s
                   ago) then held within 2c for 10 s, side ask 25-75c -> buy.
  * paper fill = the backtest's execution model: on a signal, an IOC limit at
    ask + 1c is "sent"; the NEXT book read (~1 s later) fills it at that ask if
    ask <= limit, else it is a MISS (no position, keep watching). One position
    per strategy per window, held to settlement. Fee ceil(0.07*C*P*(1-P)).

Logs: strat_trades.csv (one row per paper fill, settled automatically),
      strat_signals.csv (every signal: filled or missed), strat_ticks_<date>.csv.
Stop: Ctrl+C or create a file named STOP_STRAT here.

  python3 kalshi_strat_bot.py                    # run (prod order books, paper only)
  python3 kalshi_strat_bot.py --report           # results per strategy
  python3 kalshi_strat_bot.py --report --last 10 # plus the last 10 trades
"""
from __future__ import annotations

import argparse
import csv
import math
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from kalshi_momo_bot import (PROD_HOST, ApiError, BotApi, append_csv, book_quotes, current_market, log, now_utc,
                             stamp)
from kalshi_trade import parse_ts

HERE = Path(__file__).resolve().parent
TRADES_CSV = HERE / "strat_trades.csv"
SIGNALS_CSV = HERE / "strat_signals.csv"
STOP_FILE = HERE / "STOP_STRAT"

TRADE_FIELDS = ["time_local", "strategy", "ticker", "close_utc", "side", "seconds_left", "signal_ask", "limit",
                "fill", "ask_size", "contracts", "fee_per_contract", "result", "won", "pnl_per_contract",
                "settled_local"]
SIGNAL_FIELDS = ["time_local", "strategy", "ticker", "side", "seconds_left", "signal_ask", "limit", "next_ask",
                 "outcome", "detail"]
TICK_FIELDS = ["time_local", "ticker", "seconds_left", "yes_bid", "yes_ask", "yes_bid_size", "yes_ask_size"]


def fee_pc(p: float, c: int) -> float:
    return math.ceil(round(0.07 * c * p * (1 - p) * 100, 9)) / 100 / c


# --------------------------------------------------------------------------
# Strategies — mirror strategies_backtest.py. h(k) = side mid k seconds ago.
# --------------------------------------------------------------------------
def final_trend(left: float, ask: float, h) -> str | None:
    if not 15 <= left <= 60:
        return None
    now, past = h(0), h(60)
    if now is None or past is None:
        return None
    return "signal" if now - past > 0.10 and 0.60 <= ask <= 0.92 else None


def surge_hold(left: float, ask: float, h) -> str | None:
    if not 60 <= left <= 180:
        return None
    now, m10, m20 = h(0), h(10), h(20)
    if None in (now, m10, m20):
        return None
    return "signal" if m10 - m20 > 0.10 and abs(now - m10) <= 0.02 and 0.25 <= ask <= 0.75 else None


STRATEGIES = {"FINAL_TREND": final_trend, "SURGE_HOLD": surge_hold}


# --------------------------------------------------------------------------
class Bot:
    def __init__(self, a):
        self.a = a
        self.api = BotApi(None, None, a.host)
        self.m: dict = {}        # current market ({} until the first window is found)
        self.close = now_utc()   # forces a market lookup on the first step
        self.hist = []           # [(unix_time, yes_mid)] for the current window
        self.done = set()        # (strategy, ticker) with a position
        self.pending = {}        # strategy -> dict(side, limit, signal_ask, left, t)
        self.last_status = 0.0
        self.last_settle = 0.0
        self.misses = defaultdict(int)

    # ----- helpers
    def mid_ago(self, t: float, k: float, side: str):
        """Side mid k seconds before t: newest sample at/before t-k, max 3 s older."""
        target, best = t - k, None
        for ts, mid in reversed(self.hist):
            if ts <= target:
                best = (ts, mid)
                break
        if best is None or target - best[0] > 3:
            return None
        return best[1] if side == "yes" else 1 - best[1]

    def new_window(self):
        m = current_market(self.api)
        if m is None:
            return False
        if not self.m or m["ticker"] != self.m["ticker"]:
            for s, p in self.pending.items():
                self.signal_row(s, p, None, "miss", "window closed before fill")
            self.pending.clear()
            self.m, self.close, self.hist = m, parse_ts(m["close_time"]), []
            log(f"window {m['ticker']} closes {self.close:%H:%M:%S} UTC")
        return True

    def signal_row(self, strat, p, next_ask, outcome, detail=""):
        append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(
            time_local=stamp(), strategy=strat, ticker=self.m["ticker"], side=p["side"], seconds_left=round(p["left"]),
            signal_ask=p["signal_ask"], limit=p["limit"], next_ask="" if next_ask is None else next_ask,
            outcome=outcome, detail=detail))

    # ----- main step, once per second
    def step(self):
        if not self.m or now_utc() >= self.close:
            if not self.new_window():
                return
        t = time.time()
        left = (self.close - now_utc()).total_seconds()
        q = book_quotes(self.api, self.m["ticker"])
        if q is None:
            return
        yb, ya = q["yes"]
        append_csv(HERE / f"strat_ticks_{datetime.now():%Y-%m-%d}.csv", TICK_FIELDS, dict(
            time_local=stamp(), ticker=self.m["ticker"], seconds_left=round(left, 1), yes_bid=yb, yes_ask=ya,
            yes_bid_size=q["size"]["yes"][0], yes_ask_size=q["size"]["yes"][1]))
        self.hist.append((t, q["yes_mid"]))
        self.hist = [x for x in self.hist if x[0] >= t - 200]

        # 1) resolve orders "sent" on the previous read: IOC fills at this read's ask
        for strat, p in list(self.pending.items()):
            ask_now = q[p["side"]][1]
            if ask_now <= p["limit"] + 1e-9:
                self.fill(strat, p, ask_now, q["size"][p["side"]][1])
            else:
                self.misses[strat] += 1
                self.signal_row(strat, p, ask_now, "miss", "ask moved above limit")
                log(f"{strat}: MISS {p['side'].upper()} limit {p['limit']:.2f}, ask now {ask_now:.2f}")
            del self.pending[strat]

        # 2) new signals
        for strat, fn in STRATEGIES.items():
            if (strat, self.m["ticker"]) in self.done or strat in self.pending:
                continue
            for side in ("yes", "no"):
                ask = q[side][1]
                if fn(left, ask, lambda k, s=side: self.mid_ago(t, k, s)):
                    lim = round(ask + self.a.slippage / 100, 2)
                    self.pending[strat] = dict(side=side, limit=lim, signal_ask=ask, left=left, t=t)
                    log(f"{strat}: SIGNAL {side.upper()} ask {ask:.2f} limit {lim:.2f}, {left:.0f}s left")
                    break

        if t - self.last_status > 60:
            self.last_status = t
            log(f"{self.m['ticker']} {left / 60:4.1f}m left  YES {yb:.2f}/{ya:.2f}  "
                f"open paper positions: {sum(1 for s, k in self.done if k == self.m['ticker'])}")
        if t - self.last_settle > 60:
            self.last_settle = t
            settle(self.api)

    def fill(self, strat, p, price, size):
        c = self.a.contracts
        self.done.add((strat, self.m["ticker"]))
        append_csv(TRADES_CSV, TRADE_FIELDS, dict(
            time_local=stamp(), strategy=strat, ticker=self.m["ticker"], close_utc=self.m["close_time"],
            side=p["side"], seconds_left=round(p["left"]), signal_ask=p["signal_ask"], limit=p["limit"], fill=price,
            ask_size=size, contracts=c, fee_per_contract=round(fee_pc(price, c), 4)))
        self.signal_row(strat, p, price, "filled", f"{size:g} contracts at ask")
        log(f"{strat}: PAPER FILL {c} {p['side'].upper()} @ {price:.2f} (size at ask {size:g})")


# --------------------------------------------------------------------------
def read_trades() -> list[dict]:
    if not TRADES_CSV.exists():
        return []
    with TRADES_CSV.open(newline="") as fh:
        return list(csv.DictReader(fh))


def settle(api: BotApi) -> None:
    rows = read_trades()
    changed = False
    for r in rows:
        if r.get("result") or parse_ts(r["close_utc"]) > now_utc():
            continue
        try:
            res = api.get(f"/markets/{r['ticker']}")["market"].get("result")
        except ApiError:
            continue
        if res not in ("yes", "no"):
            continue
        won = res == r["side"]
        fill = float(r["fill"])
        r.update(result=res, won=int(won), settled_local=stamp(),
                 pnl_per_contract=round((1.0 if won else 0.0) - fill - float(r["fee_per_contract"]), 4))
        changed = True
        log(f"settled {r['strategy']} {r['ticker']} {r['side'].upper()}: {'WIN' if won else 'loss'} "
            f"{r['pnl_per_contract'] * 100:+.1f}c/contract")
    if changed:
        tmp = TRADES_CSV.with_suffix(".tmp")
        with tmp.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=TRADE_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        tmp.replace(TRADES_CSV)


def report(last: int, host: str) -> None:
    settle(BotApi(None, None, host))
    rows = read_trades()
    sigs = list(csv.DictReader(SIGNALS_CSV.open(newline=""))) if SIGNALS_CSV.exists() else []
    backtest = {"FINAL_TREND": "+7.1c, 86% win, ~11/day", "SURGE_HOLD": "+6.0c, 59% win, ~17/day"}
    today = datetime.now().strftime("%Y-%m-%d")
    for strat in STRATEGIES:
        mine = [r for r in rows if r["strategy"] == strat]
        done = [r for r in mine if r.get("result")]
        misses = sum(1 for s in sigs if s["strategy"] == strat and s["outcome"] == "miss")
        print(f"\n{strat}   (backtest: {backtest[strat]})")
        print(f"  paper fills {len(mine)}  settled {len(done)}  pending {len(mine) - len(done)}  missed signals {misses}")
        for label, rs in (("today", [r for r in done if r["time_local"].startswith(today)]), ("all", done)):
            if not rs:
                print(f"  {label:<6} no settled trades")
                continue
            p = [float(r["pnl_per_contract"]) for r in rs]
            n = len(p)
            ev = sum(p) / n
            sd = (sum((x - ev) ** 2 for x in p) / max(n - 1, 1)) ** 0.5
            wr = sum(int(r["won"]) for r in rs) / n
            ent = sum(float(r["fill"]) for r in rs) / n
            print(f"  {label:<6} {n:4d} trades  win {wr:5.1%}  entry {ent * 100:4.1f}c  "
                  f"EV {ev * 100:+5.1f}c +/-{1.96 * sd / math.sqrt(n) * 100:4.1f}c  "
                  f"$@10 {sum(p) * 10:+8.2f}  $@60 {sum(p) * 60:+9.2f}")
        if last:
            for r in mine[-last:]:
                res = (f"{'WIN ' if r['won'] == '1' else 'loss'} {float(r['pnl_per_contract']) * 100:+6.1f}c"
                       if r.get("result") else "pending")
                print(f"    {r['time_local']} {r['ticker']} {r['side'].upper():3} fill {float(r['fill']) * 100:4.1f}c "
                      f"size {r['ask_size']:>6}  {res}")
    print("\nJudge each strategy at ~300 settled trades; until then the +/- range is wider than the edge.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--contracts", type=int, default=10, help="paper size, used for the fee (default 10)")
    ap.add_argument("--slippage", type=float, default=1, help="IOC limit = ask + this many cents (default 1)")
    ap.add_argument("--poll", type=float, default=1.0, help="seconds between book reads (default 1)")
    ap.add_argument("--host", default=PROD_HOST, help="API host (default: production, read-only)")
    ap.add_argument("--report", action="store_true", help="print results and exit")
    ap.add_argument("--last", type=int, default=0, help="with --report: list the last N trades per strategy")
    a = ap.parse_args()
    if a.report:
        return report(a.last, a.host)

    bot = Bot(a)
    log(f"strat bot PAPER mode on {a.host}: {', '.join(STRATEGIES)}; poll {a.poll}s, "
        f"limit ask+{a.slippage:.0f}c, fee @{a.contracts}. Stop: Ctrl+C or touch {STOP_FILE.name}")
    errors = 0
    while not STOP_FILE.exists():
        t0 = time.time()
        try:
            bot.step()
            errors = 0
        except ApiError as e:
            errors += 1
            log(f"API error ({errors}): {e}")
            time.sleep(min(30, 2 * errors))
        time.sleep(max(0.0, a.poll - (time.time() - t0)))
    log("STOP_STRAT found — exiting.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("stopped (Ctrl+C)")
