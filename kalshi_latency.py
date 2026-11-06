#!/usr/bin/env python3
"""
kalshi_latency.py — Buy a YES contract in the current KXBTC15M (Bitcoin
15-minute) market on Kalshi, sell it immediately afterwards, and document the
latency of the BUY and SELL orders.

Reuses auth/market helpers from kalshi_trade.py (same folder) and the same env
vars: KALSHI_KEY_ID and KALSHI_KEY_FILE. Defaults to the DEMO exchange; pass
--prod to trade real money (you must type PROD to confirm unless -y).

Only the orders are timed. Everything else (finding the market, reading the
quote, opening the HTTPS connection, building + signing both orders) happens
BEFORE the clock starts:

  setup (untimed) : connect -> warm socket -> look up market -> pre-build and
                    pre-sign the BUY and SELL requests
  timed           : send BUY -> BUY response -> send SELL -> SELL response

Recorded per round (ms, local wall clock):
  buy_ms         send BUY -> BUY response received
  gap_ms         BUY response received -> SELL sent (our own reaction time)
  sell_ms        send SELL -> SELL response received
  round_trip_ms  BUY sent -> SELL response received
  exchange_gap   SELL created_time - BUY created_time (Kalshi's clock), if given

Orders are immediate-or-cancel: the buy fills at <= ask or cancels; the sell
(reduce_only) closes what filled at >= bid. Each round crosses the spread
twice, so expect to lose about the spread + fees.

Output: latency_log.csv (one row per round, appended) and
        latency_reports/<timestamp>-<env>.md (report for the run).

Examples
--------
  python kalshi_latency.py                 # demo, 1 round, 1 YES contract
  python kalshi_latency.py --rounds 5 -y   # demo, 5 buy/sell rounds, no prompt
  python kalshi_latency.py --prod          # REAL MONEY
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import os
import platform
import statistics
import sys
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

from kalshi_trade import API_PREFIX, DEMO_HOST, Kalshi, confirm, fnum, get_market, parse_ts, print_market

PROD_HOST = "https://api.elections.kalshi.com"
HERE = Path(__file__).resolve().parent
LOG_CSV = HERE / "latency_log.csv"
REPORT_DIR = HERE / "latency_reports"
CSV_FIELDS = ["run_id", "utc_time", "env", "round", "ticker", "side", "count",
              "buy_px", "buy_status", "buy_filled", "buy_ms", "buy_wait_ms",
              "gap_ms",
              "sell_px", "sell_status", "sell_filled", "sell_ms", "sell_wait_ms",
              "round_trip_ms", "exchange_gap_ms", "pnl"]
METRICS = ["buy_ms", "gap_ms", "sell_ms", "round_trip_ms", "exchange_gap_ms"]


# --------------------------------------------------------------------------
# Keep-alive client: prepare (build + sign) separately from send (timed)
# --------------------------------------------------------------------------
class FastKalshi(Kalshi):
    def __init__(self, key_id, key_file, host):
        super().__init__(key_id, key_file, host)
        self.netloc = urllib.parse.urlparse(self.host).netloc
        self.conn: http.client.HTTPSConnection | None = None

    def connect(self) -> None:
        if self.conn:
            self.conn.close()
        self.conn = http.client.HTTPSConnection(self.netloc, timeout=20)
        self.conn.connect()

    def prepare(self, method, endpoint, params=None, body=None, auth=False) -> tuple:
        path = API_PREFIX + endpoint
        qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        headers = {"Accept": "application/json", "User-Agent": "kalshi-latency-script/3.0",
                   "Connection": "keep-alive"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if auth:
            headers.update(self._sign(method, path))  # signature covers path without query
        return method, path + (f"?{qs}" if qs else ""), data, headers

    def send(self, prepared: tuple) -> tuple[int, dict, dict]:
        """Send a prepared request. Returns (status, json, timing)."""
        method, url, data, headers = prepared
        if self.conn is None:
            self.connect()
        conn = self.conn
        assert conn is not None
        t0 = time.perf_counter()
        conn.request(method, url, body=data, headers=headers)
        resp = conn.getresponse()
        t1 = time.perf_counter()
        raw = resp.read().decode(errors="replace")
        t2 = time.perf_counter()
        try:
            out = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            out = {"raw": raw}
        return resp.status, out, {"t0": t0, "t2": t2, "wait_ms": (t1 - t0) * 1000,
                                  "total_ms": (t2 - t0) * 1000}

    def request(self, method, endpoint, params=None, body=None, auth=False):
        """Untimed helper used for setup calls (market lookup, warm-up)."""
        try:
            status, out, _ = self.send(self.prepare(method, endpoint, params, body, auth))
        except (http.client.HTTPException, ConnectionError, OSError):
            self.conn = None  # server closed idle socket: reconnect once
            status, out, _ = self.send(self.prepare(method, endpoint, params, body, auth))
        if status >= 400:
            sys.exit(f"HTTP {status} on {method} {endpoint}: {out}")
        return out


def order_body(m: dict, action: str, side: str, count: int, price: float) -> dict:
    body = {"ticker": m["ticker"], "action": action, "side": side, "count": count,
            f"{side}_price_dollars": f"{price:.4f}", "time_in_force": "immediate_or_cancel",
            "client_order_id": str(uuid.uuid4())}
    if "exchange_index" in m:
        body["exchange_index"] = m["exchange_index"]
    if action == "sell":
        body["reduce_only"] = True
    return body


def filled_of(o: dict) -> int:
    return int(fnum(o.get("fill_count_fp", o.get("fill_count", 0))))


def money(o: dict, kind: str) -> float:
    return fnum(o.get(f"taker_{kind}_dollars")) + fnum(o.get(f"maker_{kind}_dollars"))


# --------------------------------------------------------------------------
# One buy -> sell round
# --------------------------------------------------------------------------
def run_round(api: FastKalshi, m: dict, side: str, count: int, slippage: float) -> dict | None:
    ask = fnum(m.get(f"{side}_ask_dollars"))
    bid = fnum(m.get(f"{side}_bid_dollars"))
    if not 0 < ask < 1:
        print(f"  no {side.upper()} ask right now, skipping")
        return None
    buy_px = min(ask + slippage / 100, 0.99)
    sell_px = max(bid - slippage / 100, 0.01) if bid > 0 else 0.01

    # Build + sign both orders BEFORE the clock starts.
    buy_req = api.prepare("POST", "/portfolio/orders", body=order_body(m, "buy", side, count, buy_px), auth=True)
    sell_req = api.prepare("POST", "/portfolio/orders", body=order_body(m, "sell", side, count, sell_px), auth=True)

    # ---------------- timed section ----------------
    b_status, b_out, b_t = api.send(buy_req)
    buy = b_out.get("order", b_out)
    filled = filled_of(buy) if b_status < 400 else 0
    s_status = s_out = s_t = None
    if filled == count:
        s_status, s_out, s_t = api.send(sell_req)  # pre-signed, goes out immediately
    elif filled > 0:  # partial fill: rebuild sell for the filled amount
        s_status, s_out, s_t = api.send(api.prepare(
            "POST", "/portfolio/orders", body=order_body(m, "sell", side, filled, sell_px), auth=True))
    # ------------------------------------------------

    row = {"ticker": m["ticker"], "side": side, "count": count,
           "buy_px": f"{buy_px:.4f}", "buy_status": buy.get("status", f"HTTP {b_status}"),
           "buy_filled": filled, "buy_ms": round(b_t["total_ms"], 2), "buy_wait_ms": round(b_t["wait_ms"], 2)}
    if b_status >= 400:
        print(f"  BUY rejected (HTTP {b_status}): {b_out}")
    print(f"  BUY  {filled}/{count} @ <= ${buy_px:.4f} [{row['buy_status']}]  {b_t['total_ms']:.1f} ms")
    if s_t is None:
        if b_status < 400:
            print("  buy did not fill (IOC cancelled) - nothing to sell")
        return row

    assert s_out is not None and s_status is not None
    sell = s_out.get("order", s_out)
    sold = filled_of(sell) if s_status < 400 else 0
    gap = (s_t["t0"] - b_t["t2"]) * 1000
    rt = (s_t["t2"] - b_t["t0"]) * 1000
    row.update(sell_px=f"{sell_px:.4f}", sell_status=sell.get("status", f"HTTP {s_status}"),
               sell_filled=sold, sell_ms=round(s_t["total_ms"], 2), sell_wait_ms=round(s_t["wait_ms"], 2),
               gap_ms=round(gap, 3), round_trip_ms=round(rt, 2))
    if buy.get("created_time") and sell.get("created_time"):
        row["exchange_gap_ms"] = round(
            (parse_ts(sell["created_time"]) - parse_ts(buy["created_time"])).total_seconds() * 1000, 2)
    if s_status >= 400:
        print(f"  SELL rejected (HTTP {s_status}): {s_out}")
    print(f"  SELL {sold}/{filled} @ >= ${sell_px:.4f} [{row['sell_status']}]  {s_t['total_ms']:.1f} ms")
    print(f"  gap {gap:.3f} ms   round trip {rt:.1f} ms"
          + (f"   exchange gap {row['exchange_gap_ms']} ms" if "exchange_gap_ms" in row else ""))
    if sold < filled:
        print(f"  WARNING: still holding {filled - sold} {side.upper()} - close with: "
              f"python kalshi_trade.py sell --side {side}")
    if sold:
        pnl = money(sell, "fill_cost") - money(buy, "fill_cost") * sold / filled \
            - money(buy, "fees") - money(sell, "fees")
        row["pnl"] = round(pnl, 4)
        print(f"  P&L ${pnl:+.4f}")
    return row


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------
def stats(rows: list[dict], key: str) -> tuple:
    v = [float(r[key]) for r in rows if r.get(key) not in (None, "")]
    if not v:
        return 0, "-", "-", "-", "-"
    return len(v), f"{statistics.mean(v):.1f}", f"{statistics.median(v):.1f}", f"{min(v):.1f}", f"{max(v):.1f}"


def write_outputs(run_id: str, env: str, host: str, rows: list[dict], args) -> Path:
    new = not LOG_CSV.exists()
    with LOG_CSV.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)

    L = [f"# Kalshi buy→sell latency — {run_id}", "",
         f"- **Exchange:** {env.upper()} (`{host}`)",
         f"- **Market:** `{rows[0]['ticker'] if rows else '-'}`",
         f"- **Order:** BUY {args.count} {args.side.upper()} at ask → immediately SELL at bid (IOC), "
         f"{args.rounds} round(s)",
         f"- **Machine:** {platform.node()} / {platform.system()} {platform.release()} / "
         f"Python {platform.python_version()}",
         "- **Method:** keep-alive HTTPS socket; both orders pre-built and pre-signed; "
         "clock covers only send→response of each order.", "",
         "## Summary (ms)", "", "| metric | n | avg | median | min | max |", "|---|---|---|---|---|---|"]
    for k in METRICS:
        L.append(f"| {k} | " + " | ".join(map(str, stats(rows, k))) + " |")
    L += ["", "## Rounds", "",
          "| # | buy fill | buy ms | gap ms | sell fill | sell ms | round trip ms | exchange gap ms | P&L $ |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        L.append(f"| {r['round']} | {r['buy_filled']}/{r['count']} {r['buy_status']} | {r['buy_ms']} | "
                 f"{r.get('gap_ms', '-')} | {r.get('sell_filled', '-')} {r.get('sell_status', '')} | "
                 f"{r.get('sell_ms', '-')} | {r.get('round_trip_ms', '-')} | {r.get('exchange_gap_ms', '-')} | "
                 f"{r.get('pnl', '-')} |")
    L += ["", "*buy/sell ms = request sent → full response received. gap = our time between "
          "receiving the buy response and sending the sell. exchange gap = difference of Kalshi's "
          "created_time stamps on the two orders.*", ""]
    REPORT_DIR.mkdir(exist_ok=True)
    path = REPORT_DIR / f"{run_id}-{env}.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(description="Buy then immediately sell a Kalshi BTC 15-min contract; "
                                            "log order latency.",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="Examples" + (__doc__ or "").split("Examples", 1)[-1])
    p.add_argument("--key-id", default=os.environ.get("KALSHI_KEY_ID"))
    p.add_argument("--key-file", default=os.environ.get("KALSHI_KEY_FILE"))
    p.add_argument("--prod", action="store_true", help="Trade REAL MONEY on production (default: demo)")
    p.add_argument("--ticker", help="Market ticker; default = current 15-min window")
    p.add_argument("--side", choices=["yes", "no"], default="yes")
    p.add_argument("--count", type=int, default=1, help="Contracts per buy (default 1)")
    p.add_argument("--rounds", type=int, default=1, help="Buy/sell round trips (default 1)")
    p.add_argument("--slippage", type=float, default=0,
                   help="Cents above ask / below bid to improve fill odds (default 0)")
    p.add_argument("--min-seconds-left", type=float, default=60,
                   help="Don't trade if the window closes sooner than this (default 60)")
    p.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    args = p.parse_args()

    if not (args.key_id and args.key_file):
        sys.exit("Need --key-id and --key-file (or KALSHI_KEY_ID / KALSHI_KEY_FILE env vars).")
    env, host = ("prod", PROD_HOST) if args.prod else ("demo", DEMO_HOST)
    api = FastKalshi(args.key_id, args.key_file, host)

    # ---- setup (untimed) ----
    api.connect()
    bal = api.get("/portfolio/balance", auth=True)  # warms socket + checks key works
    print(f"Exchange: {env.upper()}  {host}   balance ${fnum(bal.get('balance_dollars', fnum(bal.get('balance')) / 100)):.2f}")
    m = get_market(api, args.ticker)
    print_market(m)
    left = (parse_ts(m["close_time"]) - datetime.now(timezone.utc)).total_seconds()
    if left < args.min_seconds_left:
        sys.exit(f"Only {left:.0f}s left in this window; rerun in the next one.")

    print(f"\nPlan: {args.rounds} round(s): BUY {args.count} {args.side.upper()} at ask, "
          f"then immediately SELL at bid (IOC).")
    if not args.yes:
        if args.prod:
            print("*** PRODUCTION: REAL MONEY ***")
            ok = input("Type PROD to send orders: ").strip() == "PROD"
        else:
            ok = confirm("Send orders to DEMO?")
        if not ok:
            sys.exit("Cancelled.")

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    rows: list[dict] = []
    for r in range(1, args.rounds + 1):
        if r > 1:
            m = get_market(api, m["ticker"])  # refresh quote (untimed)
        print(f"\nRound {r}")
        row = run_round(api, m, args.side, args.count, args.slippage)
        if row:
            row.update(run_id=run_id, env=env, round=r,
                       utc_time=datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
            rows.append(row)

    print("\nOrder latency (ms)        n      avg   median      min      max")
    for k in METRICS:
        n, avg, med, lo, hi = stats(rows, k)
        print(f"  {k:<20}{n:>5}{avg:>9}{med:>9}{lo:>9}{hi:>9}")
    if rows:
        report = write_outputs(run_id, env, host, rows, args)
        print(f"\nAppended {len(rows)} row(s) to {LOG_CSV}\nReport: {report}")


if __name__ == "__main__":
    main()
