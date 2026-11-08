#!/usr/bin/env python3
"""
kalshi_accel_bot.py — Acceleration scalper for Kalshi's BTC 15-minute markets
(series KXBTC15M). DEMO exchange by default. EXPERIMENTAL: run --dry-run first.

Every second
------------
  * read the YES bid/ask, compute the mid price
  * velocity     = slope of the mid over the last 10 s            (cents / second)
  * acceleration = (velocity last 10 s - velocity prior 10 s) / 10 (cents / second^2)
    (for the NO side both are negated)
  * log one row to accel_ticks_YYYY-MM-DD.csv
  (quotes come from the order book, ~4 updates/second)

Buy (only after the first 5 minutes of the window, and with >= 2 min left)
-------------------------------------------------------------------------
  the side going up has velocity >= 0.2 c/s AND acceleration >= 0.02 c/s^2,
  ask 20c-90c, spread <= 2c, no open position, cooldown/limits OK
  -> buy at the ask (live: immediate-or-cancel limit at ask + 1c)

Sell (checked every second, first rule that fires wins)
-------------------------------------------------------
  1. stop-loss : bid <= 80% of entry price (20% stop)
  2. time exit : 60 s or less left in the window -> sell at bid
  3. accel = 0 : acceleration <= 0 AND net profit >= 5c/contract after both fees
                 (if profit is under 5c the bot keeps holding)

This file is also the engine for kalshi_velocity_bot.py (3c/s version), which
runs the same code with different defaults, logs and kill file.

Warning: the 1-minute backtest showed buy-ask / sell-bid scalping losing money
(two fees + spread). This bot could not be backtested (needs 1-second data), so
judge it only on dry-run results:  python kalshi_accel_bot.py --report

Run
---
  python kalshi_accel_bot.py --prod --dry-run      # paper trade on real prices, no key
  python kalshi_accel_bot.py                       # trade on DEMO (needs key, see kalshi_momo_bot.py)
  python kalshi_accel_bot.py --report --last 15    # results so far

Stop: Ctrl+C, or create a file named STOP_ACCEL in this folder.
Logs: accel_ticks_YYYY-MM-DD.csv (every second), accel_trades.csv (every trade).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

from kalshi_trade import DEMO_HOST, fnum, parse_ts
from kalshi_momo_bot import (PROD_HOST, ApiError, BotApi, append_csv, book_quotes, current_market,
                             find_key_file, find_key_id, log, now_utc, stamp)

HERE = Path(__file__).resolve().parent

# Each bot = same engine, different defaults + its own logs and kill file.
PROFILES = {
    "accel": dict(name="accel bot", prefix="accel", stop="STOP_ACCEL",
                  window=10, vel_min=0.2, accel_min=0.02, exit_on="accel", exit_vel=0.0, min_profit=5.0),
    "velocity": dict(name="velocity bot", prefix="vel", stop="STOP_VEL",
                     window=5, vel_min=3.0, accel_min=None, exit_on="vel", exit_vel=0.0, min_profit=None),
}

TRADE_FIELDS = ["open_local", "close_local", "ticker", "side", "count", "entry", "exit", "entry_fee",
                "exit_fee", "pnl", "pnl_per_contract", "held_s", "exit_reason", "entry_vel", "entry_accel",
                "mode"]
TICK_FIELDS = ["time_local", "ticker", "seconds_left", "yes_bid", "yes_ask", "yes_mid", "vel_cps",
               "accel_cps2", "position", "note", "yes_bid_size", "yes_ask_size"]


def order_fee(count: float, price: float) -> float:
    """Kalshi taker fee for one order: round_up(0.07 * C * P * (1-P)) to the cent."""
    if count <= 0 or not 0 < price < 1:
        return 0.0
    return math.ceil(round(0.07 * count * price * (1 - price) * 100, 9)) / 100


# --------------------------------------------------------------------------
# Kinematics: velocity + acceleration of the YES mid
# --------------------------------------------------------------------------
def slope(points) -> float | None:
    """Least-squares slope (y per second) of [(t, y), ...]."""
    n = len(points)
    if n < 3:
        return None
    mt = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    den = sum((p[0] - mt) ** 2 for p in points)
    if den <= 0:
        return None
    return sum((p[0] - mt) * (p[1] - my) for p in points) / den


class Kinematics:
    def __init__(self, window: float):
        self.w = window
        self.h: deque = deque()

    def reset(self):
        self.h.clear()

    def add(self, t: float, mid: float):
        self.h.append((t, mid))
        while self.h and self.h[0][0] < t - 3 * self.w:
            self.h.popleft()

    def calc(self, t: float) -> tuple[float | None, float | None]:
        """(velocity c/s, acceleration c/s^2) for YES, or (None, None) until
        there are 2 full windows of history."""
        if not self.h or self.h[0][0] > t - 2 * self.w + 1.5:
            return None, None
        now = [p for p in self.h if p[0] > t - self.w]
        prev = [p for p in self.h if t - 2 * self.w < p[0] <= t - self.w]
        v1, v0 = slope(now), slope(prev)
        if v1 is None or v0 is None:
            return None, None
        return v1 * 100, (v1 - v0) * 100 / self.w


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class AccelBot:
    def __init__(self, api: BotApi, args, profile: dict):
        self.api, self.a, self.prof = api, args, profile
        self.trades_csv = HERE / f"{profile['prefix']}_trades.csv"
        self.stop_file = HERE / profile["stop"]
        self.kin = Kinematics(args.window)
        self.ticker = None
        self.close = None
        self.open_t = None
        self.pos: dict | None = None
        self.pending: list[dict] = []  # positions left open at window close -> settle later
        self.window_entries = 0
        self.cooldown_until = 0.0
        self.last_status = 0.0
        self.last_settle = 0.0
        self.mode = "dry-run" if args.dry_run else ("prod" if args.prod else "demo")

    # ---------- logs / risk ----------
    def tick_log(self, row: dict):
        path = HERE / f"{self.prof['prefix']}_ticks_{datetime.now():%Y-%m-%d}.csv"
        append_csv(path, TICK_FIELDS, row)

    def today(self) -> tuple[float, int]:
        if not self.trades_csv.exists():
            return 0.0, 0
        day = datetime.now().strftime("%Y-%m-%d")
        pnl, n = 0.0, 0
        with self.trades_csv.open(newline="") as fh:
            for r in csv.DictReader(fh):
                if r["open_local"].startswith(day):
                    n += 1
                    pnl += fnum(r["pnl"])
        return pnl, n

    def risk_ok(self) -> tuple[bool, str]:
        pnl, n = self.today()
        if pnl <= -self.a.max_daily_loss:
            return False, f"daily loss limit hit (${pnl:.2f})"
        if n >= self.a.max_trades_per_day:
            return False, f"max trades/day hit ({n})"
        return True, ""

    # ---------- loop ----------
    def run(self):
        a = self.a
        acc_s = "off" if a.accel_min is None else f">= {a.accel_min}c/s^2"
        mp_s = "any P&L" if a.min_profit is None else f"net >= {a.min_profit:g}c"
        sell_s = f"accel <= 0" if a.exit_on == "accel" else f"vel <= {a.exit_vel:g}"
        log(f"{self.prof['name']} starting — {self.mode.upper()}, {a.contracts} contracts/trade, after minute "
            f"{a.start_after:g} of window, buy vel >= {a.vel_min}c/s over {a.window:g}s (accel {acc_s}), "
            f"sell {sell_s} ({mp_s}), ask {a.min_price:g}-{a.max_price:g}c, stop {a.stop_pct:g}%")
        if not a.dry_run:
            bal = self.api.get("/portfolio/balance", auth=True)
            log(f"balance ${fnum(bal.get('balance_dollars')):.2f}")
        while True:
            if self.stop_file.exists():
                log(f"{self.stop_file.name} file found — exiting."
                    + (" WARNING: position still open!" if self.pos else ""))
                return
            t0 = time.time()
            try:
                self.tick()
            except ApiError as e:
                log(f"API error (will retry): {e}")
                time.sleep(2)
            time.sleep(max(0.0, 1.0 - (time.time() - t0)))

    def tick(self):
        t = time.time()
        if self.ticker is None or now_utc() >= self.close:
            if self.pos:
                self.pending.append(self.pos)
                log(f"window closed with open {self.pos['side'].upper()} position — holding to settlement")
                self.pos = None
            m = current_market(self.api)
            if m is None:
                if t - self.last_status > 60:
                    log("no live window right now; waiting")
                    self.last_status = t
                time.sleep(4)
                return
            self.ticker, self.close, self.open_t = m["ticker"], parse_ts(m["close_time"]), parse_ts(m["open_time"])
            self.kin.reset()
            self.window_entries = 0
            log(f"new window {self.ticker} closes {self.close.astimezone():%H:%M}")
            self.market = m
        m = self.market

        q = book_quotes(self.api, self.ticker)
        secs_left = (self.close - now_utc()).total_seconds()
        elapsed = (now_utc() - self.open_t).total_seconds()
        v = acc = None
        if q:
            self.kin.add(t, q["yes_mid"])
            v, acc = self.kin.calc(t)

        note = ""
        if self.pos:
            note = self.manage(q, v, acc, secs_left)
        elif q and v is not None:
            note = self.maybe_enter(m, q, v, acc, secs_left, elapsed, t)

        self.tick_log(dict(
            time_local=stamp(), ticker=self.ticker, seconds_left=round(secs_left),
            yes_bid=q["yes"][0] if q else "", yes_ask=q["yes"][1] if q else "",
            yes_mid=round(q["yes_mid"], 4) if q else "",
            vel_cps="" if v is None else round(v, 4), accel_cps2="" if acc is None else round(acc, 5),
            position=f"{self.pos['side']}@{self.pos['entry']:.2f}" if self.pos else "", note=note,
            yes_bid_size=q["size"]["yes"][0] if q else "", yes_ask_size=q["size"]["yes"][1] if q else ""))

        if t - self.last_settle > 30 and self.pending:
            self.settle_pending()
            self.last_settle = t
        if t - self.last_status > 60:
            pnl, n = self.today()
            vs = "warming up" if v is None else f"vel {v:+.2f}c/s accel {acc:+.3f}c/s²"
            ps = f" | holding {self.pos['side'].upper()} @ {self.pos['entry']:.2f}" if self.pos else ""
            log(f"{self.ticker} {secs_left/60:4.1f}m left  {vs}{ps}  today: {n} trades ${pnl:+.2f}")
            self.last_status = t

    # ---------- entry ----------
    def maybe_enter(self, m, q, v, acc, secs_left, elapsed, t) -> str:
        a = self.a
        if elapsed < a.start_after * 60 or secs_left < a.entry_cutoff * 60:
            return ""
        if t < self.cooldown_until or self.window_entries >= a.max_per_window:
            return ""
        for side, sv, sa in (("yes", v, acc), ("no", -v, -acc)):
            bid, ask = q[side]
            if sv < a.vel_min or (a.accel_min is not None and sa < a.accel_min):
                continue
            if not (a.min_price / 100 <= ask <= a.max_price / 100):
                continue
            if (ask - bid) * 100 > a.max_spread + 1e-9:
                return f"skip {side}: spread"
            ok, why = self.risk_ok()
            if not ok:
                self.cooldown_until = t + 60
                log(f"signal {side.upper()} skipped — {why}")
                return f"skip {side}: {why}"
            return self.enter(m, side, bid, ask, sv, sa, t)
        return ""

    def enter(self, m, side, bid, ask, v, acc, t) -> str:
        a = self.a
        self.window_entries += 1
        self.cooldown_until = t + a.cooldown
        if a.dry_run:
            filled, entry = a.contracts, ask
        else:
            limit = min(round(ask + a.slippage / 100, 2), 0.99)
            o = self.send(side, "buy", a.contracts, limit)
            if o is None:
                return "buy error"
            filled = fnum(o.get("fill_count_fp", o.get("fill_count")))
            cost = fnum(o.get("taker_fill_cost_dollars")) + fnum(o.get("maker_fill_cost_dollars"))
            if filled <= 0:
                log(f"BUY {side.upper()} @ {limit:.2f} did not fill")
                return "buy unfilled"
            entry = cost / filled if cost > 0 else limit
        self.pos = dict(ticker=self.ticker, side=side, count=filled, remaining=filled, entry=entry,
                        entry_fee=order_fee(filled, entry), proceeds=0.0, exit_fee=0.0,
                        opened=t, open_local=stamp(), vel=round(v, 3), accel=round(acc, 4))
        log(f"BUY {filled:g} {side.upper()} @ {entry:.2f}  (vel {v:+.2f}c/s, accel {acc:+.3f}c/s², "
            f"stop {entry * (1 - a.stop_pct / 100):.2f})")
        return f"BUY {side}"

    # ---------- exit ----------
    def manage(self, q, v, acc, secs_left) -> str:
        p, a = self.pos, self.a
        if not q:
            return "hold: no book"
        bid = q[p["side"]][0]
        flip = 1 if p["side"] == "yes" else -1
        if a.exit_on == "accel":
            sig = None if acc is None else acc * flip
            trigger, label = 0.0, "accel0"
        else:
            sig = None if v is None else v * flip
            trigger, label = a.exit_vel, "vel0"
        n = p["remaining"]
        net_pc = bid - p["entry"] - (p["entry_fee"] + order_fee(p["count"], bid)) / p["count"]
        reason = None
        if bid <= p["entry"] * (1 - a.stop_pct / 100):
            reason = "stop"
        elif secs_left <= a.exit_before:
            reason = "time"
        elif sig is not None and sig <= trigger and (a.min_profit is None or net_pc * 100 >= a.min_profit):
            reason = label
        if reason is None:
            return f"hold net {net_pc*100:+.1f}c"
        return self.exit(bid, n, reason)

    def exit(self, bid, n, reason) -> str:
        p, a = self.pos, self.a
        if bid <= 0:
            return "hold: no bid"
        if a.dry_run:
            sold, px = n, bid
        else:
            o = self.send(p["side"], "sell", int(n), round(bid, 2), reduce_only=True)
            if o is None:
                return "sell error"
            sold = fnum(o.get("fill_count_fp", o.get("fill_count")))
            got = fnum(o.get("taker_fill_cost_dollars")) + fnum(o.get("maker_fill_cost_dollars"))
            if sold <= 0:
                return f"sell unfilled ({reason})"
            px = got / sold if got > 0 else bid
        p["proceeds"] += sold * px
        p["exit_fee"] += order_fee(sold, px)
        p["remaining"] -= sold
        if p["remaining"] > 0:
            return f"partial sell {sold:g} ({reason})"
        self.record(p, p["proceeds"] / p["count"], reason)
        self.pos = None
        return f"SELL ({reason})"

    def record(self, p, exit_px, reason):
        pnl = p["proceeds"] - p["count"] * p["entry"] - p["entry_fee"] - p["exit_fee"]
        row = dict(open_local=p["open_local"], close_local=stamp(), ticker=p["ticker"], side=p["side"],
                   count=p["count"], entry=round(p["entry"], 4), exit=round(exit_px, 4),
                   entry_fee=p["entry_fee"], exit_fee=round(p["exit_fee"], 2), pnl=round(pnl, 4),
                   pnl_per_contract=round(pnl / p["count"], 4), held_s=round(time.time() - p["opened"]),
                   exit_reason=reason, entry_vel=p["vel"], entry_accel=p["accel"], mode=self.mode)
        append_csv(self.trades_csv, TRADE_FIELDS, row)
        log(f"SELL {p['side'].upper()} @ {exit_px:.2f} ({reason})  P&L ${pnl:+.2f}  "
            f"({pnl / p['count'] * 100:+.1f}c/contract, held {row['held_s']}s)")

    def settle_pending(self):
        still = []
        for p in self.pending:
            try:
                res = self.api.get(f"/markets/{p['ticker']}")["market"].get("result")
            except ApiError:
                still.append(p)
                continue
            if res not in ("yes", "no"):
                still.append(p)
                continue
            p["proceeds"] += p["remaining"] * (1.0 if res == p["side"] else 0.0)
            p["remaining"] = 0
            self.record(p, p["proceeds"] / p["count"], f"settle:{res}")
        self.pending = still

    # ---------- orders ----------
    def send(self, side, action, count, price, reduce_only=False) -> dict | None:
        order = {"ticker": self.ticker, "action": action, "side": side, "count": int(count),
                 f"{side}_price_dollars": f"{price:.4f}", "time_in_force": "immediate_or_cancel",
                 "client_order_id": str(uuid.uuid4())}
        if reduce_only:
            order["reduce_only"] = True
        try:
            resp = self.api.post("/portfolio/orders", order)
        except ApiError as e:
            log(f"{action} order failed: {e}")
            return None
        o = resp.get("order", resp)
        if self.a.verbose:
            print(json.dumps(o, indent=2))
        return o


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------
def report(profile: dict, last: int):
    path = HERE / f"{profile['prefix']}_trades.csv"
    if not path.exists():
        sys.exit(f"No {path.name} yet — no trade has completed. Entries only happen after minute 5 "
                 "of a window on a fast move. Check back later.")
    rows = list(csv.DictReader(path.open(newline="")))
    if not rows:
        sys.exit("No trades yet.")
    pcs = [fnum(r["pnl_per_contract"]) for r in rows]
    n = len(pcs)
    ev = sum(pcs) / n
    sd = (sum((x - ev) ** 2 for x in pcs) / n) ** 0.5
    ci = 1.96 * sd / math.sqrt(n)
    total = sum(pcs)
    days = sorted({r["open_local"][:10] for r in rows})
    print(f"\n{profile['name'].capitalize()} — {n} trades over {len(days)} day(s)   mode: {', '.join(sorted({r['mode'] for r in rows}))}")
    print(f"  win rate          {sum(x > 0 for x in pcs) / n:6.1%}")
    print(f"  EV / contract     {ev*100:+6.2f}c  ±{ci*100:.1f}c")
    print(f"  total / contract  ${total:+.2f}")
    print(f"  at 10 contracts   ${total*10:+.2f}      at 60 contracts ${total*60:+.2f}")
    print(f"  avg hold          {sum(fnum(r['held_s']) for r in rows) / n:.0f}s")
    print("\n  exit reason   trades  avg c/contract")
    by = defaultdict(list)
    for r, x in zip(rows, pcs):
        by[r["exit_reason"].split(":")[0]].append(x)
    for k, xs in sorted(by.items()):
        print(f"  {k:12s} {len(xs):6d}   {sum(xs) / len(xs) * 100:+6.1f}c")
    print("\n  day          trades  P&L/contract")
    for d in days:
        xs = [x for r, x in zip(rows, pcs) if r["open_local"].startswith(d)]
        print(f"  {d}   {len(xs):5d}   ${sum(xs):+.2f}")
    print("\nVerdict:", f"too early ({n} trades) — need ~300." if n < 300 else
          ("profitable so far" if ev - ci > 0 else "losing — do not go live" if ev + ci < 0 else "unclear; keep collecting"))
    if last:
        print(f"\nLast {last}:")
        for r in rows[-last:]:
            print(f"  {r['open_local']}  {r['side'].upper():3s} {fnum(r['entry'])*100:4.1f}c -> "
                  f"{fnum(r['exit'])*100:5.1f}c  {r['exit_reason']:10s} {fnum(r['pnl_per_contract'])*100:+6.1f}c  "
                  f"held {r['held_s']}s")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(profile_name: str = "accel", doc: str | None = None):
    P = PROFILES[profile_name]
    p = argparse.ArgumentParser(description=f"KXBTC15M {P['name']} (demo by default).",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=doc or __doc__)
    p.add_argument("--key-id")
    p.add_argument("--key-file")
    p.add_argument("--contracts", type=int, default=10)
    p.add_argument("--window", type=float, default=P["window"],
                   help=f"seconds per velocity window (default {P['window']:g})")
    p.add_argument("--vel-min", type=float, default=P["vel_min"],
                   help=f"min velocity c/s to buy (default {P['vel_min']:g})")
    p.add_argument("--accel-min", type=float, default=P["accel_min"],
                   help=f"min acceleration c/s^2 to buy (default {P['accel_min'] if P['accel_min'] is not None else 'off'})")
    p.add_argument("--exit-on", choices=["accel", "vel"], default=P["exit_on"],
                   help=f"sell when acceleration <= 0 or velocity <= --exit-vel (default {P['exit_on']})")
    p.add_argument("--exit-vel", type=float, default=P["exit_vel"], help="with --exit-on vel: trigger c/s (default 0)")
    p.add_argument("--start-after", type=float, default=5, help="no entries before this minute of the window (default 5)")
    p.add_argument("--entry-cutoff", type=float, default=2, help="no entries with fewer minutes left (default 2)")
    p.add_argument("--exit-before", type=float, default=60, help="force sell with this many seconds left (default 60)")
    p.add_argument("--min-price", type=float, default=20, help="min ask in cents (default 20)")
    p.add_argument("--max-price", type=float, default=90, help="max ask in cents (default 90)")
    p.add_argument("--max-spread", type=float, default=2, help="max spread in cents (default 2)")
    p.add_argument("--stop-pct", type=float, default=20, help="stop-loss, %% of entry price (default 20)")
    p.add_argument("--min-profit", type=float, default=P["min_profit"],
                   help=f"min net c/contract before the accel/vel sell fires "
                        f"(default {P['min_profit'] if P['min_profit'] is not None else 'off: any P&L'})")
    p.add_argument("--slippage", type=float, default=1, help="live buy limit = ask + this many cents (default 1)")
    p.add_argument("--cooldown", type=float, default=20, help="seconds after an entry before the next (default 20)")
    p.add_argument("--max-per-window", type=int, default=3)
    p.add_argument("--max-daily-loss", type=float, default=30)
    p.add_argument("--max-trades-per-day", type=int, default=100)
    p.add_argument("--dry-run", action="store_true", help="paper trade: log only, never send orders")
    p.add_argument("--prod", action="store_true", help="REAL MONEY exchange (asks you to type PROD)")
    p.add_argument("--report", action="store_true", help=f"print results from {P['prefix']}_trades.csv and exit")
    p.add_argument("--last", type=int, default=0, help="with --report: list the last N trades")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()

    if a.report:
        report(P, a.last)
        return

    host = DEMO_HOST
    if a.prod:
        if not a.dry_run and input("REAL MONEY. Type PROD to continue: ").strip() != "PROD":
            sys.exit("Aborted.")
        host = PROD_HOST
    key_id, key_file = find_key_id(a.key_id), find_key_file(a.key_file)
    if not a.dry_run and not (key_id and key_file):
        sys.exit("Live trading needs a key ID (apiKey.txt / --key-id) and private key file (--key-file).")
    api = BotApi(key_id, None if a.dry_run else key_file, host)
    try:
        AccelBot(api, a, P).run()
    except KeyboardInterrupt:
        log("stopped (Ctrl+C).")
    except ApiError as e:
        sys.exit(f"Startup API call failed: {e}")


if __name__ == "__main__":
    main()
