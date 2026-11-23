# KalBot

Research tools and trading bots for Kalshi's **KXBTC15M** market: *"Will Bitcoin be higher or lower
at the end of this 15-minute window?"* Every 15 minutes a new window opens with a YES (up) and a NO
(down) contract. The right side pays **$1**, the wrong side **$0**, and both trade between 1¢ and 99¢.

This repo is a two-and-a-half-week learning project: download every trade Kalshi has ever printed
for this market, look for a rule that beats the price after fees, paper-trade it on a $0/month cloud
VM, and finally risk a small amount of real money on the one rule that survived. It also contains a
small side project on Polymarket esports markets.

**The short version of what came out of it:** the market is efficiently priced. Most ideas lost money
once fills were modelled realistically. The best rule found (late-window momentum, "v2.2") earned
about +2.5¢ per contract over 93 days of data and **lost** about −2.5¢ on two earlier months that were
held back as an exam. See **[docs/JOURNEY.md](docs/JOURNEY.md)** for the full story: what was tried,
why, and what each test showed.

> **Not financial advice.** Nothing here is a proven edge. Backtests are in-sample, samples are small,
> and the out-of-sample check failed. If you run anything with real money, expect to lose it.

---

## Contents

| Doc | What's in it |
|---|---|
| [docs/JOURNEY.md](docs/JOURNEY.md) | The write-up: thought process, every experiment, results, lessons |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Running the bots 24/7 on a small Linux VM with systemd, the phone dashboard, going live |
| [NEXT_STEPS.md](NEXT_STEPS.md) | Open questions and what would be worth testing next |

---

## How the market works (30 seconds)

- A window's YES contract pays $1 if BTC's price at close is above the window's strike.
  YES + NO always add up to $1, so buying NO at 40¢ is the same as selling YES at 60¢.
- A 45¢ price means the market thinks "45% chance". To make money you need to be right
  **more often than the price you pay**, plus enough extra to cover costs.
- Costs: the **spread** (usually 1¢) and Kalshi's taker **fee** `ceil(0.07 × contracts × P × (1−P))`,
  about 1.7–1.8¢ per contract near 50¢ at 10 contracts. So a rule needs roughly **+2.5¢/contract of
  real edge** just to break even.

---

## Quick start

```bash
git clone <this repo> && cd KalBot
python -m pip install -r requirements.txt   # bots themselves need only the standard library

# Watch the momentum rule on live prices without an account or any orders:
python kalshi_momo_bot.py --paper demo --poll 1 --min-price 40 --mom-cents 8 --stop-pct 0

# Record the live order book every second + paper-trade two other rules (no key needed):
python kalshi_strat_bot.py

# Download trade history and backtest (needs numpy/pandas; the full 3 months is ~100 MB and hours):
python kalshi_trades_scan.py --days 7
python momo_backtest.py
python strategies_backtest.py
```

Every script has `-h` for all options. Python 3.10+.

### API keys (only for real or demo orders)

Paper mode, recording and backtests use Kalshi's **public** API and need no key. To place orders:

1. Create an API key on kalshi.com (or demo.kalshi.co for the demo exchange). Demo and prod keys are different.
2. Put the key ID in `apiKey.txt` or `KALSHI_KEY_ID`, and point `KALSHI_KEY_FILE` (or `--key-file`)
   at the private key file.
3. `pip install cryptography`.

`apiKey.txt`, `*.key`, `*.pem` and all logs are gitignored. Never commit them.

> Kalshi keeps cash **per exchange shard**. Deposits land on shard 0 but KXBTC15M trades on the crypto
> shard, and API orders are not funded automatically. Use `kalshi_transfer.py` to move cash first.

---

## What's in the repo

### Bots (run continuously)

| File | Status | What it does |
|---|---|---|
| `kalshi_momo_bot.py` | **live (small)** + paper | Late-window momentum. With 5–2 min left, buy the side whose ask is 40–49¢, spread ≤ 2¢, and mid rose > 8¢ over the last 3 min. IOC at ask+1¢, hold to settlement, one try per window. Sizing by % of cash (3% "trend" / 1% "bounce"), optional double-down. Also hosts the shared plumbing (`BotApi`, `book_quotes()`, `current_market()`, CSV logging) the other bots import. Modes: demo (default), `--prod --dry-run`, `--paper TAG` (simulated fills, no key), `--prod` real money |
| `kalshi_strat_bot.py` | recorder | Reads the live order book every second and logs it to `strat_ticks_<date>.csv` (the only per-second **order-book** history available, since Kalshi keeps none). Also paper-trades FINAL_TREND and SURGE_HOLD (both retired) |
| `pm_lol_bot.py` | paper | Polymarket League of Legends: at 2-0 in a best-of-5, buy the cheaper "Game 4 winner" side (a 3-0 sweep settles that market 50/50). Public API only, never orders |
| `kalshi_accel_bot.py`, `kalshi_velocity_bot.py` | retired | Buy-then-sell scalpers. Kept for reference; scalping loses to two fees + spread |
| `kalbot_web.py` | dashboard | Phone-friendly read-only dashboard over all bot logs (stdlib HTTP, Basic auth). Live / Paper tabs, per-bot daily P&L, price-path popover per trade |
| `kalbot_status.py` | tool | One-screen terminal status (older; covers momo + scalpers) |

