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
At most one trade per window.

Stop-loss (--stop-pct, default 50): if the side's best bid falls to half the
average fill price or less (bought at 40c -> bid <= 20c), sell the whole
position IOC at bid - 1c (reduce-only). A partial/missed sell is retried every
poll until the window closes. --stop-pct 0 = hold to settlement as before.
Backtest (momo_backtest.py --stop-pct 50): +0.7c/contract vs holding; small,
within noise. A position bought before a bot restart is not watched.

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
  momo_trades.csv  : every DEMO order sent, fill, and settled P&L
  momo_live_trades.csv : same for REAL-MONEY (--prod) orders; P&L from Kalshi fills
  momo_live_state.json : last known real balance (read by kalbot_web.py)

Double down (--dd-cents X, off by default)
------------------------------------------
After the entry fills, if the side's ask falls X cents or more below the average
fill price while at least --dd-min-left seconds remain, buy --dd-mult x the
filled count once more (IOC at ask + 1c; a missed IOC is retried next poll, up
to 5 tries). The add-on is merged into the same trade row (count/filled/cost/fees
grow; dd_* columns record the add-on), so settlement and Kalshi-fill P&L stay
one row per window. Backtest (scratch momo_variants.py, x1): Aug-Nov +2.7..+3.1c
per window but the add-on leg itself ~0c; Jun-Aug -4.4..-5.7c vs hold -2.5c.
Adds risk, no proven edge: paper-test before real money.

Paper mode (--paper TAG)
------------------------
  python kalshi_momo_bot.py --paper dd10 --poll 1 --min-price 40 --mom-cents 8 --stop-pct 0 --dd-cents 10
No key, no orders: reads the PROD order book, and simulates every order like the
backtest (IOC at ask + 1c, filled at the ask 1 s later if it is still <= the limit,
taker fee on --contracts). Fills go to momo_TAG_trades.csv (settled from the public
market result), signals to momo_TAG_signals.csv; stop with a file STOP_TAG.
Several paper bots can run next to the live bot without sharing any file.

Live (real money)
-----------------
  python kalshi_momo_bot.py --prod --risk-pct 3 --max-daily-loss 4 --yes-real-money
--risk-pct N buys floor(cash * N% / (limit + 2c)) contracts (at least 1),
re-reading the real cash balance before every order. Orders use Kalshi's V2
endpoint (POST /portfolio/events/orders), IOC at ask + 1c.
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import re
import sys
import time
import urllib.error
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kalshi_trade import DEMO_HOST, SERIES, Kalshi, fills_summary, fnum, order_v2, parse_ts

HERE = Path(__file__).resolve().parent
SIGNALS_CSV = HERE / "momo_signals.csv"
TRADES_CSV = HERE / "momo_trades.csv"          # demo; main() switches to LIVE_TRADES_CSV with --prod
LIVE_TRADES_CSV = HERE / "momo_live_trades.csv"
LIVE_STATE = HERE / "momo_live_state.json"
STOP_FILE = HERE / "STOP"
PROD_HOST = "https://api.elections.kalshi.com"

TRADE_FIELDS = ["time_local", "ticker", "side", "seconds_left", "ask", "limit", "mom_cents",
                "count", "filled", "cost", "fees", "order_id", "status", "result", "pnl", "settled_local",
                "balance_before", "fill_source", "stop_count", "stop_proceeds", "stop_fees", "stop_local", "bot_pnl", "pnl_source",
                "dd_count", "dd_cost", "dd_fees", "dd_local"]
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


def ticker_fills(api: BotApi, ticker: str) -> list[dict]:
    out, cursor = [], None
    while True:
        r = api.get("/portfolio/fills", {"ticker": ticker, "limit": 200, "cursor": cursor}, auth=True)
        out += r.get("fills") or []
        cursor = r.get("cursor")
        if not cursor:
            return out


