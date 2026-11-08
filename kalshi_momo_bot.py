#!/usr/bin/env python3
"""
kalshi_momo_bot.py — Late-window momentum bot for Kalshi's BTC 15-minute
up/down markets (series KXBTC15M). DEMO exchange by default.

Strategy (from kxbtc15m_analysis.py backtest, Oct 6 - Nov 6 2026)
------------------------------------------------------------------
With 5 to 2 minutes left in a window, if one side (YES or NO):
  * has an ask between 30c and 50c,
  * has a bid/ask spread of 2c or less, and
  * its mid price rose by more than 5c over the last 3 minutes,
buy it with an immediate-or-cancel limit at ask + 1c, and hold to settlement.
At most one trade per window. No stop-loss.

Backtest: ~17.6 trades/day, ~47% win at ~40c entry, +4c/contract after fees
with 1c slippage. One month of data — treat as unproven.

Setup (one time)
----------------
1. Demo account at https://demo.kalshi.co -> Account -> API Keys -> create.
   You get a KEY ID (uuid) and a PRIVATE KEY file (.key/.pem). Keep both.
2. Put the key ID in apiKey.txt in this folder (or --key-id / KALSHI_KEY_ID).
3. Drop the private key file in this folder (any *.key or *.pem is picked up
   automatically), or pass --key-file / set KALSHI_KEY_FILE.
4. pip install cryptography

Run
---
  python kalshi_momo_bot.py                  # trade on demo, 10 contracts/trade
  python kalshi_momo_bot.py --dry-run        # watch + log signals, no orders, no key needed
  python kalshi_momo_bot.py --contracts 5 --max-daily-loss 25

Stop: Ctrl+C, or create a file named STOP in this folder (bot exits cleanly).

Logs
----
  momo_signals.csv : every signal the bot saw (traded or not, and why)
  momo_trades.csv  : every order sent, fill, and settled P&L
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import sys
import time
import urllib.error
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from kalshi_trade import DEMO_HOST, SERIES, Kalshi, fnum, parse_ts

HERE = Path(__file__).resolve().parent
SIGNALS_CSV = HERE / "momo_signals.csv"
TRADES_CSV = HERE / "momo_trades.csv"
STOP_FILE = HERE / "STOP"
PROD_HOST = "https://api.elections.kalshi.com"

TRADE_FIELDS = ["time_local", "ticker", "side", "seconds_left", "ask", "limit", "mom_cents",
                "count", "filled", "cost", "fees", "order_id", "status", "result", "pnl", "settled_local"]
SIGNAL_FIELDS = ["time_local", "ticker", "side", "seconds_left", "bid", "ask", "spread_cents",
                 "mom_cents", "action", "bid_size", "ask_size"]


# --------------------------------------------------------------------------
# Plumbing
# --------------------------------------------------------------------------
class ApiError(Exception):
    pass


class BotApi(Kalshi):
    """Same auth as kalshi_trade.Kalshi, but raises instead of exiting so a
    network hiccup doesn't kill a long-running bot."""

    def request(self, method, endpoint, params=None, body=None, auth=False):
        try:
            return super().request(method, endpoint, params=params, body=body, auth=auth)
        except SystemExit as e:  # parent calls sys.exit on HTTP errors
            raise ApiError(str(e)) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise ApiError(f"{type(e).__name__}: {e}") from None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def append_csv(path: Path, fields: list[str], row: dict) -> None:
    new = not path.exists()
    with path.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def rewrite_trades(rows: list[dict]) -> None:
    with TRADES_CSV.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=TRADE_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def load_trades() -> list[dict]:
    if not TRADES_CSV.exists():
        return []
    with TRADES_CSV.open(newline="") as fh:
        return list(csv.DictReader(fh))


# --------------------------------------------------------------------------
# Credentials: find key ID and private key file with minimal user effort
# --------------------------------------------------------------------------
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def find_key_id(cli: str | None) -> str | None:
    if cli:
        return cli
    if os.environ.get("KALSHI_KEY_ID"):
        return os.environ["KALSHI_KEY_ID"]
    p = HERE / "apiKey.txt"
    if p.exists():
        m = UUID_RE.search(p.read_text(errors="ignore"))
        if m:
            return m.group(0)
    return None


