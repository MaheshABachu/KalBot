# KalBot — Kalshi BTC 15-minute trading bots

Research and paper-trading bots for Kalshi's **KXBTC15M** markets: "Will Bitcoin be up or down
at the end of this 15-minute window?" Each window has a YES (up) and a NO (down) contract that
pays **$1** if right and **$0** if wrong, priced 1¢–99¢.

> **Status:** everything is **paper trading** (live prices, no real orders). Real orders are blocked
> until the Kalshi V2 order-endpoint migration (see `NEXT_STEPS.md`). Nothing here is proven or
> financial advice.

---

## The bots at a glance

| Bot | File | VM service | What it does | Expected (backtest) |
|---|---|---|---|---|
| **Strategies** | `kalshi_strat_bot.py` | `kalbot-strat` | Paper-trades **FINAL_TREND** and **SURGE_HOLD** side by side; records real quotes every second | FINAL_TREND ~11/day, +7.1¢/contract · SURGE_HOLD ~17/day, +6.0¢ |
| **Momentum** | `kalshi_momo_bot.py` | `kalbot` | Late-window underdog momentum (original strategy) | ~17/day; +5.3¢ on candles, **−2.8¢** with realistic 1 s fills |
| **Acceleration** | `kalshi_accel_bot.py` | `kalbot-accel` | Scalper: buys accelerating side, sells when acceleration fades | **Retired 2026-11-10** |
| **Velocity** | `kalshi_velocity_bot.py` | `kalbot-vel` | Scalper: buys side rising ≥3¢/s, sells when it stops | **Retired 2026-11-10** |
| **Polymarket LoL G4** | `pm_lol_bot.py` | `kalbot-pmlol` | PAPER: LoL best-of-5 at 2-0 → buy the cheaper **Game 4** side (3-0 sweep settles 50/50) | ~1/day in season; +4.3¢/share all series, ~+2.8¢ liquid (not proven) |

Backtest numbers are optimistic — plan on **half**. Judge each bot at **~300 paper trades**.

---

## Checking how the bots are doing (on the VM)

Open the VM's browser SSH window, then:

```bash
cd /opt/kalbot

# Phone dashboard: see "Phone dashboard" below (http://<VM IP>:8080)

# Everything at once (momo, accel, velocity)
python3 kalbot_status.py            # add --watch to refresh every 10 s

# Strategies bot (FINAL_TREND + SURGE_HOLD)
python3 kalshi_strat_bot.py --report --last 10

# Momentum bot
python3 momo_score.py --last 10     # summary, per-day table, verdict
python3 momo_chart.py               # chart of today's trades -> momo_chart.html (see below)

# Scalpers
python3 kalshi_accel_bot.py --report --last 10
python3 kalshi_velocity_bot.py --report --last 10
```

Reading the reports:
- **EV / contract** = average profit per contract after fees. `+/-` is the 95% noise range — while it
  is wider than the EV, the result means nothing yet.
- **$@10 / $@60** = total P&L if every trade had been 10 or 60 contracts.
- **missed** (strategies bot) = signal fired but the price ran past the limit before the paper fill.
- **pending** = window not settled yet (settles 1–2 minutes after close).
- **"today"** resets at midnight server time (America/Chicago).

**Is a bot running?**
```bash
systemctl status kalbot-strat        # look for "Active: active (running)"
journalctl -u kalbot-strat -n 20     # last 20 log lines; -f to follow live (Ctrl+C to leave)
tail -3 strat_ticks_$(date +%F).csv  # newest quote rows should be seconds old
```
Swap in `kalbot`, `kalbot-accel` or `kalbot-vel` for the other bots.

**Viewing the momo chart:** run `python3 momo_chart.py`, then
`cp /opt/kalbot/momo_chart.html ~/`, then use the SSH window's **Download file** with
`~/momo_chart.html` and open it in a browser. (Downloads from `/opt` fail.)

---

## Phone dashboard (`kalbot_web.py`)

A web page on the VM showing every bot (service up?, last quote, today / all-time P&L at 10 or
60 contracts, win rate, EV ± noise, open position, running P&L line, recent trades). Refreshes
itself every 15 s. Read-only — it only reads the bots' CSV logs. Password protected.

