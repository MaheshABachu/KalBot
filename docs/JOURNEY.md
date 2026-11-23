# Looking for an edge in 15-minute Bitcoin markets

*A log of what I tried, why I tried it, and what the data said. November 6–23, 2026.*

I wanted to learn how trading research actually works by doing it on a real market with real
data. I picked Kalshi's **KXBTC15M** market: every 15 minutes, "will BTC be higher than the strike at
the close?" YES and NO contracts trade from 1¢ to 99¢ and pay $1 or $0. The market is fast, settles
96 times a day, and the full trade history is public, so ideas can be tested quickly.

I did the research with Claude Code as a pair programmer. It wrote most of the code and ran the
experiments, and I made the calls on what to test, what to believe, and what to put money on.

The one-paragraph answer, so you don't have to read to the end: **the market is priced about as
well as I could measure.** Most ideas lost money once fills were modelled honestly. One rule looked
good over three months, and I ran it with a small amount of real money. When I tested it on two
earlier months that I had held back, it lost. The most valuable thing I built was not a strategy.
It was a backtest I could trust, and the habit of trying to break my own results.

---

## How to read the numbers

- **¢/contract (EV)** = average profit per contract after fees. +2¢ on 10 contracts = +$0.20 a trade.
- **± X** = 95% noise range. If the range crosses zero, the result could easily be luck.
- Costs are why most ideas die. The spread is ~1¢ and the taker fee is about 1.8¢ per contract near
  50¢, so a rule needs about **+2.5¢ of real edge** to break even.
- "Plan on half" means this: when you pick the best of many variants, the winner is partly the luckiest.
  I assumed the real edge would be about half the backtest's.

---

## Phase 1: minute candles and a first idea (Nov 6)

**Thinking.** Before building anything, check whether the market makes obvious mistakes. Kalshi
offers 1-minute candlesticks with real bid/ask quotes. I downloaded a month of them (2,783 windows,
Oct 6 – Nov 6) and asked simple questions.

**What came out:**
- **Prices are well calibrated.** Contracts at 40¢ won about 40% of the time. Buying blindly at any
  price lost 1–3¢ after fees.
- **Scalping (buy, sell a few minutes later) lost at every holding period** (−2.8 to −3.3¢). You pay
  the spread plus two fees, and the price doesn't move in your favour often enough.
- **Heavy favourites (90–99¢) only broke even.**
- "Bet on last window's result" won 50.1%. At $10 a trade, fees alone ate $332 of the $410 lost
  over 1,008 windows.
- One rule stood out: **late-window momentum ("momo")**. With 5–2 minutes left, buy the side that is
  still cheap (30–50¢) but whose price has risen more than 5¢ over the last 3 minutes. On candles:
  **+5.3¢/contract**.

**Change.** I built `kalshi_momo_bot.py` and started paper trading it (signals only, no orders).
I also built two scalpers (acceleration and velocity) as experiments, even though the research said
scalping loses.

## Phase 2: the data feed was lying (Nov 6–8)

The first paper results were bad. Looking closer, the bots were reading Kalshi's `/markets` endpoint,
whose prices could be stale by many seconds. A momentum bot that sees prices late is buying moves
that already happened.

**Change.** Every bot switched to the live **order book** (YES ask = 1 − best NO bid). Logs from
before the fix were archived, not mixed in. The scalpers were retired on Nov 10, which matched
the research.

**Lesson:** check your data source before you check your strategy.

## Phase 3: rebuilding per-second history (Nov 8)

**Thinking.** One price per minute is too coarse for a rule that trades in the last few minutes.
Kalshi keeps **no historical order book**, but it does publish every trade with millisecond
timestamps, and each trade shows which side crossed the spread. The last price a YES-buyer paid is
roughly the YES ask, and the last price a NO-buyer paid is roughly the YES bid. From that you can
rebuild a quote for every second.

**Check.** I compared the rebuilt quotes with Kalshi's real minute candles. The first comparison
said only 48% matched. That was an off-by-one bug: a candle's close is the second *before* the
minute ends. With that fixed: **93% exact, 99% within 1¢.** The data was good enough to use.

**The most important result of the project.** I replayed momo second by second, first with
instant fills and then with a realistic **1-second delay** before the order reaches the book, using
an immediate-or-cancel order at ask + 1¢:

| Same windows | EV / contract |
|---|---|
| Instant fill | +1.2¢ |
| 1 s delay, IOC misses | **−2.0¢** |

