#!/usr/bin/env python3
"""
kalshi_transfer.py - move cash between Kalshi exchange shards (PROD).

Kalshi keeps cash per exchange shard. Deposits land on shard 0, but KXBTC15M
(crypto) trades on shard 2, and API orders are NOT funded automatically
(web/app orders are). This moves cash so the bot can trade.

  python3 kalshi_transfer.py                 # just show balance per shard
  python3 kalshi_transfer.py --dollars 1     # move $1 from shard 0 to 2 (test)
  python3 kalshi_transfer.py --all           # move everything on shard 0 to 2

Uses apiKey.txt + prod.key in this folder (or --key-id / --key-file).
Endpoint: POST /portfolio/intra_exchange_instance_transfer (amount in
centicents = 1/10,000 dollar). The result is checked by re-reading the balance.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid

from kalshi_momo_bot import PROD_HOST, find_key_file, find_key_id
from kalshi_trade import Kalshi, fnum

NAMES = {0: "Default", 1: "Combos", 2: "Crypto & Commodities", 3: "Tennis/Baseball/Basketball"}


def shards(api: Kalshi) -> dict[int, float]:
    bal = api.get("/portfolio/balance", auth=True)
    return {int(b["exchange_index"]): fnum(b.get("balance")) for b in bal.get("balance_breakdown") or []}


def show(title: str, s: dict[int, float]) -> None:
    print(title)
    for k in sorted(s):
        print(f"  exchange {k} ({NAMES.get(k, '?')}): ${s[k]:.2f}")


def main() -> None:
    p = argparse.ArgumentParser(description="Move cash between Kalshi exchange shards (real money account).")
    p.add_argument("--dollars", type=float, help="amount to move")
    p.add_argument("--all", action="store_true", help="move everything on the source shard")
    p.add_argument("--from", dest="src", type=int, default=0, help="source shard (default 0)")
    p.add_argument("--to", dest="dst", type=int, default=2, help="destination shard (default 2 = crypto)")
    p.add_argument("--key-id")
    p.add_argument("--key-file", default=None)
    a = p.parse_args()

    key_id, key_file = find_key_id(a.key_id), a.key_file or "prod.key"
    if not key_id:
        sys.exit("No key ID (apiKey.txt).")
    api = Kalshi(key_id, key_file or find_key_file(None), PROD_HOST)

    before = shards(api)
    show("Before:", before)
    if not (a.dollars or a.all):
        return
    amount = before.get(a.src, 0.0) if a.all else a.dollars
    amount = int(amount * 100) / 100  # whole cents
    if amount <= 0 or amount > before.get(a.src, 0.0) + 1e-9:
        sys.exit(f"Can't move ${amount:.2f}: exchange {a.src} has ${before.get(a.src, 0.0):.2f}.")

    print(f"\nMoving ${amount:.2f} from exchange {a.src} to exchange {a.dst} ...")
    resp = api.post("/portfolio/intra_exchange_instance_transfer", {
        "source": "event_contract", "destination": "event_contract",
        "source_exchange_shard": a.src, "destination_exchange_shard": a.dst,
        "amount": int(round(amount * 10000)),  # centicents
        "client_transfer_id": str(uuid.uuid4()),
    })
    print(f"transfer_id {resp.get('transfer_id')}  (processed asynchronously)")

    after = before
    for _ in range(10):  # wait for it to land
        time.sleep(2)
        after = shards(api)
        if abs(after.get(a.dst, 0.0) - before.get(a.dst, 0.0)) > 0.001:
            break
    show("\nAfter:", after)
    moved = after.get(a.dst, 0.0) - before.get(a.dst, 0.0)
    if abs(moved - amount) < 0.005:
        print(f"\nOK: ${moved:.2f} arrived on exchange {a.dst}.")
    elif moved > 0:
        print(f"\nWARNING: asked for ${amount:.2f} but ${moved:.2f} arrived - units differ. Stop and check.")
    else:
        print("\nNothing arrived yet. Run again with no options in a minute to re-check balances.")


if __name__ == "__main__":
    main()