def kalshi_pnl(api: BotApi, ticker: str, result: str) -> tuple[float, int]:
    """Real P&L in dollars on one market from ALL of this account's fills on it (bot orders,
    stop-loss sells and anything placed by hand), settled at `result`. Returns (pnl, fills).
    Every fill is a YES-book trade: book_side 'bid' = +YES (or -NO), 'ask' = -YES (or +NO),
    so P&L = sum(+/-count * (settle - yes_price)) - fees, settle = 1 if YES won else 0."""
    settle = 1.0 if result == "yes" else 0.0
    pnl = 0.0
    fills = ticker_fills(api, ticker)
    for f in fills:
        c, y = fnum(f.get("count_fp")), fnum(f.get("yes_price_dollars"))
        bs = f.get("book_side")
        if bs not in ("bid", "ask"):  # very old fills: plain side/action
            bs = "bid" if (f.get("side") == "yes") == (f.get("action") == "buy") else "ask"
        pnl += (c if bs == "bid" else -c) * (settle - y) - fnum(f.get("fee_cost"))
    return round(pnl, 4), len(fills)


def reconcile(api: BotApi) -> None:
    """Recompute every settled trade's P&L from Kalshi fills and rewrite the trades CSV."""
    rows = load_trades()
    fixed = 0
    for t in rows:
        if fnum(t.get("filled")) <= 0 or t.get("result") not in ("yes", "no"):
            continue
        try:
            real, n = kalshi_pnl(api, t["ticker"], t["result"])
        except ApiError as e:
            print(f"{t['ticker']}: fills lookup failed ({e}); left as is")
            continue
        old = fnum(t.get("pnl"))
        if not t.get("bot_pnl"):
            t["bot_pnl"] = t.get("pnl")
        t.update(pnl=real, pnl_source="kalshi")
        flag = "" if abs(real - old) < 0.005 else f"   <-- was ${old:+.2f}"
        fixed += bool(flag)
        print(f"{t['time_local'][:16]}  {t['ticker']:<26} {t['side']:<3} {n:2d} fills  P&L ${real:+7.2f}{flag}")
    rewrite_trades(rows)
    tot = sum(fnum(t.get("pnl")) for t in rows if t.get("pnl") not in (None, ""))
    print()
    print(f"{fixed} trade(s) corrected. All-time real P&L ${tot:+.2f}. Wrote {TRADES_CSV.name}.")