**One-time setup** (VM browser SSH; upload `kalbot_web.py` first):
```bash
cp ~/kalbot_web.py /opt/kalbot/
cd /opt/kalbot
# pick your own password (8+ characters); typing is hidden
read -s -p "Dashboard password: " PW; echo "$PW" > web_password.txt; unset PW; chmod 600 web_password.txt

sudo tee /etc/systemd/system/kalbot-web.service > /dev/null <<'EOF'
[Unit]
Description=KalBot phone dashboard
After=network-online.target

[Service]
User=kalbot
WorkingDirectory=/opt/kalbot
ExecStart=/usr/bin/python3 -u kalbot_web.py --port 8080
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now kalbot-web
curl -s -o /dev/null -w "%{http_code}\n" localhost:8080/    # 401 = running, wants the password
```

**Open port 8080 in the Google Cloud firewall** (once). Cloud Console → `>_` icon at top right
(Cloud Shell), then:
```bash
gcloud compute firewall-rules create kalbot-web --project <PROJECT_ID> \
  --allow tcp:8080 --target-tags kalbot-web --description "KalBot dashboard"
gcloud compute instances add-tags kalbot --zone <ZONE> --project <PROJECT_ID> --tags kalbot-web
gcloud compute instances describe kalbot --zone <ZONE> --project <PROJECT_ID> \
  --format="get(networkInterfaces[0].accessConfigs[0].natIP)"     # prints the VM's external IP
```
On your phone open `http://<that IP>:8080`, enter any user name + your password, then
"Add to Home Screen" so it opens like an app. The external IP can change if the VM is stopped
and started — re-run the last command to get the new one.

Note: plain `http`, so the password and page travel unencrypted. It only shows paper results,
but don't reuse an important password. Change it: edit `web_password.txt`, then
`sudo systemctl restart kalbot-web`. Turn it off: `sudo systemctl disable --now kalbot-web`.

## Running the bots

### On the VM (Google Cloud, always on)

VM: project `<PROJECT_ID>`, instance `kalbot`, zone `<ZONE>`, code in `/opt/kalbot/`.

**Update or add a file:** SSH window → **Upload file** (lands in your home folder), then
```bash
cp ~/<file>.py /opt/kalbot/          # add sudo if "permission denied"
sudo systemctl restart <service>     # so the running bot picks up the new code
```
`kalshi_trade.py` and `kalshi_momo_bot.py` are shared by every bot — upload them whenever they change.

**Install a bot as a service** (one time per bot; example = strategies bot):
```bash
sudo tee /etc/systemd/system/kalbot-strat.service > /dev/null <<'EOF'
[Unit]
Description=KalBot strategy paper trader (FINAL_TREND + SURGE_HOLD)
After=network-online.target

[Service]
User=kalbot
WorkingDirectory=/opt/kalbot
ExecStart=/usr/bin/python3 -u kalshi_strat_bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now kalbot-strat
```
For the other bots use the same file with these names and commands:

| Service | `ExecStart=` |
|---|---|
| `kalbot` | `/usr/bin/python3 -u kalshi_momo_bot.py --prod --dry-run` |
| `kalbot-accel` | `/usr/bin/python3 -u kalshi_accel_bot.py --prod --dry-run` |
| `kalbot-vel` | `/usr/bin/python3 -u kalshi_velocity_bot.py --prod --dry-run` |

**Momo paper bots with double down** (`kalbot-paper@.service` template; `@10` = double down at -10c, `@5` = -5c):
upload `kalbot-paper@.service`, `kalshi_momo_bot.py`, `kalbot_web.py`, then
```bash
sudo cp ~/kalbot-paper@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kalbot-paper@10 kalbot-paper@5
```
They read the prod order book (no key, never order), simulate fills like the backtest at 10 contracts,
and log `momo_dd10_trades.csv` / `momo_dd5_trades.csv` (+ `_signals.csv`). Dashboard cards "Momo double
down -10c / -5c" appear after their first signal. Stop one: `sudo systemctl stop kalbot-paper@5`.

**Start / stop / restart:**
```bash
sudo systemctl start kalbot-strat      # start now
sudo systemctl stop kalbot-strat       # stop now
sudo systemctl restart kalbot-strat    # after uploading new code
sudo systemctl disable kalbot-strat    # don't start on reboot
```
Each bot also stops cleanly if its kill file appears in `/opt/kalbot`:
`STOP_STRAT`, `STOP` (momo), `STOP_ACCEL`, `STOP_VEL` — e.g. `touch STOP_STRAT`.
Delete the file before starting the bot again (systemd will keep restarting it otherwise).

### Momentum bot with REAL money (`kalbot` service)

Live orders use Kalshi's V2 order endpoint (`POST /portfolio/events/orders`; the old
`/portfolio/orders` returns HTTP 410). Tested on demo 2026-11-11.

1. On kalshi.com (the real site, not demo): deposit money, then Account → API Keys → create a key.
   Save the **key ID** and the downloaded **private key file**. Demo keys do not work on prod.