When the price really is moving, it moves past your limit before you fill and you miss. When the
"move" is noise, it sits still and you fill. So the fills you actually get are mostly the bad ones.
This is **adverse selection**, and from here on every backtest used the delayed fill model.

**New rules.** With per-second data (1,011 windows, ~11 days) I found three new candidates:
FINAL_TREND (last minute, buy the side that rose >10¢), SURGE_HOLD (a 10¢ jump that holds for 10 s),
FLOW_FADE (fade one-sided taker flow). They showed +7.1¢, +6.0¢ and +16.8¢. FLOW_FADE failed its own
30% hold-out right away. The other two went into a new paper bot, `kalshi_strat_bot.py`, which
also **records the real order book every second**. That turned out to be its most useful job.

I also built a phone dashboard (`kalbot_web.py`) and moved everything onto a free Google Cloud VM.

## Phase 4: more data, smaller edges (Nov 13)

**Thinking.** 11 days is a small sample and ~20 variants had been tried, so the edges were probably
inflated. I scanned three full months: **8,718 windows, Aug 12 – Nov 12**, about 17 hours of
downloading on a separate VM.

| Rule | 11 days | 93 days |
|---|---|---|
| FINAL_TREND | +7.1¢ | **+2.0¢ ± 2.0** (by month +5.3 / −0.7 / +5.0 / −2.5) |
| SURGE_HOLD | +6.0¢ | **+0.3¢ ± 2.3** (no edge) |
| FLOW_FADE | +16.8¢ | +3.3¢ ± 4.3 (mostly from October) |
| Momo (live rule) | −2.8¢ | +0.2¢ ± 2.0 |

**Lesson:** an edge found on 11 days was mostly luck. With 8× the data, everything shrank toward
zero. To prove a 1¢ edge at 95% you need about 9,000 trades.

## Phase 5: going live with a small account (Nov 11)

I wanted to learn the real mechanics, so I put **about $40** on the momo bot at 3% of cash per
trade, which is 2–3 contracts. I expected to learn more from the plumbing than from the P&L, and
that's what happened:

- Kalshi had **retired the V1 order endpoint** (HTTP 410), so orders were migrated to V2 and tested
  on the demo exchange first.
- The first two live signals failed with `insufficient_balance` although the account had money.
  Kalshi keeps **cash per exchange shard**. Deposits land on shard 0, crypto markets trade on shard 2,
  and API orders aren't funded automatically. That led to `kalshi_transfer.py` and shard-aware sizing.
- I placed a manual trade in the app on a market the bot was in, which threw off the bot's P&L.
  The fix was `--reconcile`, which rebuilds live P&L from Kalshi's own fill records.

## Phase 6: why the live paper results disagreed (Nov 11–14)

**Observation.** SURGE_HOLD's live paper trades won **31%** against the 53% the backtest
expected. After 45 trades that was −20¢/contract, about 3 standard errors below zero. A gap
that size is unlikely to be bad luck.

**Thinking.** The rule's logic was identical in the bot and the backtest. The difference had to
be the inputs. The backtest's "mid" came from trade prints, and the live bot's came from the order
book. By then the recorder had 6 days of real book data, so I replayed the same 342 windows both ways:

| SURGE_HOLD, same windows | Trades | EV |
|---|---|---|
| Trade-print quotes (backtest) | 50 | −0.7¢ |
| Order-book quotes (live) | 61 | **−14.5¢** |
| Signals only the order book produced | 21 | win 19%, −34.9¢ |

The order book flickers in ways the trade tape doesn't, and those flickers looked like "surges".
Combined with SURGE_HOLD being about zero on 93 days anyway, the decision was easy. **FINAL_TREND
and SURGE_HOLD were retired on Nov 14** (live paper: −2.8¢ over 56 trades, −6.7¢ over 102).
The recorder kept running.

**Lesson:** a backtest is only valid for the data it was run on. If live uses a different
price source, the strategy is different too.

## Phase 7: could machine learning see something I couldn't? (Nov 13)

**Thinking.** Instead of guessing rules, let a model look at everything: price, momentum at several
lookbacks, volatility, taker flow, quote age, time left, previous windows, and the strategy flags.
That came to 42 features every 5 s in the last 5 minutes, 505k rows. I trained walk-forward by
half-month and kept **November untouched** as a final exam.