def find_key_file(cli: str | None) -> str | None:
    if cli:
        return cli
    if os.environ.get("KALSHI_KEY_FILE"):
        return os.environ["KALSHI_KEY_FILE"]
    candidates = []
    for pat in ("*.key", "*.pem", "*.txt"):
        candidates += glob.glob(str(HERE / pat))
    for c in candidates:
        try:
            if "PRIVATE KEY" in Path(c).read_text(errors="ignore")[:200]:
                return c
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------
# Market data
# --------------------------------------------------------------------------
def current_market(api: BotApi) -> dict | None:
    now = now_utc()
    markets, cursor = [], None
    while True:
        resp = api.get("/markets", {"series_ticker": SERIES, "status": "open", "limit": 200, "cursor": cursor})
        markets += resp.get("markets", [])
        cursor = resp.get("cursor")
        if not cursor:
            break
    live = [m for m in markets if parse_ts(m["open_time"]) <= now < parse_ts(m["close_time"])]
    return min(live, key=lambda m: parse_ts(m["close_time"])) if live else None


def quotes(m: dict) -> dict | None:
    """Both sides' bid/ask in dollars, derived from the YES book so the two
    sides are always consistent. None if the book is one-sided."""
    yb, ya = fnum(m.get("yes_bid_dollars")), fnum(m.get("yes_ask_dollars"))
    if not (0 < yb < 1 and 0 < ya < 1 and ya >= yb):
        return None
    return {"yes": (yb, ya), "no": (round(1 - ya, 4), round(1 - yb, 4)), "yes_mid": (yb + ya) / 2}


def book_quotes(api: BotApi, ticker: str) -> dict | None:
    """Live quotes from the order book (refreshes ~4x/second; the /markets
    summary is cached ~10s). Kalshi books hold YES bids and NO bids only:
    YES ask = 1 - best NO bid. Also returns size at the best prices."""
    ob = api.get(f"/markets/{ticker}/orderbook").get("orderbook_fp") or {}
    yes = [(fnum(p), fnum(q)) for p, q in ob.get("yes_dollars") or []]
    no = [(fnum(p), fnum(q)) for p, q in ob.get("no_dollars") or []]
    if not yes or not no:
        return None
    yb, yq = max(yes)
    nb, nq = max(no)
    ya = round(1 - nb, 4)
    if not (0 < yb < 1 and 0 < ya < 1 and ya >= yb):
        return None
    return {"yes": (yb, ya), "no": (nb, round(1 - yb, 4)), "yes_mid": (yb + ya) / 2,
            "size": {"yes": (yq, nq), "no": (nq, yq)}}  # (contracts at bid, contracts at ask)


def seed_history(api: BotApi, m: dict, hist: deque) -> None:
    """Fill the mid-price history from 1-minute candles so a bot started
    mid-window can still trade (public endpoint, no auth)."""
    try:
        close = parse_ts(m["close_time"])
        start = int(parse_ts(m["open_time"]).timestamp()) - 60
        resp = api.get(f"/series/{SERIES}/markets/{m['ticker']}/candlesticks",
                       {"start_ts": start, "end_ts": int(close.timestamp()), "period_interval": 1})
    except ApiError:
        return
    for c in resp.get("candlesticks", []) or []:
        yb = fnum((c.get("yes_bid") or {}).get("close_dollars"))
        ya = fnum((c.get("yes_ask") or {}).get("close_dollars"))
        if 0 < yb < 1 and 0 < ya < 1 and c["end_period_ts"] <= time.time():
            hist.append((float(c["end_period_ts"]), (yb + ya) / 2))