2. Browser SSH → **Upload file**: `kalshi_trade.py`, `kalshi_momo_bot.py`, `kalbot_web.py`, the key file.
3. Install them (replace `KEYFILE` and `KEYID`):
   ```bash
   cd /opt/kalbot
   cp ~/kalshi_trade.py ~/kalshi_momo_bot.py ~/kalbot_web.py .
   cp ~/KEYFILE prod.key
   chmod 600 prod.key
   echo KEYID > apiKey.txt
   ```
4. Test by hand (type `PROD`, check the balance line, then Ctrl+C):
   ```bash
   sudo systemctl stop kalbot
   python3 kalshi_momo_bot.py --prod --risk-pct 3 --max-daily-loss 4
   ```
5. Switch the service from paper to live:
   ```bash
   S=/etc/systemd/system/kalbot.service
   sudo sed -i 's/--prod --dry-run/--prod --risk-pct 3 --max-daily-loss 4 --yes-real-money/' $S
   grep ExecStart $S
   sudo systemctl daemon-reload
   sudo systemctl restart kalbot kalbot-web
   journalctl -u kalbot -n 20
   ```
   The service has no keyboard, so `--yes-real-money` replaces typing `PROD`.
6. Emergency stop: `touch /opt/kalbot/STOP` or `sudo systemctl stop kalbot`.
   Back to paper: `sudo sed -i 's/--risk-pct 3 --max-daily-loss 4 --yes-real-money/--dry-run/' $S`,
   then `daemon-reload` and `restart` again.

Live settings: `--risk-pct 3` = 3% of **cash** per trade, re-read before every order
(at least 1 contract; $40 → 2–3 contracts at 30–50¢). `--max-daily-loss 4` = no new trades
for the rest of the day after −$4 (unsettled trades count as fully lost). `--min-balance 5` = stop
under $5 cash. `--max-contracts 50` = hard cap. Real trades → `momo_live_trades.csv`, cost and fees
from Kalshi's fills; the dashboard shows them in a separate **Momentum LIVE ($)** card in real
dollars. The paper Momentum card keeps scoring the same signals at ask+1¢, so you can compare the
two directly.

**Clear out old momo logs** (e.g. results from a buggy version):
```bash
python3 momo_archive.py --since "2026-11-08 09:30"        # preview
python3 momo_archive.py --since "2026-11-08 09:30" --yes  # move older rows to momo_*_archive.csv
```

### On your PC (for testing)
Same commands without the service; stop with Ctrl+C.
```bash
python kalshi_strat_bot.py                    # paper, prod prices, no key needed
python kalshi_momo_bot.py --prod --dry-run
python kalshi_accel_bot.py --prod --dry-run
python kalshi_velocity_bot.py --prod --dry-run
```
`--prod` on momo/accel/velocity asks you to type `PROD` unless `--dry-run` is set. Without
`--prod` they use Kalshi's **demo** exchange (needs a demo API key). Run any bot with `-h` for all
settings (contracts, price limits, daily loss cap, …).

---

## The strategies

### FINAL_TREND (`kalshi_strat_bot.py`)
With **60–15 s left**, buy the side whose mid price rose **>10¢ over the last 60 s**, if its ask
is **60–92¢**. Hold to settlement.
*Why:* with under a minute left BTC rarely crosses back over the strike, and the price lags.
Backtest: 113 trades, 86% win, avg entry 78¢, **+7.1¢ ± 6.3¢**/contract; all 9 nearby settings
positive; 11 of 13 days positive. Risk: you pay ~78¢ to win ~22¢ — one loss erases ~3.5 wins.

### SURGE_HOLD (`kalshi_strat_bot.py`)
With **3–1 min left**, if a side's mid **jumped >10¢ within 10 s and then held (±2¢) for 10 s**,
buy it if its ask is **25–75¢**. Hold to settlement.
*Why:* late jumps tend to keep going (+7¢ vs price on average), but chasing the jump loses that
to bad fills. Waiting for the price to hold filters spikes and gets a calm fill.
Backtest: 182 trades, 59% win, **+6.0¢ ± 6.8¢**; unseen test +5.9¢; 10 of 13 days positive.

### Momentum (`kalshi_momo_bot.py`)
With **5–2 min left**, buy the side whose ask is **30–50¢**, spread ≤2¢, and mid **rose >5¢ over
the last 3 min**; IOC at ask+1¢; hold. One trade per window.
On 1-minute candles (Oct 6–Nov 6) it showed +5.3¢. Replayed second by second with a realistic
1 s fill delay it is **−2.8¢**: real moves run away before the order fills, so the fills you get
are mostly the fake moves. Kept running to compare live results.

