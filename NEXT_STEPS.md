# Next steps

Ordered by how likely each is to find something real. Background for every item is in
[docs/JOURNEY.md](docs/JOURNEY.md).

## 1. Judge the live momo bot at ~300 trades
- Split trades by version (v1/v2/v2.1/v2.2, before and after double-down) when analysing. Only v2.2 counts.
- Compare live fills to the backtest fill model (slippage, miss rate), trend vs bounce, YES vs NO.
- **≤ 0¢/contract → stop.** ≥ +1¢ → consider larger size. In between → keep running small.
- The exam period (Jun–Aug) lost −2.5¢, so expect it to drift toward zero.

## 2. Does Kalshi lag BTC spot? (best remaining idea)
Windows settle on BTC's price, so a few seconds of lag would be an edge with a reason behind it.
- Record Coinbase/Binance BTC-USD every second next to the order-book recorder.
- Test: after a sharp spot move, how many seconds until Kalshi's mid catches up? Is there time to
  fill at the old price after fees?
- 1-minute BTC candles (`btc_spot_scan.py`) were too coarse. They showed no regime effect.

## 3. Re-test everything on real order-book data
`kalshi_strat_bot.py` records the live book every second (`strat_ticks_<date>.csv`, with sizes).
After a few thousand windows, re-run momo and the retired rules on it. The backtests so far use
quotes rebuilt from trade prints, and SURGE_HOLD showed those can behave differently from the book.

## 4. Maker orders
Resting orders appear to be fee-free on this series (`fee_type: quadratic`). Confirm with a tiny
order. Markout research says a back-of-queue resting order mostly gets swept (−1.1¢), so this only
works with queue priority. The recorded book depth is needed to estimate queue position.

## 5. Polymarket LoL Game 4
Paper bot is ready (`pm_lol_bot.py`). LoL is in off-season until ~January. The key question for
the paper run is the real spread/depth at entry: the backtest assumed 1¢ over mid, and at 3¢ the edge is gone.

## 6. Housekeeping
- Add the strat bot to `kalbot_status.py`, or retire it in favour of the web dashboard.
- Fix the momo `--dry-run` status line (counts real orders only, so always 0).
- Move `kalshi_latency.py` and the retired scalpers to the V2 order endpoint, or delete them.
- Add a license.

## Rules of thumb
- Need > ~2.5¢/contract of edge to beat fee + spread.
- Best-of-many results: plan on half, and keep an untouched hold-out.
- Size 1–2% of bankroll per trade until 300+ live trades prove the edge.