**Results:**
- **The market price beat every model** (gradient boosting, residual models, logistic regression)
  on unseen log-loss in all four folds. Trading on the model's disagreements lost −0.5 to −2.5¢.
  Feature importance went almost entirely to price itself.
- **Buy-then-sell ML.** Blind round trips lost −1 to −5¢ in every price/time bucket. The model did
  have real skill (prediction vs outcome correlation +0.155 at 30 s), but not enough to beat
  ~4–5¢ of round-trip cost.
- **Swing test.** 1,800 entry/take-profit/stop combinations. On the training data, 0 were significant
  when ~45 would be expected by luck alone. Stop-losses changed the shape of the wins and losses
  but not the average.
- **Maker orders** (resting in the book instead of crossing the spread). The resting side earns
  +0.42¢/contract on average. But fills where the level gets swept lose −1.1¢ (−3 to −8¢ in the
  last 3 minutes), and a small order at the back of the queue mostly gets those swept fills. You only
  make money with queue priority.

**Lesson:** using Kalshi data alone, the price already contains what the data shows. An edge would
need outside information, such as BTC spot moving before Kalshi reprices.

## Phase 8: tuning momo (Nov 13–14)

Momo was still the only rule left, so I searched carefully and kept track of how many things I tried.

- **42 filters** (side × price range): none were significant. `both sides, 40–50¢` was positive in all
  four quarters, which made it the most robust candidate.
- **30 variants** (stops, lookbacks, timing, spread, limits). Holding to settlement beat a 50%
  stop-loss (+0.6¢ vs −1.2¢). Asks of 40–50¢, held, gave **+1.8¢ ± 2.3**. That became **v2**.
- **40-variant grid.** Polling every 1 s beat every 3 s at every momentum threshold. A 1 s poll
  with an 8¢ momentum threshold gave **+2.85¢ ± 2.4**, positive in all four quarters, with train equal
  to test. That became **v2.1**.
- **Trend sizing.** Trades where the side was still near or above its window-open price ("trend")
  made +5.9¢ (train) / +4.6¢ (test). Trades bouncing back from a fall ("bounce") made +1.9 / +0.9.
  So I sized 3% on trend and 1% on bounce. Over the backtest it ended about level with flat 3%,
  with max drawdown 24% instead of 44%. That became **v2.2**, live from Nov 14.
- **Daily loss cap.** Trades after a bad start to the day were *not* worse, and trades the $4 cap
  skipped averaged +3.8¢. I raised the cap to $10 and treated it as a guard against bugs, not
  as risk control.
- Hour of day, weekday, previous window, YES-vs-NO patterns: all noise.

Since this was the best of about 40 versions, I planned on about +1.4¢, half the backtest.

## Phase 9: the exam it failed (Nov 14)

**Thinking.** Everything so far had been tuned on Aug 12 – Nov 12. I had also downloaded **Jun 15 –
Aug 11** (5,569 windows), starting where volume became comparable. I kept it untouched as an exam
and committed to the rule before looking.

| Momo v2.2 | Trades | EV / contract | At 10 contracts |
|---|---|---|---|
| Aug 12 – Nov 12 (tuned on) | 1,745 | **+2.55¢ ± 2.3** | about +$445 |
| Jun 15 – Aug 11 (exam) | 970 | **−2.5¢ ± 3.1** | about −$240 |

By month: Jun −5.9, Jul −0.6, Aug −0.5, Sep +3.2, Oct +1.6, Nov +6.8. **All five months together:
+0.8¢ ± 2.0.** The edge was either tuned in or it belongs to a recent regime. Either way, it is not proven.

Then I tried to explain *when* it works, deciding on the tests up front and applying them to both periods:

- **BTC regime** (Coinbase 1-minute data: volatility, trend strength, BTC moving with the trade over
  1–24 h). The best cells on recent data **reversed** on the exam data. For example, "BTC aligned
  over 60 min" went from +4.4¢ to −4.5¢. 1 of 30 cells held up, which is what luck alone predicts.
- **Market volume** grew 3× from June to November. Volume ranked *within* each month: flat. The
  previous window's volume (which you know before trading): no gain over baseline at any cutoff.
  The current window's total volume looked great (≥3M contracts gave +7.1¢), but that is
  **look-ahead**. Volume after entry follows the winning move, so you can't know it when you trade.
- Choppiness, falling-into-entry filters (9 pre-set): nothing helped on both periods.