### Polymarket LoL Game 4 (`pm_lol_bot.py`) — paper only
Every LoL best-of-5 on Polymarket lists a "Game 4 Winner" market before the series. If the series
ends 3-0, Game 4 is never played and that market settles **50/50** (each share pays 50¢). Once a
team leads **2-0**, the bot buys whichever Game 4 side is under 50¢ and holds to settlement.
Backtest (302 series Feb–Nov 2026, 1¢ slip + taker fee): **+4.3¢/share ±3.1**, train +4.7 / test +3.5;
liquid series only (Game 1 volume ≥ $20k, the bot's default filter): **+2.8¢** (not proven at 95%).
$1,000 at 3% → ~$1,500 in 9 months on liquid series; at half edge ~$1,250. LoL off-season Nov–Jan.
No API key, never sends orders. It simulates a taker fill on the real order book and logs
`pmlol_trades.csv`, `pmlol_signals.csv` (every 2-0, traded or skipped + why), `pmlol_books.csv`
(Game 4 book at every score change, to test other entries later), `pmlol_state.json` (paper bankroll).
```
python3 pm_lol_bot.py --scan          # open LoL BO5 series and their score
python3 pm_lol_bot.py --report        # paper equity + settled trades
sudo cp kalbot-pmlol.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now kalbot-pmlol
touch STOP_PMLOL                      # kill switch
```
Key question for the paper run: real spread/depth at entry (backtest assumed 1¢ over mid; at 3¢ the edge is gone).

### Acceleration / Velocity (`kalshi_accel_bot.py`, `kalshi_velocity_bot.py`)
Scalpers that buy and sell within a window (details in each file's header). Research found
scalping loses 2.8–3.3¢/contract to two fees + spread, so treat these as experiments.
Accel results before 2026-11-08 used a stale price feed — ignore them (`accel_trades_oldfeed.csv`).

### Backtest method (FINAL_TREND / SURGE_HOLD)
1,011 windows (Oct 18–29 + Nov 8) of every trade, rebuilt into per-second bid/ask (match Kalshi's
recorded quotes 93% exactly, 99% within 1¢). Signal uses data up to second *t*; fill at second
*t+1*'s ask only if ≤ signal ask + 1¢, else missed; taker fee `ceil(0.07·C·P·(1−P))` at 10
contracts; rules found on the first 70% of windows, checked on the last 30%. ~20 variants were
tried and the data is only ~11 days, so the real edge is probably half or less.

**General findings:** prices are well calibrated (buying blindly loses 1–3¢ after fees);
scalping loses at every holding period; heavy favorites (90–99¢) only break even.

---

## Research tools (run on your PC)

| File | Purpose |
|---|---|
| `kalshi_trades_scan.py` | Download every trade for past windows (public API) → `kalshi_cache/kxbtc15m_1s.csv.gz`, one row per window-second. `--days 21`; resumable; `--consolidate-only` rebuilds the merged file |
| `strategies_backtest.py` | Backtest FINAL_TREND, SURGE_HOLD, FLOW_FADE with realistic fills (`--delay 2`, `--slip 0`, `--no-retry`, `--list 10`). Needs `pip install numpy pandas` |
| `momo_backtest.py` | Replay the momo rule second by second (`--poll 60` = old candle-style) |
| `kalshi_btc15m_scan.py` / `kxbtc15m_analysis.py` | Older 1-minute-candle download + research |
| `kalshi_latency.py` | Order round-trip latency test (needs the V2 order endpoint) |
| `kalshi_trade.py` | API auth + manual buy/sell/status CLI; shared by everything |

---

## Position sizing (when real money is allowed)

Use **1–2% of bankroll per trade** (e.g. $2,500 → ~60 contracts at ~40¢). In the momo backtest,
5% sizing had a 60–83% chance of a 20%+ drawdown and all-in sizing went broke by the 3rd trade.

Rollout: paper ~300 trades per strategy → real money at 1% for 2–4 weeks → 2% only after 300+ live
trades at ≥ +3¢/contract. Stop any strategy whose live EV is ≤ 0¢.

---

## Requirements

- Python 3.10+. Bots, scoring and charts use the standard library only.
- `pip install cryptography` only for signed (order-placing) requests.
- `pip install numpy pandas` only for `strategies_backtest.py`.
- Credentials (only for real/demo orders): key ID in `apiKey.txt` or `KALSHI_KEY_ID`; private key
  via `KALSHI_KEY_FILE` or a `.key`/`.pem` file here. All gitignored — never commit them.
