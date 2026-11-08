#!/usr/bin/env python3
"""
kalshi_velocity_bot.py — 3c/second velocity scalper for Kalshi's BTC 15-minute
markets (series KXBTC15M). DEMO exchange by default. EXPERIMENTAL: run --dry-run first.

Same engine as kalshi_accel_bot.py, different rules, logs and kill file.

Every second
------------
  * read the YES bid/ask from the order book, compute the mid price
  * velocity = slope of the mid over the last 5 s (cents / second)
    (for the NO side it is negated)
  * log one row to vel_ticks_YYYY-MM-DD.csv

Buy (only after the first 5 minutes of the window, and with >= 2 min left)
-------------------------------------------------------------------------
  the side going up has velocity >= 3 c/s (a flat 3 cents per second, i.e. ~15c in 5 s),
  ask 20c-90c, spread <= 2c, no open position, cooldown/limits OK
  -> buy at the ask (live: immediate-or-cancel limit at ask + 1c)

Sell (checked every second, first rule that fires wins)
-------------------------------------------------------
  1. stop-loss : bid <= 80% of entry price (20% stop)
  2. time exit : 60 s or less left in the window -> sell at bid
  3. vel <= 0  : velocity is 0 or reversed -> sell at bid, at any profit or loss

Run
---
  python kalshi_velocity_bot.py --prod --dry-run      # paper trade on real prices, no key
  python kalshi_velocity_bot.py --report --last 15    # results so far
  python kalshi_velocity_bot.py -h                    # all settings (e.g. --vel-min 2)

Stop: Ctrl+C, or create a file named STOP_VEL in this folder.
Logs: vel_ticks_YYYY-MM-DD.csv (every second), vel_trades.csv (every trade).
"""

from kalshi_accel_bot import main

if __name__ == "__main__":
    main("velocity", __doc__)