def mid_change(hist: deque, t: float, lookback: float) -> float | None:
    """YES mid now minus YES mid ~lookback seconds ago (closest sample at or
    before t - lookback, within 45s)."""
    if not hist:
        return None
    target = t - lookback
    past = None
    for ts, mid in hist:
        if ts <= target:
            past = (ts, mid)
        else:
            break
    if past is None or target - past[0] > 45:
        return None
    return hist[-1][1] - past[1]


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, api: BotApi, args):
        self.api, self.a = api, args
        self.ticker = None
        self.close = None
        self.hist: deque = deque(maxlen=600)
        self.traded_tickers: set[str] = set()
        self.trades = load_trades()
        for t in self.trades:
            self.traded_tickers.add(t["ticker"])
        self.last_settle_check = 0.0
        self.last_status = 0.0

    # ---------- risk ----------
    def today_pnl_and_count(self) -> tuple[float, int]:
        today = datetime.now().strftime("%Y-%m-%d")
        pnl, n = 0.0, 0
        for t in self.trades:
            if t["time_local"].startswith(today) and fnum(t.get("filled")) > 0:
                n += 1
                if t.get("pnl") not in (None, ""):
                    pnl += fnum(t["pnl"])
                else:  # unsettled: count the whole stake as at risk
                    pnl -= fnum(t["cost"]) + fnum(t["fees"])
        return pnl, n

    def risk_ok(self) -> tuple[bool, str]:
        pnl, n = self.today_pnl_and_count()
        if pnl <= -self.a.max_daily_loss:
            return False, f"daily loss limit hit (${pnl:.2f})"
        if n >= self.a.max_trades_per_day:
            return False, f"max trades/day hit ({n})"
        return True, ""

    # ---------- main loop ----------
    def run(self):
        mode = "DRY-RUN (no orders)" if self.a.dry_run else ("PROD" if self.a.prod else "DEMO")
        log(f"momo bot starting — {mode}, {self.a.contracts} contracts/trade, "
            f"entry {self.a.min_price:.0f}-{self.a.max_price:.0f}c, {self.a.min_left}-{self.a.max_left} min left, "
            f"mom >{self.a.mom_cents:.0f}c/{self.a.lookback}s, daily loss cap ${self.a.max_daily_loss:.0f}")
        if not self.a.dry_run:
            bal = self.api.get("/portfolio/balance", auth=True)
            log(f"balance ${fnum(bal.get('balance_dollars', fnum(bal.get('balance')) / 100)):.2f}")
        while True:
            if STOP_FILE.exists():
                log("STOP file found — exiting.")
                return
            try:
                self.tick()
            except ApiError as e:
                log(f"API error (will retry): {e}")
                time.sleep(5)
            time.sleep(self.a.poll)

    def tick(self):
        t = time.time()
        if self.ticker is None or now_utc() >= self.close:
            m = current_market(self.api)
            if m is None:
                if t - self.last_status > 60:
                    log("no live window right now; waiting")
                    self.last_status = t
                time.sleep(5)
                return
            self.ticker, self.close, self.market = m["ticker"], parse_ts(m["close_time"]), m
            self.hist.clear()
            seed_history(self.api, m, self.hist)
            log(f"new window {self.ticker} closes {self.close.astimezone().strftime('%H:%M')} "
                f"(seeded {len(self.hist)} candles)")
        m = self.market

        q = book_quotes(self.api, self.ticker)
        if q:
            self.hist.append((t, q["yes_mid"]))

        if t - self.last_settle_check > 30:
            self.settle_pending()
            self.last_settle_check = t

        secs_left = (self.close - now_utc()).total_seconds()
        if t - self.last_status > 60:
            pnl, n = self.today_pnl_and_count()
            qs = f"YES {q['yes'][0]:.2f}/{q['yes'][1]:.2f}" if q else "no book"
            log(f"{self.ticker} {secs_left/60:4.1f}m left  {qs}  today: {n} trades, P&L ${pnl:+.2f}")
            self.last_status = t

        if not q or self.ticker in self.traded_tickers:
            return
        if not (self.a.min_left * 60 <= secs_left <= self.a.max_left * 60):
            return
        d = mid_change(self.hist, t, self.a.lookback)
        if d is None:
            return

        for side, mom in (("yes", d), ("no", -d)):
            bid, ask = q[side]
            spread = ask - bid
            if not (self.a.min_price / 100 <= ask < self.a.max_price / 100):
                continue
            if mom * 100 <= self.a.mom_cents:
                continue
            sig = dict(time_local=stamp(), ticker=self.ticker, side=side, seconds_left=round(secs_left),
                       bid=bid, ask=ask, spread_cents=round(spread * 100, 1), mom_cents=round(mom * 100, 1),
                       bid_size=q["size"][side][0], ask_size=q["size"][side][1])
            if spread * 100 > self.a.max_spread + 1e-9:
                append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action="skip: wide spread"))
                continue
            ok, why = self.risk_ok()
            if not ok:
                append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"skip: {why}"))
                log(f"signal {side.upper()} @ {ask:.2f} skipped — {why}")
                self.traded_tickers.add(self.ticker)
                return
            self.enter(m, side, ask, mom, secs_left, sig)
            return

    # ---------- orders ----------
    def enter(self, m, side, ask, mom, secs_left, sig):
        limit = min(round(ask + self.a.slippage / 100, 2), round(self.a.max_price / 100 + self.a.slippage / 100, 2))
        self.traded_tickers.add(self.ticker)  # one attempt per window, filled or not
        log(f"SIGNAL {self.ticker} BUY {self.a.contracts} {side.upper()} ask {ask:.2f} limit {limit:.2f} "
            f"mom +{mom*100:.1f}c, {secs_left/60:.1f}m left")
        row = dict(time_local=stamp(), ticker=self.ticker, side=side, seconds_left=round(secs_left), ask=ask,
                   limit=limit, mom_cents=round(mom * 100, 1), count=self.a.contracts)
        if self.a.dry_run:
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action="dry-run: would buy"))
            return
        order = {
            "ticker": self.ticker, "action": "buy", "side": side, "count": self.a.contracts,
            f"{side}_price_dollars": f"{limit:.4f}", "time_in_force": "immediate_or_cancel",
            "client_order_id": str(uuid.uuid4()), "exchange_index": m.get("exchange_index", -1),
        }
        try:
            resp = self.api.post("/portfolio/orders", order)
        except ApiError as e:
            log(f"order failed: {e}")
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"order error: {e}"[:200]))
            return
        o = resp.get("order", resp)
        filled = fnum(o.get("fill_count_fp", o.get("fill_count")))
        cost = fnum(o.get("taker_fill_cost_dollars")) + fnum(o.get("maker_fill_cost_dollars"))
        fees = fnum(o.get("taker_fees_dollars")) + fnum(o.get("maker_fees_dollars"))
        row.update(filled=filled, cost=round(cost, 4), fees=round(fees, 4),
                   order_id=o.get("order_id"), status=o.get("status"))
        self.trades.append(row)
        append_csv(TRADES_CSV, TRADE_FIELDS, row)
        append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"ordered: filled {filled:g}/{self.a.contracts}"))
        log(f"  -> {o.get('status')}  filled {filled:g}/{self.a.contracts}  cost ${cost:.2f}  fees ${fees:.2f}")
        if self.a.verbose:
            print(json.dumps(o, indent=2))

    def settle_pending(self):
        changed = False
        for t in self.trades:
            if t.get("pnl") not in (None, "") or fnum(t.get("filled")) <= 0:
                continue
            try:
                mk = self.api.get(f"/markets/{t['ticker']}")["market"]
            except ApiError:
                continue
            res = mk.get("result")
            if res not in ("yes", "no"):
                continue
            payout = fnum(t["filled"]) if res == t["side"] else 0.0
            pnl = payout - fnum(t["cost"]) - fnum(t["fees"])
            t.update(result=res, pnl=round(pnl, 4), settled_local=stamp())
            changed = True
            day_pnl, n = self.today_pnl_and_count()
            log(f"SETTLED {t['ticker']} {t['side'].upper()} -> {res.upper()}  P&L ${pnl:+.2f}  "
                f"(today {n} trades, ${day_pnl:+.2f})")
        if changed:
            rewrite_trades(self.trades)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description="KXBTC15M late-window momentum bot (demo by default).",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--key-id", help="API key ID (default: env KALSHI_KEY_ID, then apiKey.txt)")
    p.add_argument("--key-file", help="private key file (default: env KALSHI_KEY_FILE, then *.key/*.pem here)")
    p.add_argument("--contracts", type=int, default=10, help="contracts per trade (default 10)")
    p.add_argument("--max-daily-loss", type=float, default=30.0, help="stop trading for the day below -$X (default 30)")
    p.add_argument("--max-trades-per-day", type=int, default=40)
    p.add_argument("--min-price", type=float, default=30, help="min ask in cents (default 30)")
    p.add_argument("--max-price", type=float, default=50, help="max ask in cents, exclusive (default 50)")
    p.add_argument("--min-left", type=float, default=2, help="earliest exit of entry zone, minutes left (default 2)")
    p.add_argument("--max-left", type=float, default=5, help="entry zone opens at this many minutes left (default 5)")
    p.add_argument("--mom-cents", type=float, default=5, help="required mid rise in cents (default 5)")
    p.add_argument("--lookback", type=int, default=180, help="momentum lookback seconds (default 180)")
    p.add_argument("--max-spread", type=float, default=2, help="max bid/ask spread in cents (default 2)")
    p.add_argument("--slippage", type=float, default=1, help="limit = ask + this many cents (default 1)")
    p.add_argument("--poll", type=float, default=3, help="seconds between quote polls (default 3)")
    p.add_argument("--dry-run", action="store_true", help="log signals only, never send orders")
    p.add_argument("--prod", action="store_true", help="REAL MONEY exchange (asks you to type PROD)")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()

    host = DEMO_HOST
    if a.prod:
        if a.dry_run:
            host = PROD_HOST
        else:
            if input("REAL MONEY. Type PROD to continue: ").strip() != "PROD":
                sys.exit("Aborted.")
            host = PROD_HOST

    key_id, key_file = find_key_id(a.key_id), find_key_file(a.key_file)
    if not a.dry_run:
        if not key_id:
            sys.exit("No API key ID found. Put it in apiKey.txt, or pass --key-id / set KALSHI_KEY_ID.")
        if not key_file:
            sys.exit("No private key file found. Drop the .key/.pem from Kalshi into this folder, "
                     "or pass --key-file / set KALSHI_KEY_FILE.")
        log(f"key id {key_id[:8]}…  key file {Path(key_file).name}")
    api = BotApi(key_id, key_file if not a.dry_run else None, host)
    try:
        Bot(api, a).run()
    except KeyboardInterrupt:
        log("stopped (Ctrl+C).")
    except ApiError as e:
        sys.exit(f"Startup API call failed — check key ID / key file match and are DEMO keys.\n{e}")


if __name__ == "__main__":
    main()