### Trading / account tools

| File | What it does |
|---|---|
| `kalshi_trade.py` | API auth (RSA-PSS request signing), V2 order endpoint, manual `buy` / `sell` / `status` CLI. Shared by every bot |
| `kalshi_transfer.py` | Show cash per exchange shard; move cash to the crypto shard |
| `kalshi_latency.py` | Order round-trip latency test (still on the old V1 order endpoint) |

### Data + research (run on a PC)

| File | What it does |
|---|---|
| `kalshi_trades_scan.py` | Downloads **every trade** for settled windows (public API, threaded, resumable) and rebuilds a per-second bid/ask for each window → `kalshi_cache/kxbtc15m_1s.csv.gz` (900 rows per window) |
| `momo_backtest.py` | Replays the live momo rule second by second with the bot's real timing (poll, 1 s fill delay, IOC misses, fees). Also replays double-down |
| `strategies_backtest.py` | FINAL_TREND, SURGE_HOLD, FLOW_FADE with the same fill engine; 70/30 train/test split |
| `ml_features.py`, `ml_train.py` | Can a model beat the market's own price? 42 features, walk-forward by half-month, November held out |
| `ml_scalp.py` | Can a model time buy-then-sell trades well enough to beat costs? |
| `btc_spot_scan.py` | Coinbase BTC-USD 1-minute candles, to test whether BTC's trend/volatility explains when momo works |
| `kalshi_btc15m_scan.py`, `kxbtc15m_analysis.py` | First-generation research on Kalshi's 1-minute candles |
| `momo_score.py`, `momo_chart.py`, `momo_archive.py` | Score momo signals against settlements, HTML chart, archive old log rows |

### Deployment

`deploy/` holds systemd unit files for each service. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

---

## How the backtests model fills (the part that matters most)

Kalshi has **no historical order book**, only a trade tape. `kalshi_trades_scan.py` rebuilds quotes
from it: the last price a YES-buyer paid ≈ YES ask, the last price a NO-buyer paid ≈ YES bid
(forward-filled; a second is usable only if both sides traded within 5 s and bid < ask). Checked
against Kalshi's real 1-minute quotes: **93% exact, 99% within 1¢**.

Every backtest then uses the same execution model:

1. The signal at second *t* uses only data up to *t*.
2. The order is an immediate-or-cancel limit at ask(*t*) + 1¢.
3. It fills at second *t+1*'s ask if that is ≤ the limit; otherwise it **misses**.
4. Taker fee `ceil(0.07·C·P·(1−P))`, computed at 10 contracts. Hold to settlement unless the rule exits.

Step 3 turned out to be the most important line in the project. With an instant fill, momentum
looked like +1.2¢/contract; with a 1-second delay it was −2.0¢. Real moves run away before a slow
order fills, so the fills you do get are disproportionately the fake moves.

---

## Results at a glance

93 days, Aug 12 – Nov 12 2026 (8,718 windows), 1 s fill delay, fees at 10 contracts. "±" is a 95% range.

| Rule | Trades | EV / contract | Earlier months (Jun 15 – Aug 11, held out) | Verdict |
|---|---|---|---|---|
| Momo v2.2 (40–49¢, +8¢/180 s, 1 s polls, hold) | 1,745 | **+2.55¢ ± 2.3** | **−2.5¢ ± 3.1** (970) | Running small live; unproven |
| Original momo (30–50¢, +5¢, 3 s polls) | 2,235 | +0.2¢ ± 2.0 | — | No edge |
| FINAL_TREND (last minute, ask 60–92¢) | 1,319 | +2.0¢ ± 2.0 | ~+0.5¢ | Retired (live paper −2.8¢) |
| SURGE_HOLD (jump then hold) | 1,612 | +0.3¢ ± 2.3 | ~0 | Retired (live paper −6.7¢) |
| FLOW_FADE (fade one-sided taker flow) | 508 | +3.3¢ ± 4.3 | ~−3¢ | Never deployed |
| ML: model vs market price | — | market price wins every fold | — | No edge from Kalshi data alone |
| Scalping (buy then sell) | — | −1 to −5¢ everywhere | — | Dead: two fees + spread |
| Polymarket LoL Game 4 at 2-0 | 578 series | +4.3¢/share ± 3.1 (liquid +2.8¢) | train +4.7 / test +3.5 | Paper only |

Details, caveats and the reasoning behind each line are in [docs/JOURNEY.md](docs/JOURNEY.md).

---

## Safety rails in the live bot

- `--risk-pct` sizes from the live cash balance on the market's shard, re-read before every order.
- `--max-daily-loss` stops new entries for the day (unsettled trades count as fully lost).
- `--min-balance`, `--max-contracts` hard caps.
- `--prod` without `--dry-run`/`--paper` asks you to type `PROD` (or pass `--yes-real-money` for a service).
- Kill file: create `STOP` (momo), `STOP_STRAT`, `STOP_PMLOL`, `STOP_<TAG>` next to the script and the bot exits cleanly.
- `--reconcile` rebuilds live P&L from Kalshi's own fill records.

## License

[MIT](LICENSE). Use it however you like, at your own risk. The software comes with no warranty, and that includes any money you trade with it.