**Lesson:** a hold-out you don't touch is worth more than any number of in-sample tests. I also had
to watch for filters that quietly use the future.

## Phase 10: money management can't create an edge (Nov 14–16)

**Thinking.** If the entry is roughly break-even, can how much I buy and when I add change the
outcome? I tested 27 variants on the recent data:

- **Pyramid** (add when winning): +5.8¢/window vs +2.55 base, positive in every quarter. On the
  exam it **failed** (−3.6¢). Pyramiding magnifies whatever the entry does, in good months and bad.
- **Average down / double down** (add when the price falls 10¢): the add-on leg was ~0 on recent
  data and −3.8¢ on the exam.
- **Hedge** (buy the other side after a drop): on Kalshi YES + NO = $1, so this is *exactly* a stop-loss,
  and it was always worse than holding.
- **Martingale** (double after a loss, capped at 8×): best-looking per contract, but a $547 max
  drawdown at 10 contracts. That wipes out a $45 account many times over.

I still chose to run double-down in **paper** (−10¢ and −5¢ versions side by side), and later on the
live bot, restricted to trend trades. Paper results looked strong early (dd10: 33 trades, +21.8¢ ± 31.5),
but the noise range is huge. The honest summary from the replay: **double-down is leverage on the
base edge, not an edge of its own.** It raises the swings in both directions.

## Side project: Polymarket esports (Nov 14)

**Thinking.** If short-term price prediction is efficient, maybe market *structure* has gaps.
On Polymarket about 1.1% of binary markets settle 50/50, mostly esports and tennis. In League of Legends
best-of-5s, a "Game 4 winner" market is listed before the series. If it ends 3-0, Game 4 is never played
and the market pays 50¢ to both sides.

**Backtest** (578 best-of-5s, Feb–Nov 2026). Sweeps happened 41% of the time against 34% implied by prices.
At 2-0, buying the cheaper Game 4 side made **+4.3¢/share ± 3.1** (train +4.7 / test +3.5). On liquid
series it made +2.8¢. I caught one trap: Game 4's lifetime volume is look-ahead (a voided Game 4 never
trades), so the liquidity filter uses Game 1 volume instead. At realistic edge and sizing the
expectation was +10–40% a year, not the +300% the raw backtest suggested. `pm_lol_bot.py`
paper-trades it, but the LoL off-season (Nov–Jan) means few signals for now.

---

## What I learned

1. **Model the fill before you believe the signal.** A 1-second delay flipped momo from +1.2¢ to
   −2.0¢. Most "edges" in fast markets come from fills you would never get.
2. **Small samples lie confidently.** 11 days gave +7¢ and +17¢ edges. 93 days gave +2¢ and +3¢.
3. **Count your attempts.** The best of 40 variants overstates its edge. Plan on half and keep an
   untouched exam period. Mine was the only test that gave a clear no.
4. **Backtest and live must see the same data.** The same rule lost 14¢ more on order-book quotes
   than on trade-print quotes.
5. **Sizing changes risk, not edge.** Pyramids, double-downs and martingales magnify whatever
   the entry does. A hedge on a binary market is just a stop-loss under another name.
6. **Watch for look-ahead in filters.** Whole-window volume and lifetime volume both looked like great
   filters and were both unusable.
7. **The plumbing is half the work.** Stale feeds, deprecated endpoints, cash shards, file uploads that
   don't overwrite. None of these show up in a backtest.
8. **Prices on Kalshi are good.** A model with 42 features couldn't beat the market's own price.
   That isn't really a failure of the research; it's the answer to the question.

## Where it stands (Nov 23)

- **Live:** momo v2.2 with trend-only double-down, a ~$45 account, 1–3 contracts per trade. The
  decision point is ~300 live trades: below 0¢/contract, stop; above +1¢, consider sizing up.
  Given the failed exam, I expect it to drift to around zero.
- **Paper:** momo double-down variants and the Polymarket LoL bot.
- **Recording:** the order-book recorder keeps building the real per-second quote history that
  Kalshi doesn't provide. That is the dataset any future test should use.
- **Retired:** FINAL_TREND, SURGE_HOLD, both scalpers.

Open ideas are in [NEXT_STEPS.md](../NEXT_STEPS.md). The one I'd bet on, if any, is
the **BTC spot lead**: Kalshi windows settle on BTC, and if Kalshi's price lags spot by even a
few seconds, that would be an edge with a reason behind it. Nothing found from Kalshi's own
data has had one.