def taker_fee(price: float, count: float) -> float:
    """Kalshi taker fee for one order in dollars: ceil(0.07 * C * P * (1-P)) cents."""
    return math.ceil(round(0.07 * count * price * (1 - price) * 100, 6)) / 100


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, api: BotApi, args):
        self.api, self.a = api, args
        self.ticker = None
        self.close = None
        self.hist: deque = deque(maxlen=600)
        self.open_mid: float | None = None  # first YES mid of this window (for --trend-risk-pct)
        self.traded_tickers: set[str] = set()
        self.trades = load_trades()
        if self.trades and list(self.trades[0].keys()) != TRADE_FIELDS:
            rewrite_trades(self.trades)  # upgrade an older CSV header (new stop-loss columns)
        self.pos: dict | None = None  # open position this window: {row, side, left, trigger} (or dry-run sim)
        for t in self.trades:
            self.traded_tickers.add(t["ticker"])
        self.last_settle_check = 0.0
        self.last_status = 0.0
        self.last_bal = (0.0, 0.0)  # (dollars, unix time) of the last successful balance read
        self.last_total = 0.0       # all shards together
        self.shard = 2              # exchange_index of KXBTC15M (crypto); refreshed from each market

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
        mode = (f"PAPER '{self.a.paper}' (simulated fills -> {TRADES_CSV.name})" if self.a.paper
                else "DRY-RUN (no orders)" if self.a.dry_run else ("PROD" if self.a.prod else "DEMO"))
        size_txt = (f"{self.a.risk_pct:g}% of cash/trade"
                    + (f" ({self.a.trend_risk_pct:g}% if side within {self.a.trend_cents:g}c of window open or above)"
                       if self.a.trend_risk_pct else "")
                    if self.a.risk_pct and not self.a.dry_run else f"{self.a.contracts} contracts/trade")
        log(f"momo bot starting — {mode}, {size_txt}, poll {self.a.poll:g}s, "
            f"entry {self.a.min_price:.0f}-{self.a.max_price:.0f}c, {self.a.min_left}-{self.a.max_left} min left, "
            f"mom >{self.a.mom_cents:.0f}c/{self.a.lookback}s, daily loss cap ${self.a.max_daily_loss:.0f}, "
            + (f"stop-loss at -{self.a.stop_pct:g}%" if self.a.stop_pct else "no stop-loss")
            + (f", double down x{self.a.dd_mult:g} at -{self.a.dd_cents:g}c" if self.a.dd_cents else "")
            + (" (trend trades only)" if self.a.dd_cents and self.a.dd_trend_only else "")
            + (f", bounce trades {self.a.bounce_contracts} contracts" if self.a.bounce_contracts
               and (self.a.paper or not self.a.risk_pct) else ""))
        if not self.a.dry_run:
            usable = self.balance()
            log(f"balance ${usable:.2f} on exchange #{self.shard} (total ${self.last_total:.2f})"
                + (f", sizing {self.a.risk_pct:g}% of it per trade" if self.a.risk_pct else ""))
            if usable < self.a.min_balance <= self.last_total:
                log(f"WARNING: orders here only use exchange #{self.shard} cash. Move money to it at "
                    f"kalshi.com/account/exchange-indexes or every order fails 'insufficient balance'.")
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
            if m.get("exchange_index") is not None:
                self.shard = int(m["exchange_index"])
            self.hist.clear()
            seed_history(self.api, m, self.hist)
            self.open_mid = self.hist[0][1] if self.hist else None
            log(f"new window {self.ticker} closes {self.close.astimezone().strftime('%H:%M')} "
                f"(seeded {len(self.hist)} candles)")
        m = self.market

        q = book_quotes(self.api, self.ticker)
        if q:
            self.hist.append((t, q["yes_mid"]))
            if self.open_mid is None and (now_utc() - (self.close - timedelta(minutes=15))).total_seconds() < 90:
                self.open_mid = q["yes_mid"]  # only trust a live first quote taken near the open

        if t - self.last_settle_check > 30:
            self.settle_pending()
            self.last_settle_check = t

        secs_left = (self.close - now_utc()).total_seconds()
        if t - self.last_status > 60:
            pnl, n = self.today_pnl_and_count()
            qs = f"YES {q['yes'][0]:.2f}/{q['yes'][1]:.2f}" if q else "no book"
            log(f"{self.ticker} {secs_left/60:4.1f}m left  {qs}  today: {n} trades, P&L ${pnl:+.2f}")
            self.last_status = t

        if q and self.pos and self.pos["ticker"] == self.ticker and self.a.stop_pct:
            self.check_stop(q, secs_left)
        if q and self.pos and self.pos["ticker"] == self.ticker and self.a.dd_cents:
            self.check_double_down(q, secs_left)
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
            from_open = None
            if q and self.open_mid is not None:
                from_open = (q["yes_mid"] - self.open_mid) * (1 if side == "yes" else -1)
            self.enter(m, side, ask, mom, secs_left, sig, from_open)
            return

    # ---------- money ----------
    def balance(self) -> float:
        """Cash in dollars that orders on this market can use. Kalshi keeps cash per exchange
        shard (`exchange_index`; KXBTC15M = 2) and API orders only draw on the market's own
        shard; deposits land on shard 0. Also saves {balance, total} for the dashboard on prod."""
        try:
            bal = self.api.get("/portfolio/balance", auth=True)
        except ApiError:  # balance is rate-limited to ~1 call/s: reuse a recent value
            if time.time() - self.last_bal[1] < 900:
                return self.last_bal[0]
            raise
        total = fnum(bal.get("balance_dollars"), fnum(bal.get("balance")) / 100)
        shards = {int(b.get("exchange_index", -1)): fnum(b.get("balance"))
                  for b in bal.get("balance_breakdown") or []}
        usd = shards.get(self.shard, 0.0) if shards else total
        self.last_bal = (usd, time.time())
        self.last_total = total
        if self.a.prod:
            try:
                LIVE_STATE.write_text(json.dumps({"balance": round(usd, 2), "total": round(total, 2),
                                                  "exchange_index": self.shard, "updated": time.time(),
                                                  "risk_pct": self.a.risk_pct}), encoding="utf-8")
            except OSError:
                pass
        return usd

    def trade_pct(self, from_open: float | None) -> tuple[float, str]:
        """Risk % for this trade: --trend-risk-pct when the side is not more than --trend-cents
        below its price at the window open (move continues the window's trend), else --risk-pct."""
        if not (self.a.trend_risk_pct and self.a.risk_pct) or from_open is None:
            return self.a.risk_pct, ""
        c = from_open * 100
        if c > -self.a.trend_cents:
            return self.a.trend_risk_pct, f"trend {c:+.0f}c since open -> {self.a.trend_risk_pct:g}%"
        return self.a.risk_pct, f"bounce {c:+.0f}c since open -> {self.a.risk_pct:g}%"

    def size(self, limit: float, pct: float | None = None) -> tuple[int, float | None, str]:
        """(contracts, cash balance, reason when 0). Fixed --contracts unless --risk-pct is set."""
        pct = self.a.risk_pct if pct is None else pct
        if not self.a.risk_pct:
            return self.a.contracts, None, ""
        try:
            bal = self.balance()
        except ApiError as e:
            return 0, None, f"balance unavailable ({e})"[:120]
        if bal < self.a.min_balance:
            if self.last_total >= self.a.min_balance:
                return 0, bal, (f"only ${bal:.2f} on exchange #{self.shard} (total ${self.last_total:.2f}); move cash "
                                f"there at kalshi.com/account/exchange-indexes")
            return 0, bal, f"cash ${bal:.2f} below --min-balance ${self.a.min_balance:.2f}"
        per = limit + 0.02  # price + ~2c fee
        n = min(max(1, int(bal * pct / 100 / per)), self.a.max_contracts)
        if n * per > bal:
            return 0, bal, f"can't afford {n} @ {limit:.2f} with ${bal:.2f}"
        return n, bal, ""

    # ---------- orders ----------
    def paper_fill(self, side: str, limit: float) -> float | None:
        """Simulated IOC buy: the side's ask 1 s later if still <= limit (same as the backtest)."""
        time.sleep(1)
        try:
            q = book_quotes(self.api, self.ticker)
        except ApiError:
            return None
        if not q:
            return None
        ask = q[side][1]
        return ask if ask <= limit + 1e-9 else None

    def enter(self, m, side, ask, mom, secs_left, sig, from_open=None):
        limit = min(round(ask + self.a.slippage / 100, 2), round(self.a.max_price / 100 + self.a.slippage / 100, 2))
        self.traded_tickers.add(self.ticker)  # one attempt per window, filled or not
        trend = from_open is not None and from_open * 100 > -self.a.trend_cents
        if self.a.paper:
            n = self.a.contracts if trend or not self.a.bounce_contracts else self.a.bounce_contracts
            ok, why = self.risk_ok()
            if not ok:
                append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"skip: {why}"))
                return
            fill = self.paper_fill(side, limit)
            log(f"PAPER {self.ticker} BUY {n} {side.upper()} ask {ask:.2f} limit {limit:.2f} mom +{mom*100:.1f}c, "
                f"{secs_left/60:.1f}m left [{'trend' if trend else 'bounce'}] -> "
                + (f"filled @ {fill:.2f}" if fill else "IOC missed"))
            if fill is None:
                append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action="paper: IOC missed"))
                return
            row = dict(time_local=stamp(), ticker=self.ticker, side=side, seconds_left=round(secs_left), ask=ask,
                       limit=limit, mom_cents=round(mom * 100, 1), count=n, filled=n, cost=round(n * fill, 4),
                       fees=taker_fee(fill, n), status="paper", fill_source="paper")
            self.trades.append(row)
            append_csv(TRADES_CSV, TRADE_FIELDS, row)
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"paper: filled {n} @ {fill:.2f}"))
            self.pos = dict(ticker=self.ticker, side=side, row=row, left=n,
                            trigger=round(fill * (1 - self.a.stop_pct / 100), 4), sig=sig,
                            entry=fill, base=n, dd_done=False, dd_tries=0, trend=trend)
            return
        if self.a.dry_run:
            log(f"SIGNAL {self.ticker} BUY {side.upper()} ask {ask:.2f} limit {limit:.2f} "
                f"mom +{mom*100:.1f}c, {secs_left/60:.1f}m left (dry run)")
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action="dry-run: would buy"))
            self.pos = dict(ticker=self.ticker, side=side, row=None, left=self.a.contracts,
                            trigger=round(limit * (1 - self.a.stop_pct / 100), 4), sig=sig,
                            entry=limit, base=self.a.contracts, dd_done=False, dd_tries=0, trend=trend)
            return
        pct, sizing = self.trade_pct(from_open)
        count, bal, why = self.size(limit, pct)
        if not count:
            log(f"signal {side.upper()} @ {ask:.2f} skipped - {why}")
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"skip: {why}"))
            return
        log(f"SIGNAL {self.ticker} BUY {count} {side.upper()} ask {ask:.2f} limit {limit:.2f} "
            f"mom +{mom*100:.1f}c, {secs_left/60:.1f}m left" + (f"  [{sizing}]" if sizing else ""))
        row = dict(time_local=stamp(), ticker=self.ticker, side=side, seconds_left=round(secs_left), ask=ask,
                   limit=limit, mom_cents=round(mom * 100, 1), count=count,
                   balance_before="" if bal is None else round(bal, 2))
        sent = int(time.time()) - 5
        o, oid, err = {}, "", ""
        try:
            o = order_v2(self.api, self.ticker, side, "buy", count, limit)
            oid = o.get("order_id", "")
        except ApiError as e:
            # A timeout may still have reached the exchange: look for fills before assuming nothing happened.
            err = str(e)
            log(f"order failed: {err}")
        want = fnum(o.get("fill_count")) if not err else 0.0
        f = None
        for _ in range(3):  # fills can show up a moment after the order response
            try:
                f = (fills_summary(self.api, side, order_id=oid) if oid
                     else fills_summary(self.api, side, ticker=self.ticker, min_ts=sent))
            except ApiError as e:
                log(f"fills lookup failed: {e}")
                f = None
            if err:
                if f and f["filled"] > 0:
                    break  # the "failed" order did reach the exchange
            elif f and f["filled"] >= want - 1e-9:
                break      # fills match what the order says (also true for an IOC that filled 0)
            time.sleep(1)
        if f and f["filled"] > 0:
            filled, cost, fees, src = f["filled"], f["cost"], f["fees"], "fills"
        else:  # fall back to the order response (averages are per contract)
            filled = want
            cost = round(filled * limit, 4)  # conservative: assume we paid the limit
            fees = round(filled * fnum(o.get("average_fee_paid")), 4)
            src = "order-response" if filled else ""
        if err and not filled:
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"order error: {err}"[:200]))
            return
        row.update(filled=filled, cost=round(cost, 4), fees=round(fees, 4), order_id=oid,
                   status="error-but-filled" if err else ("filled" if filled else "no fill"), fill_source=src)
        if filled:
            self.trades.append(row)
            append_csv(TRADES_CSV, TRADE_FIELDS, row)
            self.pos = dict(ticker=self.ticker, side=side, row=row, left=filled,
                            trigger=round(cost / filled * (1 - self.a.stop_pct / 100), 4), sig=sig,
                            entry=round(cost / filled, 4), base=filled, dd_done=False, dd_tries=0, trend=trend)
        append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"ordered: filled {filled:g}/{count}"
                                                    + (f" ({sizing})" if sizing else "")))
        avg = cost / filled if filled else 0.0
        log(f"  -> filled {filled:g}/{count}  avg {avg:.3f}  cost ${cost:.2f}  fees ${fees:.2f}  "
            f"[{src or 'IOC missed'}]")
        if self.a.verbose:
            print(json.dumps(o, indent=2))

    def check_double_down(self, q, secs_left):
        """Double down once: buy --dd-mult x the entry count when the side's ask is
        >= --dd-cents below the average entry price and >= --dd-min-left seconds remain."""
        p = self.pos
        side = p["side"]
        if p["dd_done"] or p["left"] <= 0 or p["dd_tries"] >= 5 or secs_left < self.a.dd_min_left:
            return
        if self.a.dd_trend_only and not p.get("trend"):
            return  # bounce trade: hold, no double down
        bid, ask = q[side]
        if ask > p["entry"] - self.a.dd_cents / 100 + 1e-9:
            return
        if (ask - bid) * 100 > self.a.max_spread + 1e-9:
            return
        limit = round(ask + self.a.slippage / 100, 2)
        count = min(max(1, int(round(p["base"] * self.a.dd_mult))), self.a.max_contracts)
        p["dd_tries"] += 1
        sig = dict(p["sig"], time_local=stamp(), seconds_left=round(secs_left), bid=bid, ask=ask,
                   spread_cents=round((ask - bid) * 100, 1))
        if self.a.paper:
            ok, why = self.risk_ok()
            if not ok:
                append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"double down skip: {why}"))
                p["dd_done"] = True
                return
            fill = self.paper_fill(side, limit)
            if fill is None:
                log(f"PAPER DOUBLE DOWN {self.ticker} {side.upper()} ask {ask:.2f}: IOC missed, retry next poll")
                return
            r = p["row"]
            fee = taker_fee(fill, count)
            r.update(count=fnum(r.get("count")) + count, filled=fnum(r["filled"]) + count,
                     cost=round(fnum(r["cost"]) + count * fill, 4), fees=round(fnum(r["fees"]) + fee, 4),
                     dd_count=count, dd_cost=round(count * fill, 4), dd_fees=fee, dd_local=stamp())
            p["left"] += count
            p["dd_done"] = True
            rewrite_trades(self.trades)
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"paper: double down {count} @ {fill:.2f}"))
            log(f"PAPER DOUBLE DOWN {self.ticker} BUY {count} {side.upper()} @ {fill:.2f} "
                f"(entry {p['entry']:.2f}, {secs_left:.0f}s left)")
            return
        if self.a.dry_run:
            log(f"DOUBLE DOWN {self.ticker} {side.upper()} ask {ask:.2f} <= entry {p['entry']:.2f} - "
                f"{self.a.dd_cents:g}c -> would buy {count} @ {limit:.2f} (dry run)")
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS,
                       dict(sig, action=f"dry-run: double down would buy {count} @ {ask:.2f}"))
            p["dd_done"] = True
            return
        ok, why = self.risk_ok()
        if not ok:
            log(f"double down skipped - {why}")
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"double down skip: {why}"))
            p["dd_done"] = True
            return
        if self.a.risk_pct:
            try:
                bal = self.balance()
            except ApiError as e:
                log(f"double down: balance unavailable ({e}); retry next poll")
                return
            if count * (limit + 0.02) > bal - self.a.min_balance:
                log(f"double down skipped - {count} @ {limit:.2f} needs more than ${bal:.2f} cash allows")
                append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action="double down skip: cash"))
                p["dd_done"] = True
                return
        log(f"DOUBLE DOWN {self.ticker} BUY {count} {side.upper()} ask {ask:.2f} limit {limit:.2f} "
            f"(entry {p['entry']:.2f}, {secs_left:.0f}s left)")
        sent = int(time.time()) - 5
        try:
            o = order_v2(self.api, self.ticker, side, "buy", count, limit)
        except ApiError as e:
            log(f"double down order failed (retry next poll): {e}")
            return
        oid, want = o.get("order_id", ""), fnum(o.get("fill_count"))
        f = None
        for _ in range(3):
            try:
                f = (fills_summary(self.api, side, order_id=oid) if oid
                     else fills_summary(self.api, side, ticker=self.ticker, min_ts=sent))
            except ApiError as e:
                log(f"fills lookup failed: {e}")
            if f and f["filled"] >= want - 1e-9:
                break
            time.sleep(1)
        if f and f["filled"] > 0:
            got, cost, fees = f["filled"], f["cost"], f["fees"]
        else:
            got = want
            cost = round(got * limit, 4)
            fees = round(got * fnum(o.get("average_fee_paid")), 4)
        if not got:
            log("  -> double down IOC missed (ask moved); retry next poll")
            return
        r = p["row"]
        r.update(count=fnum(r.get("count")) + count, filled=round(fnum(r["filled"]) + got, 4),
                 cost=round(fnum(r["cost"]) + cost, 4), fees=round(fnum(r["fees"]) + fees, 4),
                 dd_count=got, dd_cost=round(cost, 4), dd_fees=round(fees, 4), dd_local=stamp())
        p["left"] = round(p["left"] + got, 4)
        p["dd_done"] = True
        rewrite_trades(self.trades)
        append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(sig, action=f"double down: filled {got:g}/{count}"))
        log(f"  -> doubled down {got:g} @ {cost / got:.3f}  fees ${fees:.2f}  (now {p['left']:g} held)")

    def check_stop(self, q, secs_left):
        """Stop-loss: sell what is left of this window's position once its bid <= trigger."""
        p = self.pos
        side = p["side"]
        bid = q[side][0]
        if p["left"] <= 0 or bid > p["trigger"] + 1e-9:
            return
        limit = max(round(bid - self.a.slippage / 100, 2), 0.01)
        if self.a.dry_run:
            log(f"STOP-LOSS {self.ticker} {side.upper()} bid {bid:.2f} <= {p['trigger']:.2f} "
                f"-> would sell {p['left']:g} @ {limit:.2f} (dry run)")
            append_csv(SIGNALS_CSV, SIGNAL_FIELDS, dict(p["sig"], time_local=stamp(), seconds_left=round(secs_left),
                                                         bid=bid, ask=q[side][1],
                                                         action=f"dry-run: stop-loss would sell @ {bid:.2f}"))
            p["left"] = 0
            return
        count = int(round(p["left"]))
        log(f"STOP-LOSS {self.ticker} {side.upper()} bid {bid:.2f} <= {p['trigger']:.2f}: "
            f"selling {count} @ {limit:.2f}")
        try:
            o = order_v2(self.api, self.ticker, side, "sell", count, limit, reduce_only=True)
        except ApiError as e:
            log(f"stop-loss sell failed (retry next poll): {e}")
            return
        oid, want = o.get("order_id", ""), fnum(o.get("fill_count"))
        f = None
        for _ in range(3):
            try:
                f = fills_summary(self.api, side, order_id=oid) if oid else None
            except ApiError as e:
                log(f"fills lookup failed: {e}")
            if not oid or (f and f["filled"] >= want - 1e-9):
                break
            time.sleep(1)
        if f and f["filled"] > 0:
            sold, proceeds, fees = f["filled"], f["cost"], f["fees"]
        else:
            sold = want
            proceeds = round(sold * limit, 4)  # conservative: assume we got the limit
            fees = round(sold * fnum(o.get("average_fee_paid")), 4)
        if not sold:
            log("  -> stop-loss sell missed (bid moved); retry next poll")
            return
        r = p["row"]
        r.update(stop_count=round(fnum(r.get("stop_count")) + sold, 4),
                 stop_proceeds=round(fnum(r.get("stop_proceeds")) + proceeds, 4),
                 stop_fees=round(fnum(r.get("stop_fees")) + fees, 4), stop_local=stamp())
        p["left"] = round(p["left"] - sold, 4)
        rewrite_trades(self.trades)
        loss = fnum(r["stop_proceeds"]) - fnum(r["stop_fees"]) - fnum(r["cost"]) * fnum(r["stop_count"]) / fnum(r["filled"])
        log(f"  -> sold {sold:g} @ {proceeds / sold:.3f}  fees ${fees:.2f}  ({p['left']:g} left)  "
            f"locked-in ${loss:+.2f} before entry fees")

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
            held = fnum(t["filled"]) - fnum(t.get("stop_count"))  # contracts not sold by the stop-loss
            payout = held if res == t["side"] else 0.0
            pnl = (payout + fnum(t.get("stop_proceeds")) - fnum(t.get("stop_fees"))
                   - fnum(t["cost"]) - fnum(t["fees"]))
            t.update(result=res, pnl=round(pnl, 4), bot_pnl=round(pnl, 4), pnl_source="bot", settled_local=stamp())
            try:  # Kalshi's own fills are the truth (also catches trades placed by hand)
                if self.a.paper:
                    raise LookupError
                real, _ = kalshi_pnl(self.api, t["ticker"], res)
                if abs(real - pnl) >= 0.005:
                    log(f"  Kalshi fills say ${real:+.2f} on {t['ticker']} (bot counted ${pnl:+.2f}; manual trade?)")
                pnl = real
                t.update(pnl=real, pnl_source="kalshi")
            except LookupError:
                pass
            except ApiError as e:
                log(f"  fills lookup failed, using bot's own P&L: {e}")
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
    p.add_argument("--stop-pct", type=float, default=50,
                   help="sell when the bid falls this %% below the fill price (default 50; 0 = hold)")
    p.add_argument("--dd-cents", type=float, default=0,
                   help="double down once when the side's ask is this many cents below the entry price (0 = off)")
    p.add_argument("--dd-mult", type=float, default=1,
                   help="double-down size as a multiple of the entry fill (default 1)")
    p.add_argument("--dd-min-left", type=float, default=30,
                   help="no double down with fewer seconds left (default 30)")
    p.add_argument("--dd-trend-only", action="store_true",
                   help="double down only on trend trades (side within --trend-cents of its window-open mid "
                        "or above); bounce trades and trades with unknown open are held without doubling")
    p.add_argument("--bounce-contracts", type=int, default=0,
                   help="paper/fixed sizing: contracts on bounce trades (trend trades use --contracts); 0 = same")
    p.add_argument("--risk-pct", type=float, default=0,
                   help="size each trade at this %% of the real cash balance (overrides --contracts)")
    p.add_argument("--trend-risk-pct", type=float, default=0,
                   help="with --risk-pct: use this %% instead when the side is at/above its window-open price "
                        "(within --trend-cents); 0 = off")
    p.add_argument("--trend-cents", type=float, default=3,
                   help="side may be up to this many cents below its window-open mid and still count as trend (default 3)")
    p.add_argument("--min-balance", type=float, default=5, help="stop buying if cash is below $X (default 5)")
    p.add_argument("--max-contracts", type=int, default=50, help="hard cap per order with --risk-pct (default 50)")
    p.add_argument("--yes-real-money", action="store_true",
                   help="skip the 'type PROD' prompt (needed under systemd, which has no keyboard)")
    p.add_argument("--dry-run", action="store_true", help="log signals only, never send orders")
    p.add_argument("--paper", metavar="TAG",
                   help="paper trade on PROD quotes with simulated fills; logs momo_TAG_*.csv, stop file STOP_TAG")
    p.add_argument("--reconcile", action="store_true",
                   help="recompute every settled trade's P&L from Kalshi fills (fixes manual trades), then exit")
    p.add_argument("--prod", action="store_true", help="REAL MONEY exchange (asks you to type PROD)")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()

    if a.paper:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", a.paper):
            sys.exit("--paper TAG: letters, digits, - or _ only")
        global SIGNALS_CSV, TRADES_CSV, STOP_FILE
        SIGNALS_CSV = HERE / f"momo_{a.paper}_signals.csv"
        TRADES_CSV = HERE / f"momo_{a.paper}_trades.csv"
        STOP_FILE = HERE / f"STOP_{a.paper.upper()}"
        a.dry_run, a.prod, a.risk_pct = True, False, 0  # no key, never orders, fixed --contracts
        api = BotApi(None, None, PROD_HOST)
        try:
            Bot(api, a).run()
        except KeyboardInterrupt:
            log("stopped (Ctrl+C).")
        return

    host = DEMO_HOST
    if a.prod:
        if a.dry_run:
            host = PROD_HOST
        else:
            if not (a.yes_real_money or a.reconcile) and input("REAL MONEY. Type PROD to continue: ").strip() != "PROD":
                sys.exit("Aborted.")
            host = PROD_HOST
            TRADES_CSV = LIVE_TRADES_CSV

    key_id, key_file = find_key_id(a.key_id), find_key_file(a.key_file)
    if not a.dry_run:
        if not key_id:
            sys.exit("No API key ID found. Put it in apiKey.txt, or pass --key-id / set KALSHI_KEY_ID.")
        if not key_file:
            sys.exit("No private key file found. Drop the .key/.pem from Kalshi into this folder, "
                     "or pass --key-file / set KALSHI_KEY_FILE.")
        log(f"key id {key_id[:8]}…  key file {Path(key_file).name}")
    api = BotApi(key_id, key_file if not a.dry_run else None, host)
    if a.reconcile:
        if a.dry_run:
            sys.exit("--reconcile needs the API key (no --dry-run).")
        reconcile(api)
        return
    try:
        Bot(api, a).run()
    except KeyboardInterrupt:
        log("stopped (Ctrl+C).")
    except ApiError as e:
        sys.exit(f"Startup API call failed — check key ID / key file match and are DEMO keys.\n{e}")


if __name__ == "__main__":
    main()
