# Next steps — KalBot

Updated 2026-11-08. Ordered by priority. Dollar figures assume 10 contracts/trade.

## 1. Record real order-book quotes every second (do first — everything depends on it)
Kalshi has **no historical order book**. Minute candles = real quotes but once a minute; our
per-second file (`kalshi_cache/kxbtc15m_1s.csv.gz`) = real **trades**, with bid/ask *estimated*
from them (match Kalshi's minute quotes exactly 93% of the time, within 1¢ 99%; ~6% of seconds
look crossed). Good, but no order-book **depth** — can't tell if 60 contracts would fill.
- Build a small recorder service on the VM: read `/markets/{t}/orderbook` every 1 s, log
  bid, ask, and size at each to `book_<date>.csv` (~2 MB/day). Runs regardless of which bot is on.
- Until then, keep `kalbot-vel` or `kalbot-accel` running — their `*_ticks_<date>.csv` already
  log real quotes every second (ignore files before 2026-11-08: stale feed).
- After 2–3 weeks (~2,000 windows) re-run every backtest on real quotes. That is the honest test.

## 2. Keep paper trading the momo bot — no real money yet
- Archive pre-fix logs once: `python3 momo_archive.py --since "<restart time>" --yes`.
- Check daily: `python3 kalbot_status.py`, chart: `python3 momo_chart.py` → download `~/momo_chart.html`.
- Evidence so far is mixed: candle backtest +3.3¢/contract on Oct 18–29, trade-based replay −2.8¢,
  live paper today +3.8¢ (17 trades). **Judge at ~300 live trades.** Go live only if ≥ +3¢/contract;
  drop the rule if ≤ 0¢.

## 2b. New strategies from per-second data (`strategies_backtest.py`) — paper-test, don't trust yet
Backtest Oct 18–29 + Nov 8 (1,011 windows, ~10.5 days), 1 s fill delay, IOC ask+1¢, fee @10:
| Strategy | Trades/day | Win | EV/contract (95% range) | Unseen test | Verdict |
|---|---|---|---|---|---|
| FINAL_TREND | ~11 | 86% | +7.1¢ ± 6.3¢ | +4.1¢ (26 trades) | Best: all 9 nearby settings positive; edge shrinking over the period |
| SURGE_HOLD | ~17 | 59% | +6.0¢ ± 6.8¢ | +5.9¢ (49 trades) | Promising; one of 4 hold variants tried |
| FLOW_FADE | ~7 | 59% | +16.8¢ ± 11.3¢ | −6.6¢ (14 trades) | Likely overfit — failed its test |
- Data covers only ~11 days and ~20 rule variants were tried: assume real edges are half or less.
- **Built:** `kalshi_strat_bot.py` paper-trades both on the VM (service `kalbot-strat`) and records real
  quotes every second (covers step 1). Check `python3 kalshi_strat_bot.py --report`; judge each at ~300 trades.
- Lesson behind all three: the momo rule's edge vanished with a 1 s fill delay (+1.2¢ → −2.0¢):
  real moves run away before a late order fills, so the fills you get are the fake moves.

## 3. Migrate orders to Kalshi's V2 endpoint (blocks any real trading)
`POST /portfolio/orders` returns `HTTP 410 deprecated_v1_order_endpoint`. Update
`kalshi_trade.py`, both bots and `kalshi_latency.py`; verify one 1-contract order on **demo** first.

## 4. Add the Bitcoin spot price
Windows settle on BTC vs a strike. Log Coinbase/Binance BTC price every second next to the book
and test whether Kalshi lags spot by a few seconds. A lag is an explainable edge; most patterns
found by searching price data alone are not.

## 5. Risk plumbing before real money
- `--risk-pct` sizing (1% of bankroll/trade), weekly 20% drawdown pause, P&L from Kalshi fills.
- Fix the dry-run status line ("today: N trades, P&L") to show signal counts.

## 6. Housekeeping
- Commit the new scripts (`kalshi_trades_scan.py`, `momo_backtest.py`, `momo_archive.py`,
  `momo_chart.py`, `strategies_backtest.py`) and update `README.md` (it is UTF-16 and out of date).
- Decide: delete `kalshi_cache/candles/` (24 MB) or keep as the only real historical quotes
  (recommended: keep). `kalshi_cache/trades_1s/` (16 MB) is now duplicated by the merged file.

## Rules of thumb (from all research so far)
- Prices are well calibrated; most rules lose 1–3¢ to fees. Need > ~2.5¢/contract edge to beat
  fee (~1.7¢ at 50¢) + spread.
- Scalping (in and out) pays two fees — lost at every hold period tested.
- Any rule picked as "best of many" overstates its edge: plan on half.
- Size 1–2% of bankroll per trade. Never more until 300+ live trades prove the edge.
