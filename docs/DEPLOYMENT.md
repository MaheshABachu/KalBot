# Deployment

The bots are plain Python scripts that loop forever. They were run on a Google Cloud **e2-micro**
VM (free tier, Ubuntu 24.04) as systemd services, but any always-on Linux box works. Everything
below assumes the code lives in `/opt/kalbot` and runs as a user called `kalbot`. Change
`User=` in the files under `deploy/` if your user is different.

## 1. Set up the box

```bash
sudo useradd -m kalbot                        # or use your own user and edit deploy/*.service
sudo mkdir -p /opt/kalbot && sudo chown kalbot: /opt/kalbot
sudo -u kalbot git clone <this repo> /opt/kalbot
sudo timedatectl set-timezone America/Chicago # "today" in reports = server-local day
python3 -m pip install cryptography            # only if the bot will sign requests (orders/balance)
```

Paper bots, the recorder and the dashboard need only the standard library.

## 2. Install services

```bash
cd /opt/kalbot
sudo cp deploy/kalbot-strat.service deploy/kalbot.service deploy/kalbot-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kalbot-strat kalbot
```

| Unit | Runs | Needs a key |
|---|---|---|
| `kalbot-strat` | Order-book recorder (`strat_ticks_<date>.csv`) + FINAL_TREND/SURGE_HOLD paper | no |
| `kalbot` | Momo bot. Ships as `--prod --dry-run` (signals only); see section 5 for live | live only |
| `kalbot-paper@N` | Momo paper bot with double-down at −N¢ (`@10`, `@5`) | no |
| `kalbot-paper-trend` | Momo paper: 10 contracts on trend trades / 3 on bounce, double-down on trend only | no |
| `kalbot-pmlol` | Polymarket LoL Game 4 paper bot | no |
| `kalbot-web` | Dashboard on port 8080 | no |

Everyday commands:

```bash
systemctl status kalbot-strat            # "Active: active (running)"?
journalctl -u kalbot -n 30               # last log lines (-f to follow)
sudo systemctl restart kalbot            # after changing code
sudo systemctl disable --now kalbot-vel  # stop for good
tail -3 strat_ticks_$(date +%F).csv      # recorder rows should be seconds old
```

**Kill files.** Each bot exits cleanly when its file appears next to the script: `STOP` (momo),
`STOP_STRAT`, `STOP_PMLOL`, `STOP_<TAG>` for `--paper TAG`. Delete the file before restarting,
otherwise systemd restarts the bot and it exits again immediately.

## 3. Check results

```bash
python3 kalshi_strat_bot.py --report --last 10
python3 momo_score.py --last 10          # paper/dry-run momo signals vs settlements
python3 momo_chart.py                    # -> momo_chart.html
python3 pm_lol_bot.py --report
python3 kalshi_momo_bot.py --prod --reconcile --key-file prod.key   # live P&L from Kalshi fills
```

How to read the reports:

- **EV / contract**: average profit per contract after fees. The `±` is a 95% noise range. While it is
  wider than the EV, the result does not mean anything yet.
- **$@10 / $@60**: total P&L if every trade had been 10 or 60 contracts.
- **missed**: the signal fired but the price ran past the limit before the simulated fill.
- Rule of thumb: judge a strategy at **~300 trades**, not before.

## 4. Phone dashboard (`kalbot_web.py`)

Read-only page over the bots' CSV logs, refreshing every 15 s. It has Live and Paper tabs, a daily P&L
page per bot, and a popover with each trade's price path (that popover needs `kalbot-strat` running).

```bash
cd /opt/kalbot
read -s -p "Dashboard password: " PW; echo "$PW" > web_password.txt; unset PW; chmod 600 web_password.txt
sudo cp deploy/kalbot-web.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now kalbot-web
curl -s -o /dev/null -w "%{http_code}\n" localhost:8080/    # 401 = up, wants the password
```

Open port 8080 to the internet (Google Cloud example):

```bash
gcloud compute firewall-rules create kalbot-web --allow tcp:8080 --target-tags kalbot-web
gcloud compute instances add-tags <VM_NAME> --zone <ZONE> --tags kalbot-web
gcloud compute instances describe <VM_NAME> --zone <ZONE> \
  --format="get(networkInterfaces[0].accessConfigs[0].natIP)"
```

Then browse to `http://<IP>:8080` with any user name and your password. **Plain HTTP:** the
password travels unencrypted. Use a throwaway password, or put it behind an SSH tunnel /
reverse proxy with TLS. `--bind 127.0.0.1 --no-auth` is allowed for local-only use.

## 5. Real money (momo bot)

Read [JOURNEY.md](JOURNEY.md) first. The rule failed its out-of-sample exam.

1. On kalshi.com: deposit, then Account → API Keys → create a key. Save the key ID and private key.
2. On the box: `echo <KEY_ID> > apiKey.txt`, copy the key to `prod.key`, `chmod 600 prod.key apiKey.txt`.
3. Move cash to the crypto shard (API orders are not auto-funded):
   `python3 kalshi_transfer.py` (show), `python3 kalshi_transfer.py --all` (move).
4. Test by hand: `python3 kalshi_momo_bot.py --prod --key-file prod.key --risk-pct 1 --max-daily-loss 5`
   (type `PROD`, check the balance line, Ctrl+C).
5. Edit `/etc/systemd/system/kalbot.service` and replace `--dry-run` with your live flags plus
   `--key-file /opt/kalbot/prod.key --yes-real-money`. The configuration that ran live:

   ```
   --risk-pct 1 --trend-risk-pct 3 --poll 1 --mom-cents 8 --min-price 40 --stop-pct 0
   --max-daily-loss 10 --dd-cents 10 --dd-trend-only
   ```
6. `sudo systemctl daemon-reload && sudo systemctl restart kalbot && journalctl -u kalbot -n 20`.

Real trades go to `momo_live_trades.csv` and the balance to `momo_live_state.json`. The dashboard shows
them in a separate "Momentum LIVE ($)" card. Emergency stop: `touch /opt/kalbot/STOP` or
`sudo systemctl stop kalbot`.

## Gotchas learned the hard way

- **Cash is per exchange shard.** The first live signals failed with `insufficient_balance` even with
  money in the account.
- **Kalshi's V1 order endpoint is gone** (`HTTP 410 deprecated_v1_order_endpoint`). `kalshi_trade.py`
  uses `POST /portfolio/events/orders`. Count and price are strings, and a NO buy is sent as an ask on the YES book.
- **Browser-SSH upload never overwrites.** A second upload of `x.py` lands as `x_(1).py`, so
  `cp ~/x.py` silently copies the old file. Delete before uploading, and `grep` for a new line after copying.
- Long heredocs pasted into browser SSH can get truncated. Copy unit files from `deploy/` instead.
- The VM's external IP changes if it is stopped and started.
