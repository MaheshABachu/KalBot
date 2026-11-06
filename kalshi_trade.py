#!/usr/bin/env python3
"""
kalshi_trade.py — Buy or sell a contract in Kalshi's BTC 15-minute up/down
market (series KXBTC15M) on the DEMO exchange.

Setup
-----
1. Create a demo account at https://demo.kalshi.co and generate an API key
   (Account -> API Keys). Save the private key file it gives you.
2. Point the script at your key, either with flags or env vars:
       set KALSHI_KEY_ID=xxxxxxxx-xxxx-...          (PowerShell: $env:KALSHI_KEY_ID="...")
       set KALSHI_KEY_FILE=C:\\path\\to\\kalshi-demo.key
3. pip install cryptography

Examples
--------
  # Show the current 15-min market, quotes, your balance and position
  python kalshi_trade.py status

  # Buy 1 YES contract at the current ask (fills now or cancels)
  python kalshi_trade.py buy --side yes

  # Buy 3 NO contracts with a limit of 40c that rests on the book
  python kalshi_trade.py buy --side no --count 3 --price 40 --rest

  # Sell (close) your whole YES position at the current bid
  python kalshi_trade.py sell --side yes

  # Sell 2 NO contracts at 55c, skip the confirmation prompt
  python kalshi_trade.py sell --side no --count 2 --price 55 -y

  # Trade a specific market instead of the current window
  python kalshi_trade.py buy --side yes --ticker KXBTC15M-26NOV061515-15
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

DEMO_HOST = "https://demo-api.kalshi.co"
API_PREFIX = "/trade-api/v2"
SERIES = "KXBTC15M"


# --------------------------------------------------------------------------
# Auth + HTTP
# --------------------------------------------------------------------------
class Kalshi:
    def __init__(self, key_id: str | None, key_file: str | None, host: str = DEMO_HOST):
        self.host = host.rstrip("/")
        self.key_id = key_id
        self.private_key = None
        if key_file:
            from cryptography.hazmat.primitives import serialization
            data = Path(key_file).expanduser().read_bytes()
            self.private_key = serialization.load_pem_private_key(data, password=None)

    def _sign(self, method: str, path: str) -> dict:
        if not (self.key_id and self.private_key):
            sys.exit("API key required: pass --key-id/--key-file or set KALSHI_KEY_ID/KALSHI_KEY_FILE.")
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

        ts = str(int(time.time() * 1000))
        msg = (ts + method + path).encode()
        if isinstance(self.private_key, rsa.RSAPrivateKey):
            sig = self.private_key.sign(
                msg,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        elif isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            sig = self.private_key.sign(msg)
        else:
            sys.exit("Unsupported key type (expected RSA or Ed25519).")
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        }

    def request(self, method: str, endpoint: str, params: dict | None = None,
                body: dict | None = None, auth: bool = False) -> dict:
        path = API_PREFIX + endpoint
        qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = self.host + path + (f"?{qs}" if qs else "")
        headers = {"Accept": "application/json", "User-Agent": "kalshi-trade-script/1.0"}
        if auth:
            headers.update(self._sign(method, path))  # signature uses path without query
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            sys.exit(f"HTTP {e.code} on {method} {endpoint}: {detail}")

    # convenience wrappers
    def get(self, endpoint, params=None, auth=False):
        return self.request("GET", endpoint, params=params, auth=auth)

    def post(self, endpoint, body):
        return self.request("POST", endpoint, body=body, auth=True)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fnum(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def current_market(api: Kalshi) -> dict:
    """The KXBTC15M market whose 15-minute window contains 'now'."""
    now = datetime.now(timezone.utc)
    markets, cursor = [], None
    while True:
        resp = api.get("/markets", {"series_ticker": SERIES, "status": "open",
                                    "limit": 200, "cursor": cursor})
        markets += resp.get("markets", [])
        cursor = resp.get("cursor")
        if not cursor:
            break
    live = [m for m in markets
            if parse_ts(m["open_time"]) <= now < parse_ts(m["close_time"])]
    if not live:
        sys.exit(f"No live {SERIES} market right now on demo (found {len(markets)} open, none in-window).")
    return min(live, key=lambda m: parse_ts(m["close_time"]))


def get_market(api: Kalshi, ticker: str | None) -> dict:
    if ticker:
        return api.get(f"/markets/{ticker}")["market"]
    return current_market(api)


def position_for(api: Kalshi, ticker: str) -> float:
    """Signed position: >0 = YES contracts held, <0 = NO contracts held."""
    resp = api.get("/portfolio/positions", {"ticker": ticker}, auth=True)
    for p in resp.get("market_positions", []):
        if p.get("ticker") == ticker:
            return fnum(p.get("position_fp"))
    return 0.0


def print_market(m: dict) -> None:
    close = parse_ts(m["close_time"])
    left = (close - datetime.now(timezone.utc)).total_seconds()
    print(f"Market : {m['ticker']}  ({m.get('title', '')})")
    print(f"Target : {m.get('yes_sub_title', '')}")
    print(f"Closes : {close.astimezone().strftime('%H:%M:%S %Z')}  ({max(left, 0) / 60:.1f} min left)")
    print(f"YES    : bid {fnum(m.get('yes_bid_dollars')):.4f}  ask {fnum(m.get('yes_ask_dollars')):.4f}")
    print(f"NO     : bid {fnum(m.get('no_bid_dollars')):.4f}  ask {fnum(m.get('no_ask_dollars')):.4f}")


def confirm(prompt: str) -> bool:
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
def cmd_status(api: Kalshi, args) -> None:
    m = get_market(api, args.ticker)
    print_market(m)
    if api.private_key:
        bal = api.get("/portfolio/balance", auth=True)
        pos = position_for(api, m["ticker"])
        side = "YES" if pos > 0 else "NO" if pos < 0 else "-"
        print(f"Balance: ${fnum(bal.get('balance_dollars', bal.get('balance', 0) / 100)):.2f}")
        print(f"Holding: {abs(pos):g} {side}")
    else:
        print("(no API key given - skipping balance/position)")


def cmd_trade(api: Kalshi, args) -> None:
    m = get_market(api, args.ticker)
    print_market(m)
    ticker, side, action = m["ticker"], args.side, args.action

    # Count: sell defaults to everything you hold on that side
    count = args.count
    if action == "sell":
        pos = position_for(api, ticker)
        held = pos if side == "yes" else -pos
        if held <= 0:
            sys.exit(f"You hold no {side.upper()} contracts in {ticker}; nothing to sell.")
        if count is None:
            count = held
        elif count > held:
            sys.exit(f"Trying to sell {count} but you only hold {held:g} {side.upper()}.")
    if count is None:
        count = 1
    if count != int(count):
        sys.exit("Whole contracts only.")
    count = int(count)

    # Price: default = cross the spread (buy at ask, sell at bid)
    if args.price is not None:
        price = args.price / 100.0
    else:
        key = f"{side}_{'ask' if action == 'buy' else 'bid'}_dollars"
        price = fnum(m.get(key))
        if price <= 0 or price >= 1:
            sys.exit(f"No usable {key.replace('_dollars', '')} right now ({m.get(key)}); pass --price.")

    tif = "good_till_canceled" if args.rest else "immediate_or_cancel"
    order = {
        "ticker": ticker,
        "action": action,
        "side": side,
        "count": count,
        f"{side}_price_dollars": f"{price:.4f}",
        "time_in_force": tif,
        "client_order_id": str(uuid.uuid4()),
        "exchange_index": m.get("exchange_index", -1),
    }
    if action == "sell":
        order["reduce_only"] = True

    est = price * count
    print(f"\nOrder  : {action.upper()} {count} {side.upper()} @ ${price:.4f}  "
          f"({'rests on book' if args.rest else 'fill now or cancel'})  "
          f"~${est:.2f} {'cost' if action == 'buy' else 'proceeds'} before fees")
    if not args.yes and not confirm("Send order to DEMO?"):
        print("Cancelled.")
        return

    resp = api.post("/portfolio/orders", order)
    o = resp.get("order", resp)
    filled = fnum(o.get("fill_count_fp"))
    print(f"\nStatus : {o.get('status')}   order_id {o.get('order_id')}")
    print(f"Filled : {filled:g} / {count}   remaining {fnum(o.get('remaining_count_fp')):g}")
    fees = fnum(o.get("taker_fees_dollars")) + fnum(o.get("maker_fees_dollars"))
    cost = fnum(o.get("taker_fill_cost_dollars")) + fnum(o.get("maker_fill_cost_dollars"))
    if filled:
        print(f"Cost   : ${cost:.4f}  fees ${fees:.4f}")
    if args.verbose:
        print(json.dumps(o, indent=2))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(description="Trade Kalshi BTC 15-min markets on the demo exchange.",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="Examples" + (__doc__ or "").split("Examples", 1)[-1])
    p.add_argument("--key-id", default=os.environ.get("KALSHI_KEY_ID"), help="API key ID (env KALSHI_KEY_ID)")
    p.add_argument("--key-file", default=os.environ.get("KALSHI_KEY_FILE"),
                   help="Path to private key .pem/.key (env KALSHI_KEY_FILE)")
    p.add_argument("--ticker", help="Market ticker; default = current 15-min window")
    p.add_argument("-v", "--verbose", action="store_true", help="Print full order response")
    sub = p.add_subparsers(dest="action", required=True)

    sub.add_parser("status", help="Show current market, balance and position")
    for name in ("buy", "sell"):
        s = sub.add_parser(name, help=f"{name.capitalize()} contracts")
        s.add_argument("--side", required=True, choices=["yes", "no"], help="yes = BTC up, no = BTC down")
        s.add_argument("--count", type=float,
                       help="Contracts (buy default 1; sell default = entire position)")
        s.add_argument("--price", type=float,
                       help="Limit price in cents, e.g. 45 or 0.5 (default: current ask for buy, bid for sell)")
        s.add_argument("--rest", action="store_true",
                       help="Leave unfilled part resting on the book (default: immediate-or-cancel)")
        s.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")

    args = p.parse_args()
    if args.action != "status" and not (args.key_id and args.key_file):
        sys.exit("Trading needs --key-id and --key-file (or KALSHI_KEY_ID / KALSHI_KEY_FILE env vars).")

    api = Kalshi(args.key_id, args.key_file)
    if args.action == "status":
        cmd_status(api, args)
    else:
        cmd_trade(api, args)


if __name__ == "__main__":
    main()
