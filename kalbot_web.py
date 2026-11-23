#!/usr/bin/env python3
"""
kalbot_web.py — Phone-friendly web dashboard for the KalBot bots.

Runs on the VM next to the bots, reads their CSV logs (read-only, never trades)
and serves one page that refreshes itself every 15 s:

  * per bot: service running?, last heartbeat, today / all-time results
    (trades, win rate, EV per contract +/- noise range, P&L at 10 or 60
    contracts), pending / missed signals, running P&L sparkline;
  * the most recent trades across all bots;
  * two tabs (Live = real money, Paper) and a detail page per bot (tap a card):
    P&L for every day, daily bar chart, running total, all trades.

Bots shown: momo (paper, live, double-down paper) and the Polymarket LoL Game 4 paper bot.
Retired: accel / velocity scalpers 2026-11-10 (load_scalper() kept), FINAL_TREND + SURGE_HOLD
(kalbot-strat) 2026-11-14 (load_strat() kept).
Momo results are looked up from Kalshi's public API at most once a minute
(same cache file as momo_score.py / kalbot_status.py).

Password: HTTP Basic auth (any user name). The password is read from
KALBOT_WEB_PASSWORD or the file web_password.txt next to this script.

  python3 kalbot_web.py                 # serve on 0.0.0.0:8080
  python3 kalbot_web.py --port 8080
  python3 kalbot_web.py --bind 127.0.0.1 --no-auth   # local testing only
"""
from __future__ import annotations

import argparse
import base64
import csv
import hmac
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from kalshi_trade import Kalshi, fnum

HERE = Path(__file__).resolve().parent
PROD_HOST = "https://api.elections.kalshi.com"
MOMO_SLIP = 0.01          # momo paper entry = ask + 1c (same as momo_score.py)
REFRESH_S = 15            # snapshot rebuild interval
MOMO_API_EVERY_S = 60     # Kalshi lookups for momo settlements
SPARK_POINTS = 120        # max points in each sparkline


# ---------------------------------------------------------------- helpers
def fee_pc(p: float, size: int = 10) -> float:
    return math.ceil(round(0.07 * size * p * (1 - p) * 100, 9)) / 100 / size


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def service(unit: str) -> dict:
    """systemd state + when it entered that state (for 'up 3h')."""
    if not shutil.which("systemctl"):
        return dict(state="n/a", since=None)
    try:
        r = subprocess.run(["systemctl", "show", unit, "-p", "ActiveState", "-p", "ActiveEnterTimestamp"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return dict(state="unknown", since=None)
    kv = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    since = None
    ts = kv.get("ActiveEnterTimestamp", "").strip()
    if ts:
        try:  # e.g. "Sun 2026-11-08 19:02:11 CST"
            since = datetime.strptime(" ".join(ts.split()[1:3]), "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            pass
    return dict(state=kv.get("ActiveState", "unknown"), since=since)


def tail_row(path: Path) -> dict:
    """Last CSV row of a (possibly large) file, without reading all of it."""
    try:
        with path.open("rb") as fh:
            header = fh.readline().decode(errors="ignore").strip().split(",")
            size = path.stat().st_size
            fh.seek(max(0, size - 4000))
            lines = fh.read().decode(errors="ignore").strip().splitlines()
    except OSError:
        return {}
    if len(lines) < 1:
        return {}
    vals = next(csv.reader([lines[-1]]), [])
    return dict(zip(header, vals)) if vals != header else {}


def mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def summarize(pcs: list[float]) -> dict:
    n = len(pcs)
    if not n:
        return dict(n=0)
    ev = sum(pcs) / n
    sd = (sum((x - ev) ** 2 for x in pcs) / max(n - 1, 1)) ** 0.5
    return dict(n=n, win=sum(x > 0 for x in pcs) / n, ev=ev, ci=1.96 * sd / math.sqrt(n), total=sum(pcs))


def spark(pcs: list[float]) -> list[float]:
    """Cumulative P&L per contract, thinned to SPARK_POINTS."""
    out, run = [0.0], 0.0
    for p in pcs:
        run += p
        out.append(round(run, 4))
    if len(out) > SPARK_POINTS:
        step = len(out) / SPARK_POINTS
        out = [out[int(i * step)] for i in range(SPARK_POINTS)] + [out[-1]]
    return out


def trade(bot, t, ticker, side, entry, pc, note=""):
    return dict(bot=bot, time=t, ticker=ticker, side=side, entry=entry, pc=pc, note=note)


# ---------------------------------------------------------------- one window's price path
# kalbot-strat records the prod order book every second for every KXBTC15M window in
# strat_ticks_<date>.csv (time_local,ticker,seconds_left,yes_bid,yes_ask,...). The trade
# popover on the page asks for one window: YES bid/ask every WINDOW_STEP_S seconds.
TICKER_RE = re.compile(r"^KXBTC15M-[0-9A-Z]{6,14}-[0-9]{1,3}$")
WINDOW_STEP_S = 3
_win_cache: dict[str, bytes] = {}
_win_lock = threading.Lock()


def window_json(ticker: str, when: str) -> bytes | None:
    """Price path of one window from the tick recordings. `when` = a time inside the window
    (the trade's entry time, local) - picks the day file(s) and marks the entry."""
    if not TICKER_RE.match(ticker):
        return None
    try:
        t0 = datetime.strptime(when[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    with _win_lock:
        hit = _win_cache.get(ticker)
    if hit is not None:
        return hit
    days = [t0.date()]
    if t0.hour == 0 and t0.minute < 20:          # window may have started yesterday
        days.insert(0, t0.date() - timedelta(days=1))
    if t0.hour == 23 and t0.minute >= 40:        # ... or close after midnight
        days.append(t0.date() + timedelta(days=1))
    needle = f",{ticker},".encode()
    when_s = t0.strftime("%Y-%m-%d %H:%M:%S")
    pts: list[list[float]] = []
    entry_left = None
    last_bucket = None
    for d in days:
        try:
            fh = (HERE / f"strat_ticks_{d:%Y-%m-%d}.csv").open("rb")
        except OSError:
            continue
        with fh:
            for line in fh:
                if needle not in line:
                    continue
                p = line.decode("utf-8", "replace").rstrip("\r\n").split(",")
                try:
                    left, bid, ask = float(p[2]), float(p[3]), float(p[4])
                except (ValueError, IndexError):
                    continue
                if entry_left is None and p[0] >= when_s:
                    entry_left = left
                bucket = int(left // WINDOW_STEP_S)
                if bucket == last_bucket:
                    continue
                last_bucket = bucket
                pts.append([round(left, 1), round(bid, 3), round(ask, 3)])
    # recorder can stop before the close (e.g. book empty at 99c) -> also "closed" 20 min after entry
    closed = bool(pts) and (pts[-1][0] <= 5 or datetime.now() - t0 > timedelta(minutes=20))
    body = json.dumps(dict(ticker=ticker, points=pts, entry_left=entry_left, closed=closed,
                           step=WINDOW_STEP_S), separators=(",", ":")).encode()
    if closed:                                   # finished windows never change -> cache
        with _win_lock:
            if len(_win_cache) >= 300:
                _win_cache.pop(next(iter(_win_cache)))
            _win_cache[ticker] = body
    return body


# ---------------------------------------------------------------- loaders
def load_strat() -> tuple[dict[str, list[dict]], dict[str, int], float | None]:
    rows = read_csv(HERE / "strat_trades.csv")
    by: dict[str, list[dict]] = {"FINAL_TREND": [], "SURGE_HOLD": []}
    for r in rows:
        pc = fnum(r["pnl_per_contract"]) if r.get("result") else None
        by.setdefault(r["strategy"], []).append(
            trade(r["strategy"], r["time_local"], r["ticker"], r["side"], fnum(r["fill"]), pc,
                  f"{int(r['seconds_left'])}s left" if r.get("seconds_left") else ""))
    misses: dict[str, int] = {}
    for s in read_csv(HERE / "strat_signals.csv"):
        if s.get("outcome") == "miss":
            misses[s["strategy"]] = misses.get(s["strategy"], 0) + 1
    beat = mtime(HERE / f"strat_ticks_{datetime.now():%Y-%m-%d}.csv")
    return by, misses, beat


class MomoResults:
    """Settlement lookups for momo paper signals, cached in momo_results.json."""

    def __init__(self):
        self.path = HERE / "momo_results.json"
        self.last_api = 0.0

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def refresh(self, tickers: list[str]) -> dict:
        cache = self.load()
        if time.time() - self.last_api < MOMO_API_EVERY_S:
            return cache
        self.last_api = time.time()
        todo = [t for t in dict.fromkeys(tickers) if cache.get(t) not in ("yes", "no")]
        if not todo:
            return cache
        api = Kalshi(None, None, PROD_HOST)
        for t in todo:
            try:
                res = api.get(f"/markets/{t}")["market"].get("result")
            except (SystemExit, Exception):  # Kalshi.get exits on HTTP errors
                continue
            if res in ("yes", "no"):
                cache[t] = res
        try:
            self.path.write_text(json.dumps(cache), encoding="utf-8")
        except OSError:
            pass
        return cache


def load_momo(results: MomoResults) -> tuple[list[dict], float | None]:
    path = HERE / "momo_signals.csv"
    rows = [r for r in read_csv(path) if r.get("action", "").startswith(("dry-run: would buy", "ordered"))]
    cache = results.refresh([r["ticker"] for r in rows])
    out = []
    for r in rows:
        e = min(fnum(r["ask"]) + MOMO_SLIP, 0.99)
        res = cache.get(r["ticker"])
        pc = ((1.0 if res == r["side"] else 0.0) - e - fee_pc(e)) if res in ("yes", "no") else None
        out.append(trade("MOMO", r["time_local"], r["ticker"], r["side"], e, pc,
                         f"{r.get('seconds_left', '')}s left" if r.get("seconds_left") else ""))
    return out, mtime(path)


def load_momo_live() -> tuple[list[dict], float | None, dict]:
    """Real-money momo orders (momo_live_trades.csv, P&L from Kalshi fills) + last balance."""
    out = []
    for r in read_csv(HERE / "momo_live_trades.csv"):
        n = fnum(r.get("filled"))
        if n <= 0:
            continue
        settled = r.get("pnl") not in (None, "")
        usd = fnum(r["pnl"]) if settled else None
        dd = fnum(r.get("dd_count"))
        base = n - dd if 0 < dd < n else n
        note = [f"{n:g} ct, ${fnum(r['cost']) + fnum(r['fees']):.2f} in"]
        if dd > 0:
            note.append(f"doubled down {dd:g} @ {fnum(r.get('dd_cost')) / dd * 100:.0f}c")
        sc = fnum(r.get("stop_count"))
        if sc > 0:
            note.append(f"stop-loss sold {sc:g} @ {fnum(r.get('stop_proceeds')) / sc * 100:.0f}c")
        if settled and r.get("bot_pnl") not in (None, "") and abs(fnum(r["bot_pnl"]) - usd) >= 0.005:
            note.append("adjusted to Kalshi fills (manual trade)")
        # per ENTRY contract (same as the paper double-down cards); dollars stay exact
        t = trade("MOMO_LIVE", r["time_local"], r["ticker"], r["side"],
                  (fnum(r["cost"]) - fnum(r.get("dd_cost"))) / base,
                  usd / base if settled else None, " · ".join(note))
        t["usd"] = usd
        out.append(t)
    state = {}
    try:
        state = json.loads((HERE / "momo_live_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return out, state.get("updated"), state


def load_momo_paper(tag: str, name: str, unit: float = 0) -> tuple[list[dict], float | None]:
    """Paper momo bots (kalshi_momo_bot.py --paper TAG): simulated fills in momo_TAG_trades.csv.
    P&L per contract is per ENTRY contract (a double-down add-on counts toward that trade's result).
    unit > 0: divide real dollars by this many contracts instead (bots that vary size, e.g. 10 trend / 3
    bounce), so the card's "@10 contracts" dollars equal what the paper bot actually made."""
    path = HERE / f"momo_{tag}_trades.csv"
    out = []
    for r in read_csv(path):
        n = fnum(r.get("filled"))
        if n <= 0:
            continue
        base = n - fnum(r.get("dd_count"))
        settled = r.get("pnl") not in (None, "")
        note = [f"{base:g} ct @ {(fnum(r['cost']) - fnum(r.get('dd_cost'))) / base * 100:.0f}c"]
        if fnum(r.get("dd_count")) > 0:
            note.append(f"doubled down {fnum(r['dd_count']):g} @ {fnum(r['dd_cost']) / fnum(r['dd_count']) * 100:.0f}c")
        t = trade(name, r["time_local"], r["ticker"], r["side"], (fnum(r["cost"]) - fnum(r.get("dd_cost"))) / base,
                  fnum(r["pnl"]) / (unit or base) if settled else None, " · ".join(note))
        out.append(t)
    sig = HERE / f"momo_{tag}_signals.csv"
    return out, max(filter(None, [mtime(path), mtime(sig)]), default=None)


def load_pmlol() -> tuple[list[dict], float | None, str]:
    """Polymarket LoL Game 4 paper bot (pm_lol_bot.py). One OPEN row per entry + a SETTLED row
    later; P&L per share (= per contract), fee included. Heartbeat = state file (saved every poll)."""
    rows = read_csv(HERE / "pmlol_trades.csv")
    settled = {r["slug"]: r for r in rows if r.get("status") == "SETTLED"}
    out = []
    for r in rows:
        if r.get("status") != "OPEN":
            continue
        sh = fnum(r.get("shares")) or 1.0
        s = settled.get(r["slug"])
        note = [f"{sh:.0f} sh @ {fnum(r['avg_price']) * 100:.1f}c", f"spread {fnum(r.get('spread')) * 100:.0f}c"]
        if s:
            note.append(s.get("result", ""))
        title = r.get("title", "").replace("LoL: ", "").split(" (BO5)")[0]
        out.append(trade("PM_LOL_G4", r["time"], title, f"{r['side']} G4", fnum(r["avg_price"]),
                         fnum(s["pnl"]) / sh if s else None, " · ".join(note)))
    pos = ""
    beat = mtime(HERE / "pmlol_state.json")
    try:
        st = json.loads((HERE / "pmlol_state.json").read_text(encoding="utf-8"))
        eq = st.get("cash", 0) + sum(p.get("cash_out", 0) for p in st.get("open", {}).values())
        if st.get("open"):  # page shows this as "OPEN: ..."
            pos = ", ".join(f"{p['team']} Game 4 x{p['shares']:.0f} (${p['cash_out']:.2f})"
                            for p in st["open"].values()) + f" · paper equity ${eq:,.2f}"
    except (OSError, ValueError):
        pass
    return out, beat, pos


def load_scalper(prefix: str, name: str) -> tuple[list[dict], float | None, str]:
    out = [trade(name, r["open_local"], r["ticker"], r["side"], fnum(r["entry"]), fnum(r["pnl_per_contract"]),
                 f"exit {fnum(r['exit']) * 100:.0f}c, {r.get('exit_reason', '')}")
           for r in read_csv(HERE / f"{prefix}_trades.csv")]
    ticks = HERE / f"{prefix}_ticks_{datetime.now():%Y-%m-%d}.csv"
    pos = ""
    last = tail_row(ticks)
    if last.get("position"):
        pos = f"{last['position']} ({last.get('note', '')})".strip()
    return out, mtime(ticks), pos


# ---------------------------------------------------------------- snapshot
BOTS = [  # key, label, unit, blurb, backtest, stale-after seconds (None = no 1 s heartbeat)
    # FINAL_TREND / SURGE_HOLD (kalbot-strat) retired 2026-11-14: paper 56 tr -2.8c, 102 tr -6.7c;
    # 93-day backtest +2.0c / +0.3c. Code + logs kept (load_strat still works if re-added).
    ("MOMO", "Momentum", "kalbot", "5-2 min left, underdog +5c over 3 min, ask 30-50c",
     "-2.8c/contract with realistic fills", None),
    ("MOMO_LIVE", "Momentum LIVE ($)", "kalbot", "REAL MONEY: same signals, real IOC orders, sized by % of cash; double down -10c since 11-16 10:27 (trend trades only since 11-16 evening)",
     "paper card above = same signals at ask+1c; compare the two", None),
    ("MOMO_DD10", "Momo double down -10c", "kalbot-paper@10",
     "v2.2 entry; buy the same again once if the ask drops 10c below entry (P&L per entry contract)",
     "93 days +2.7c/trade vs hold +2.6c; Jun-Aug -5.7c vs -2.5c", None),
    ("MOMO_DD5", "Momo double down -5c", "kalbot-paper@5",
     "v2.2 entry; buy the same again once if the ask drops 5c below entry (P&L per entry contract)",
     "93 days +3.0c/trade vs hold +2.6c; Jun-Aug -5.6c vs -2.5c", None),
    ("MOMO_DDT", "Momo trend sizing + DD (paper $155)", "kalbot-paper-trend",
     "v2.2 entry; 10 ct on trend trades (side within 3c of window open or above), 3 ct on bounce; "
     "double down -10c on trend trades only. Real paper dollars (= 3%/1% of ~$155)",
     "93 days +$514 at 10/3 ct (+$5.5/day), plan on half; Jun-Aug loses", None),
    ("PM_LOL_G4", "Polymarket LoL Game 4", "kalbot-pmlol",
     "LoL best-of-5 at 2-0: buy the cheaper Game 4 side (<50c); a 3-0 sweep settles 50/50. 3% of paper $1000",
     "+4.3c/share all series, ~+2.8c liquid (not proven); ~1/day in season, off-season Nov-Jan", 300),
]
MOMO_PAPER_TAGS = {"MOMO_DD10": "dd10", "MOMO_DD5": "dd5", "MOMO_DDT": "ddtrend"}
MOMO_PAPER_UNIT = {"MOMO_DDT": 10}


def daily(trades: list[dict], live: bool) -> list[dict]:
    """Settled trades grouped by local trade date, newest first, with a running total."""
    by: dict[str, dict] = {}
    for t in trades:
        if t["pc"] is None:
            continue
        d = by.setdefault(t["time"][:10], dict(date=t["time"][:10], n=0, wins=0, pc=0.0, usd=0.0))
        d["n"] += 1
        d["wins"] += t["pc"] > 0
        d["pc"] += t["pc"]
        d["usd"] += t.get("usd") or 0.0
    days = sorted(by.values(), key=lambda d: d["date"])
    run = 0.0
    for d in days:
        run += d["usd"] if live else d["pc"]
        d.update(pc=round(d["pc"], 4), usd=round(d["usd"], 2), cum=round(run, 4))
    return days[::-1]


def build_snapshot(momo_results: MomoResults) -> tuple[dict, dict]:
    today = datetime.now().strftime("%Y-%m-%d")
    momo, momo_beat = load_momo(momo_results)
    data = {
        "MOMO": (momo, momo_beat, "", None),
    }
    for key, tag in MOMO_PAPER_TAGS.items():
        rows, beat = load_momo_paper(tag, key, MOMO_PAPER_UNIT.get(key, 0))
        if rows or beat:
            data[key] = (rows, beat, "", None)
    pm_rows, pm_beat, pm_pos = load_pmlol()
    if pm_rows or pm_beat:
        data["PM_LOL_G4"] = (pm_rows, pm_beat, pm_pos, None)
    live, live_beat, live_state = load_momo_live()
    if live or live_state:
        data["MOMO_LIVE"] = (live, live_beat, "", None)
    units = {}
    bots, recent, detail = [], [], {}
    for key, label, unit, blurb, backtest, stale_s in BOTS:
        if key not in data:
            continue
        trades, beat, pos, miss = data[key]
        if unit not in units:
            units[unit] = service(unit)
        svc = units[unit]
        settled = [t["pc"] for t in trades if t["pc"] is not None]
        today_pcs = [t["pc"] for t in trades if t["pc"] is not None and t["time"].startswith(today)]
        if svc["state"] == "active":
            health = "ok" if stale_s is None or (beat and time.time() - beat < stale_s) else "stale"
        elif svc["state"] == "n/a":
            health = "ok" if beat and time.time() - beat < (stale_s or 900) else "unknown"
        else:
            health = "down"
        bots.append(dict(
            key=key, label=label, unit=unit, blurb=blurb, backtest=backtest,
            group="live" if key == "MOMO_LIVE" else "paper",
            state=svc["state"], since=svc["since"], beat=beat, health=health,
            heartbeat_kind="last signal" if stale_s is None else "last quote",
            today=summarize(today_pcs), all=summarize(settled),
            pending=sum(1 for t in trades if t["pc"] is None), missed=miss, position=pos,
            spark=spark(settled)))
        if key == "MOMO_LIVE":  # real dollars, not per-contract
            usd = [t["usd"] for t in trades if t.get("usd") is not None]
            usd_today = [t["usd"] for t in trades if t.get("usd") is not None and t["time"].startswith(today)]
            bots[-1].update(live=True, usd_today=sum(usd_today), usd_today_n=len(usd_today), usd_all=sum(usd),
                            spark=spark(usd), balance=live_state.get("balance"),
                            risk_pct=live_state.get("risk_pct"), heartbeat_kind="balance read",
                            total=live_state.get("total"), shard=live_state.get("exchange_index"))
        recent.extend(trades)
        detail[key] = (trades, daily(trades, key == "MOMO_LIVE"))
    recent.sort(key=lambda t: t["time"], reverse=True)
    return dict(generated=time.time(), generated_local=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                bots=bots, recent=recent[:40]), detail


class Snapshot:
    """Rebuilt in a background thread so page loads are instant."""

    def __init__(self):
        self.results = MomoResults()
        self.lock = threading.Lock()
        self.data, self.detail = build_snapshot(self.results)
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            time.sleep(REFRESH_S)
            try:
                d, det = build_snapshot(self.results)
            except Exception as e:  # never let the dashboard die on a bad CSV row
                print(f"[{datetime.now():%H:%M:%S}] snapshot error: {e!r}", flush=True)
                continue
            with self.lock:
                self.data, self.detail = d, det

    def json(self) -> bytes:
        with self.lock:
            return json.dumps(self.data).encode()

    def bot_json(self, key: str) -> bytes | None:
        """One bot's card + every day's result + its trades (newest first)."""
        with self.lock:
            card = next((b for b in self.data["bots"] if b["key"] == key), None)
            if card is None or key not in self.detail:
                return None
            trades, days = self.detail[key]
            return json.dumps(dict(generated=self.data["generated"], bot=card, days=days,
                                   trades=sorted(trades, key=lambda t: t["time"], reverse=True)[:500])).encode()


# ---------------------------------------------------------------- web
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f1115">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>KalBot</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--ink:#16181d;--mute:#6b7280;--line:#e5e7eb;--good:#0a8f5a;--bad:#d1343b;--warn:#c27a00;--chip:#eef0f3}
@media (prefers-color-scheme: dark){:root{--bg:#0f1115;--card:#181b21;--ink:#e8eaed;--mute:#9aa0aa;--line:#2a2e36;--good:#3ccf8e;--bad:#ff6b6b;--warn:#f0b33c;--chip:#232730}}
*{box-sizing:border-box}
html,body{overflow-x:hidden}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;-webkit-text-size-adjust:100%}
header{position:sticky;top:0;z-index:2;background:var(--bg);padding:12px 16px 8px;padding-top:max(12px,env(safe-area-inset-top));border-bottom:1px solid var(--line)}
.top{display:flex;align-items:center;justify-content:space-between;gap:8px;max-width:720px;margin:0 auto}
h1{font-size:20px;margin:0;letter-spacing:-.01em}
.sub{color:var(--mute);font-size:12px;margin-top:2px}
.seg{display:inline-flex;background:var(--chip);border-radius:9px;padding:2px}
.seg button{border:0;background:none;color:var(--mute);font:inherit;font-size:13px;padding:5px 8px;white-space:nowrap;border-radius:7px;cursor:pointer}
.seg button.on{background:var(--card);color:var(--ink);box-shadow:0 1px 2px rgba(0,0,0,.15)}
.tabs{display:flex;max-width:720px;margin:10px auto 0}
.tabs.seg button{flex:1;font-size:14px;padding:7px 8px;font-weight:600}
.back{border:0;background:none;color:var(--ink);font:inherit;font-size:15px;font-weight:600;padding:4px 0;cursor:pointer}
main{padding:12px 16px 32px;max-width:720px;margin:0 auto}
.total{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px;margin-bottom:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 12px;min-width:0}
.tile .k{color:var(--mute);font-size:12px}
.tile .v{font-size:20px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:650;font-variant-numeric:tabular-nums}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px;margin-bottom:12px}
.card.click{cursor:pointer}
.card.click:active{opacity:.85}
.hd{display:flex;align-items:center;gap:8px}
.dot{width:10px;height:10px;border-radius:50%;flex:none}
.ok{background:var(--good)}.stale{background:var(--warn)}.down{background:var(--bad)}.unknown{background:var(--mute)}
.name{font-weight:650;font-size:16px}
.state{margin-left:auto;min-width:0;color:var(--mute);font-size:12px;text-align:right}
.blurb{color:var(--mute);font-size:12px;margin:2px 0 8px}
.row{display:flex;align-items:flex-end;justify-content:space-between;gap:10px}
.big{font-size:26px;font-weight:700;font-variant-numeric:tabular-nums;line-height:1.1}
.lbl{color:var(--mute);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
svg.sp{width:120px;height:40px;flex:none;max-width:40%}
.row>div{min-width:0}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:4px;margin-top:10px;font-variant-numeric:tabular-nums}
.stats div{background:var(--chip);border-radius:8px;padding:6px 4px;text-align:center}
.stats b{display:block;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stats span{color:var(--mute);font-size:10px;text-transform:uppercase}
.foot{color:var(--mute);font-size:12px;margin-top:8px}
.pos{color:var(--warn);font-weight:600}
.more{color:var(--mute);font-size:12px;margin-top:8px;text-align:right}
.good{color:var(--good)}.bad{color:var(--bad)}
h2{font-size:15px;margin:20px 0 8px}
.tr{display:grid;grid-template-columns:1fr auto;gap:2px 8px;padding:8px 0;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
.tr .a{font-weight:600;font-size:14px}.tr .b{color:var(--mute);font-size:12px}
.tr .p{text-align:right;font-weight:650}
.note{color:var(--mute);font-size:12px;margin-top:16px}
.err{background:var(--bad);color:#fff;padding:8px 12px;border-radius:10px;margin-bottom:12px;display:none}
svg.bars{width:100%;height:150px;display:block}
.days{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:14px}
.days th{color:var(--mute);font-size:11px;font-weight:500;text-transform:uppercase;text-align:right;padding:4px 4px;border-bottom:1px solid var(--line)}
.days td{text-align:right;padding:8px 4px;border-bottom:1px solid var(--line);white-space:nowrap}
.days th:first-child,.days td:first-child{text-align:left}
.days td.pl{font-weight:650}
.days small{color:var(--mute)}
[hidden]{display:none!important}
.tr.chart{cursor:pointer}
@media (hover:hover){.tr.chart:hover{background:var(--chip)}}
.pop{position:fixed;z-index:5;width:min(380px,calc(100vw - 32px));background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 12px;box-shadow:0 8px 24px rgba(0,0,0,.25)}
.pop .ph{font-weight:650;font-size:14px;font-variant-numeric:tabular-nums}
.pop svg{width:100%;height:auto;display:block;margin-top:6px}
.pop .foot{margin-top:4px}
</style>
</head>
<body>
<header>
  <div class="top">
    <div id="ttl"><h1>KalBot</h1><div class="sub" id="upd">loading...</div></div>
    <div class="seg" id="seg"><button data-c="10" class="on">10 ct</button><button data-c="60">60 ct</button><button data-c="1">per ct</button></div>
  </div>
  <div class="tabs seg" id="tabs"><button data-t="live">Live (real $)</button><button data-t="paper">Paper</button></div>
</header>
<main id="list">
  <div class="err" id="err"></div>
  <div class="total">
    <div class="tile"><div class="k" id="ttk">Today</div><div class="v" id="tt">-</div></div>
    <div class="tile"><div class="k" id="tak">All-time</div><div class="v" id="ta">-</div></div>
  </div>
  <div id="bots"></div>
  <h2>Recent trades</h2>
  <div id="recent"></div>
  <p class="note" id="lnote"></p>
</main>
<main id="detail" hidden>
  <div class="err" id="derr"></div>
  <div id="dcard"></div>
  <div class="total" id="dtiles"></div>
  <h2>Profit per day</h2>
  <div class="card"><div id="dchart"></div><div class="foot" id="dchartnote"></div></div>
  <table class="days" id="dtable"></table>
  <h2>All trades</h2>
  <div id="dtrades"></div>
  <p class="note" id="dnote"></p>
</main>
<script>
let C = +(lsGet("kb_c") || 10), D = null, B = null, lastOk = 0, TAB = lsGet("kb_tab") || "", FROM_LIST = false;
const $ = id => document.getElementById(id);
function lsGet(k){ try{return localStorage.getItem(k)}catch(e){return null} }
function lsSet(k,v){ try{localStorage.setItem(k,v)}catch(e){} }
function el(tag, cls, txt){const e=document.createElement(tag); if(cls) e.className=cls; if(txt!=null) e.textContent=txt; return e;}
function money(pc){ if(C===1) return (pc*100>=0?"+":"")+(pc*100).toFixed(1)+"c"; const v=pc*C; return (v<0?"-$":"+$")+Math.abs(v).toFixed(2); }
function usd(v){ return (v<0?"-$":"+$")+Math.abs(v).toFixed(2); }
function cls(v){ return v>0?"good":v<0?"bad":""; }
function ago(ts){ if(!ts) return "never"; const s=Date.now()/1000-ts; return s<90?Math.round(s)+"s ago":s<5400?Math.round(s/60)+"m ago":s<172800?(s/3600).toFixed(1)+"h ago":Math.round(s/86400)+"d ago"; }
function up(ts){ if(!ts) return ""; const s=Date.now()/1000-ts; return s<3600?Math.round(s/60)+"m":s<172800?(s/3600).toFixed(1)+"h":Math.round(s/86400)+"d"; }
const WD=["Sun","Mon","Tue","Wed","Thu","Fri","Sat"];
function dayName(d){ const x=new Date(d+"T12:00:00"); return WD[x.getDay()]+" "+d.slice(5); }
function route(){ const h=location.hash.slice(1); if(h.startsWith("bot/")) return {bot:decodeURIComponent(h.slice(4))}; if(h==="live"||h==="paper") return {tab:h}; return {}; }
function sparkSvg(pts){
  const NS="http://www.w3.org/2000/svg", w=130, h=40, s=document.createElementNS(NS,"svg");
  s.setAttribute("viewBox",`0 0 ${w} ${h}`); s.setAttribute("class","sp");
  if(pts.length<2) return s;
  const lo=Math.min(0,...pts), hi=Math.max(0,...pts), r=(hi-lo)||1, x=i=>i*(w-2)/(pts.length-1)+1, y=v=>h-2-(v-lo)/r*(h-4);
  const z=document.createElementNS(NS,"line"); z.setAttribute("x1",0); z.setAttribute("x2",w); z.setAttribute("y1",y(0)); z.setAttribute("y2",y(0));
  z.setAttribute("stroke","currentColor"); z.setAttribute("opacity",".2"); z.setAttribute("stroke-dasharray","2 3"); s.appendChild(z);
  const p=document.createElementNS(NS,"polyline"); p.setAttribute("points",pts.map((v,i)=>x(i).toFixed(1)+","+y(v).toFixed(1)).join(" "));
  p.setAttribute("fill","none"); p.setAttribute("stroke-width","2"); p.setAttribute("stroke-linejoin","round");
  p.setAttribute("stroke", pts[pts.length-1]>=0?"var(--good)":"var(--bad)"); s.appendChild(p); return s;
}
function stat(v,l,c){const d=el("div"); d.appendChild(el("b",c||null,v)); d.appendChild(el("span",null,l)); return d;}
function tile(k,v,c){const t=el("div","tile"); t.appendChild(el("div","k",k)); t.appendChild(el("div","v "+(c||""),v)); return t;}

/* ---------- one bot card (used on the list and at the top of the detail page) */
function card(b, clickable){
  const c=el("div","card"+(clickable?" click":"")), hd=el("div","hd");
  hd.appendChild(el("span","dot "+b.health)); hd.appendChild(el("span","name",b.label));
  const st = b.health==="down" ? (b.state||"stopped").toUpperCase() : b.health==="stale" ? "NO QUOTES "+ago(b.beat) : (b.state==="active"?"running "+up(b.since):b.state);
  const sd=el("span","state"); sd.appendChild(el("div",null,st)); sd.appendChild(el("div",null,b.unit)); hd.appendChild(sd);
  c.appendChild(hd); c.appendChild(el("div","blurb",b.blurb));
  const row=el("div","row"), l=el("div");
  l.appendChild(el("div","lbl","today"));
  const t=b.live? b.usd_today : (b.today.n? b.today.total : 0);
  l.appendChild(el("div","big "+cls(t), b.today.n?(b.live?usd(t):money(t)):"-"));
  l.appendChild(el("div","foot", b.today.n ? `${b.today.n} trades · win ${Math.round(b.today.win*100)}%` : "no settled trades today"));
  if(b.live && b.balance!=null){
    const tot = b.total!=null && Math.abs(b.total-b.balance)>0.005 ? ` (total $${b.total.toFixed(2)})` : "";
    l.appendChild(el("div","foot",`tradable cash $${b.balance.toFixed(2)}${tot} · ${b.risk_pct||0}% per trade`));
    if(b.total!=null && b.balance<5 && b.total>=5) l.appendChild(el("div","pos",`Move cash to exchange #${b.shard??2}: kalshi.com/account/exchange-indexes`));
  }
  row.appendChild(l); row.appendChild(sparkSvg(b.spark)); c.appendChild(row);
  const a=b.all, s=el("div","stats");
  s.appendChild(stat(a.n||0,"trades"));
  s.appendChild(stat(a.n?Math.round(a.win*100)+"%":"-","win"));
  s.appendChild(stat(a.n?(a.ev*100>=0?"+":"")+(a.ev*100).toFixed(1)+"c":"-","EV/ct"));
  const tv=b.live? b.usd_all : (a.total||0);
  s.appendChild(stat(a.n?(b.live?usd(tv):money(tv)):"-","all-time",cls(tv)));
  c.appendChild(s);
  const f=el("div","foot"), bits=[];
  if(a.n) bits.push(`noise +/-${(a.ci*100).toFixed(1)}c`);
  if(b.pending) bits.push(`${b.pending} pending`);
  if(b.missed!=null) bits.push(`${b.missed} missed`);
  bits.push(`${b.heartbeat_kind} ${ago(b.beat)}`);
  f.textContent=bits.join(" · ");
  if(b.position){ f.appendChild(el("br")); f.appendChild(el("span","pos","OPEN: "+b.position)); }
  c.appendChild(f); c.appendChild(el("div","foot","Backtest: "+b.backtest));
  if(clickable){ c.appendChild(el("div","more","Daily results & all trades ›")); c.onclick=()=>{ FROM_LIST=true; location.hash="bot/"+encodeURIComponent(b.key); }; }
  return c;
}
function tradeRow(t, showBot){
  const r=el("div","tr");
  r.appendChild(el("div","a",`${showBot?t.bot.replace("_"," ")+" · ":""}${t.side.toUpperCase()} @ ${Math.round(t.entry*100)}c`));
  r.appendChild(el("div","p "+(t.pc==null?"":cls(t.pc)), t.pc==null?"pending":(t.usd!=null?usd(t.usd):money(t.pc))));
  r.appendChild(el("div","b",`${t.time.slice(5,16)} · ${t.ticker.replace("KXBTC15M-","")}${t.note?" · "+t.note:""}`));
  r.appendChild(el("div","b",t.pc==null?"":(t.pc>0?"win":"loss")));
  if(/^KXBTC15M-/.test(t.ticker||"")){ r.classList.add("chart"); r._t=t; }
  return r;
}

/* ---------- price-path popover: hover a trade (PC) or tap it (phone) */
const POP=el("div","pop"); POP.hidden=true; document.body.appendChild(POP);
const WIN=new Map(), HOVER=matchMedia("(hover:hover)").matches;
let popKey=null;
function tkey(t){ return t.ticker+"|"+t.time; }
function hidePop(){ POP.hidden=true; popKey=null; }
function placePop(r){
  const rc=r.getBoundingClientRect(), h=POP.offsetHeight, w=POP.offsetWidth;
  const below=rc.bottom+6+h<=innerHeight-8 || rc.top-6-h<8;
  POP.style.top=Math.max(8,below?rc.bottom+6:rc.top-6-h)+"px";
  POP.style.left=Math.max(16,Math.min(innerWidth-w-16,rc.left))+"px";
}
function winChart(d,t){
  const NS="http://www.w3.org/2000/svg", w=360, h=170, L=30, R=8, T=8, Bm=20, s=document.createElementNS(NS,"svg");
  s.setAttribute("viewBox",`0 0 ${w} ${h}`);
  const no=t.side==="no", pts=d.points.map(p=>{ const b=no?1-p[2]:p[1], a=no?1-p[1]:p[2]; return [p[0],b,a]; });
  const x=l=>L+(900-Math.min(900,Math.max(0,l)))/900*(w-L-R), y=v=>T+(1-v)*(h-T-Bm);
  const mk=(tag,at)=>{ const e=document.createElementNS(NS,tag); for(const k in at) e.setAttribute(k,at[k]); s.appendChild(e); return e; };
  const txt=(xx,yy,str,anc)=>{ const e=mk("text",{x:xx,y:yy,"font-size":10,fill:"var(--mute)","text-anchor":anc||"middle"}); e.textContent=str; };
  [0,.25,.5,.75,1].forEach(v=>{ mk("line",{x1:L,x2:w-R,y1:y(v),y2:y(v),stroke:"currentColor",opacity:v===.5?.25:.1}); txt(L-4,y(v)+3,Math.round(v*100)+"c","end"); });
  [900,600,300,0].forEach(l=>txt(x(l),h-5,l?(l/60)+"m left":"close",l===900?"start":l===0?"end":"middle"));
  const col=t.pc==null?"var(--ink)":t.pc>0?"var(--good)":"var(--bad)";
  if(pts.length>1){
    const band=pts.map(p=>x(p[0]).toFixed(1)+","+y(p[2]).toFixed(1)).concat(pts.slice().reverse().map(p=>x(p[0]).toFixed(1)+","+y(p[1]).toFixed(1)));
    mk("polygon",{points:band.join(" "),fill:col,opacity:.18});
    mk("polyline",{points:pts.map(p=>x(p[0]).toFixed(1)+","+y((p[1]+p[2])/2).toFixed(1)).join(" "),fill:"none",stroke:col,"stroke-width":1.6,"stroke-linejoin":"round"});
  }
  mk("line",{x1:L,x2:w-R,y1:y(t.entry),y2:y(t.entry),stroke:"var(--warn)","stroke-dasharray":"3 3",opacity:.8});
  if(d.entry_left!=null){
    mk("line",{x1:x(d.entry_left),x2:x(d.entry_left),y1:T,y2:h-Bm,stroke:"var(--warn)","stroke-dasharray":"3 3",opacity:.5});
    mk("circle",{cx:x(d.entry_left),cy:y(t.entry),r:4,fill:"var(--warn)",stroke:"var(--card)","stroke-width":1.5});
  }
  return s;
}
function fillPop(t,d){
  POP.replaceChildren();
  const res=t.pc==null?"pending":(t.usd!=null?usd(t.usd):money(t.pc));
  POP.appendChild(el("div","ph",`${t.side.toUpperCase()} @ ${Math.round(t.entry*100)}c · ${t.time.slice(11,16)} · ${res}`));
  POP.appendChild(el("div","foot",t.ticker.replace("KXBTC15M-","")));
  if(d==="load"){ POP.appendChild(el("div","foot","loading price path...")); return; }
  if(!d || !d.points || d.points.length<2){ POP.appendChild(el("div","foot",d===null?"Couldn't load the price path.":"No price recording for this window (kalbot-strat records it; it wasn't running then).")); return; }
  POP.appendChild(winChart(d,t));
  POP.appendChild(el("div","foot",`Price of ${t.side.toUpperCase()}: line = mid, band = bid to ask. Orange dot/dashes = your entry.${d.closed?"":" Window still open."}`));
}
async function showPop(r){
  const t=r._t, k=tkey(t);
  if(popKey===k && !POP.hidden) return;
  popKey=k; POP.hidden=false;
  const have=WIN.get(t.ticker);
  fillPop(t,have||"load"); placePop(r);
  if(have) return;
  let d=null;
  try{ d=await getJson("api/window?ticker="+encodeURIComponent(t.ticker)+"&t="+encodeURIComponent(t.time)); if(d.closed) WIN.set(t.ticker,d); }catch(e){}
  if(popKey!==k) return;
  fillPop(t,d); if(r.isConnected) placePop(r);
}
if(HOVER) document.addEventListener("mouseover",e=>{
  const r=e.target.closest(".tr.chart");
  if(r && r._t) showPop(r); else if(!e.target.closest(".pop")) hidePop();
});
document.addEventListener("click",e=>{
  const r=e.target.closest(".tr.chart");
  if(r && r._t){ if(!HOVER && popKey===tkey(r._t) && !POP.hidden) hidePop(); else showPop(r); }
  else if(!e.target.closest(".pop")) hidePop();
});
addEventListener("scroll",hidePop,{passive:true});
addEventListener("hashchange",hidePop);

/* ---------- list page with Live / Paper tabs */
function curTab(){
  if(TAB==="live"||TAB==="paper") return TAB;
  return D && D.bots.some(b=>b.group==="live") ? "live" : "paper";
}
function renderList(){
  if(!D) return;
  const tab=curTab(), live=tab==="live";
  document.querySelectorAll("#tabs button").forEach(x=>x.classList.toggle("on",x.dataset.t===tab));
  $("seg").hidden = live;
  $("upd").textContent = "updated "+ago(D.generated)+" · server "+D.generated_local.slice(11,16);
  const bots=D.bots.filter(b=>b.group===tab);
  let tt=0, ta=0;
  bots.forEach(b=>{ tt+= live? (b.usd_today||0) : (b.today.total||0); ta+= live? (b.usd_all||0) : (b.all.total||0); });
  const f=live?usd:money;
  $("ttk").textContent= live? "Today, real money" : "Today, paper bots";
  $("tak").textContent= live? "All-time, real money" : "All-time, paper bots";
  $("tt").textContent=f(tt); $("tt").className="v "+cls(tt);
  $("ta").textContent=f(ta); $("ta").className="v "+cls(ta);
  const box=$("bots"); box.replaceChildren();
  if(!bots.length) box.appendChild(el("div","foot", live? "No real-money bot running." : "No paper bots."));
  bots.forEach(b=>box.appendChild(card(b,true)));
  const keys=new Set(bots.map(b=>b.key)), rc=$("recent"); rc.replaceChildren();
  const rec=D.recent.filter(t=>keys.has(t.bot)).slice(0,25);
  if(!rec.length) rc.appendChild(el("div","foot","No trades yet."));
  rec.forEach(t=>rc.appendChild(tradeRow(t,true)));
  $("lnote").textContent = live
    ? "Real dollars from Kalshi's own fills (trades you placed by hand on the same market are included). Tap the card for every day's result. \"Today\" resets at midnight Central."
    : "Paper = no real orders; P&L shown at the contract size picked above. EV = average profit per contract after fees; the +/- range is 95% noise. While +/- is wider than EV, the result means nothing yet. Judge each bot at ~300 trades and plan on about half the backtest edge. Tap a card for every day's result.";
}

/* ---------- detail page for one bot */
function barChart(days, live){
  const NS="http://www.w3.org/2000/svg", w=340, h=150, top=14, bot=20;
  const pts=days.slice(0,30).reverse(), s=document.createElementNS(NS,"svg");
  s.setAttribute("viewBox",`0 0 ${w} ${h}`); s.setAttribute("class","bars");
  const val=d=>live? d.usd : d.pc*(C===1?100:C);
  const vs=pts.map(val), hi=Math.max(0,...vs), lo=Math.min(0,...vs), r=(hi-lo)||1;
  const y=v=>top+(hi-v)/r*(h-top-bot), bw=Math.min((w-8)/Math.max(pts.length,1),44), x0=(w-bw*pts.length)/2;
  const line=(x1,y1,x2,y2,op)=>{const z=document.createElementNS(NS,"line"); z.setAttribute("x1",x1); z.setAttribute("x2",x2); z.setAttribute("y1",y1); z.setAttribute("y2",y2); z.setAttribute("stroke","currentColor"); z.setAttribute("opacity",op); s.appendChild(z);};
  line(0,y(0),w,y(0),".35");
  const txt=(x,yy,t,anchor)=>{const e=document.createElementNS(NS,"text"); e.setAttribute("x",x); e.setAttribute("y",yy); e.setAttribute("font-size","10"); e.setAttribute("fill","var(--mute)"); e.setAttribute("text-anchor",anchor||"middle"); e.textContent=t; s.appendChild(e);};
  pts.forEach((d,i)=>{
    const v=vs[i], x=x0+i*bw+bw*0.15, bh=Math.max(Math.abs(y(v)-y(0)),1);
    const rc=document.createElementNS(NS,"rect");
    rc.setAttribute("x",x.toFixed(1)); rc.setAttribute("width",(bw*0.7).toFixed(1));
    rc.setAttribute("y",(v>=0?y(0)-bh:y(0)).toFixed(1)); rc.setAttribute("height",bh.toFixed(1)); rc.setAttribute("rx","2");
    rc.setAttribute("fill", v>=0?"var(--good)":"var(--bad)");
    const tl=document.createElementNS(NS,"title"); tl.textContent=`${d.date}: ${live?usd(d.usd):money(d.pc)} (${d.n} trades)`; rc.appendChild(tl);
    s.appendChild(rc);
    if(pts.length<=10 || i===0 || i===pts.length-1 || i%Math.ceil(pts.length/6)===0) txt(x+bw*0.35,h-6,d.date.slice(5));
  });
  return s;
}
function renderDetail(){
  if(!B) return;
  const b=B.bot, live=!!b.live, f=live?usd:money;
  $("seg").hidden = live;
  $("upd").textContent = "updated "+ago(B.generated);
  $("dcard").replaceChildren(card(b,false));
  const days=B.days, t=$("dtiles"); t.replaceChildren();
  const green=days.filter(d=>(live?d.usd:d.pc)>0).length;
  const best=days.length? days.reduce((a,d)=>(live?d.usd:d.pc)>(live?a.usd:a.pc)?d:a) : null;
  const worst=days.length? days.reduce((a,d)=>(live?d.usd:d.pc)<(live?a.usd:a.pc)?d:a) : null;
  const avg=days.length? days.reduce((s,d)=>s+(live?d.usd:d.pc),0)/days.length : 0;
  t.appendChild(tile("Winning days", days.length? `${green} of ${days.length}` : "-"));
  t.appendChild(tile("Average day", days.length? f(avg) : "-", cls(avg)));
  t.appendChild(tile("Best day", best? `${f(live?best.usd:best.pc)} · ${best.date.slice(5)}` : "-", "good"));
  t.appendChild(tile("Worst day", worst? `${f(live?worst.usd:worst.pc)} · ${worst.date.slice(5)}` : "-", "bad"));
  const ch=$("dchart"); ch.replaceChildren();
  if(days.length) ch.appendChild(barChart(days, live)); else ch.appendChild(el("div","foot","No settled trades yet."));
  $("dchartnote").textContent = days.length ? `Green = profit, red = loss, one bar per day (last ${Math.min(days.length,30)} days)${live?", real dollars":", at "+(C===1?"1 contract (cents)":C+" contracts")}.` : "";
  const tb=$("dtable"); tb.replaceChildren();
  const hr=el("tr"); ["Day","Trades","Win","P&L","Running"].forEach(h=>hr.appendChild(el("th",null,h))); tb.appendChild(hr);
  days.forEach(d=>{
    const r=el("tr"), v=live?d.usd:d.pc;
    r.appendChild(el("td",null,dayName(d.date)));
    r.appendChild(el("td",null,d.n));
    r.appendChild(el("td",null,Math.round(d.wins/d.n*100)+"%"));
    r.appendChild(el("td","pl "+cls(v),f(v)));
    r.appendChild(el("td",cls(d.cum),live?usd(d.cum):money(d.cum)));
    tb.appendChild(r);
  });
  const tr=$("dtrades"); tr.replaceChildren();
  if(!B.trades.length) tr.appendChild(el("div","foot","No trades yet."));
  B.trades.forEach(x=>tr.appendChild(tradeRow(x,false)));
  $("dnote").textContent = live
    ? "Real dollars from Kalshi's fills. Days are Central time, by when the trade was opened. Pending trades (not settled yet) aren't in the daily totals."
    : "Paper results. Days are Central time, by when the trade was opened. Pending trades aren't in the daily totals. A few days is mostly noise: judge at ~300 trades.";
}

/* ---------- data + routing */
async function getJson(u){ const r=await fetch(u,{cache:"no-store"}); if(!r.ok) throw new Error("HTTP "+r.status); return r.json(); }
async function load(){
  const rt=route(), errBox=rt.bot?$("derr"):$("err");
  try{
    if(rt.bot){ B=await getJson("api/bot?key="+encodeURIComponent(rt.bot)); }
    else { D=await getJson("api/status"); }
    lastOk=Date.now(); errBox.style.display="none"; render();
  }catch(e){
    errBox.textContent="Can't reach the dashboard ("+e.message+"). Last good data "+(lastOk?ago(lastOk/1000):"never")+".";
    errBox.style.display="block";
  }
}
function render(){
  const rt=route(), det=!!rt.bot;
  $("list").hidden=det; $("detail").hidden=!det; $("tabs").hidden=det;
  if(det){
    const t=$("ttl"); if(!t.querySelector(".back")){ t.replaceChildren(); const bk=el("button","back","‹ All bots"); bk.onclick=()=>{ if(FROM_LIST) history.back(); else location.hash=curTab(); }; t.appendChild(bk); t.appendChild(el("div","sub",null)).id="upd"; }
    if(B && B.bot.key===rt.bot) renderDetail();
  } else {
    const t=$("ttl"); if(t.querySelector(".back")){ t.replaceChildren(el("h1",null,"KalBot")); t.appendChild(el("div","sub",null)).id="upd"; }
    renderList();
  }
}
function go(){
  const rt=route();
  if(rt.tab){ TAB=rt.tab; lsSet("kb_tab",TAB); }
  if(rt.bot && (!B || B.bot.key!==rt.bot)) B=null;
  if(!rt.bot) FROM_LIST=false;
  window.scrollTo(0,0); render(); load();
}
document.querySelectorAll("#tabs button").forEach(b=>{ b.onclick=()=>{ location.hash=b.dataset.t; }; });
document.querySelectorAll("#seg button").forEach(b=>{
  b.classList.toggle("on", +b.dataset.c===C);
  b.onclick=()=>{C=+b.dataset.c; lsSet("kb_c",C); document.querySelectorAll("#seg button").forEach(x=>x.classList.toggle("on",x===b)); render();};
});
window.addEventListener("hashchange", go);
go(); setInterval(load, 15000); setInterval(render, 5000);
document.addEventListener("visibilitychange",()=>{ if(!document.hidden) load(); });
</script>
</body>
</html>
"""


def make_handler(snap: Snapshot, password: str | None):
    expected = None
    if password:
        expected = password.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "kalbot-web"

        def log_message(self, format, *args):  # noqa: A002 — quiet; only auth failures are logged
            pass

        def authed(self) -> bool:
            if expected is None:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    _, _, pw = base64.b64decode(h[6:]).decode("utf-8", "replace").partition(":")
                    if hmac.compare_digest(pw.encode(), expected):
                        return True
                except ValueError:
                    pass
            time.sleep(1)  # slow down password guessing
            print(f"[{datetime.now():%H:%M:%S}] auth failed from {self.client_address[0]}", flush=True)
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="KalBot"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def send(self, body: bytes, ctype: str):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.authed():
                return
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self.send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/status":
                self.send(snap.json(), "application/json")
            elif path == "/api/bot":
                key = self.path.partition("?")[2].partition("key=")[2].split("&")[0]
                body = snap.bot_json(key)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send(body, "application/json")
            elif path == "/api/window":
                q = urllib.parse.parse_qs(self.path.partition("?")[2])
                body = window_json(q.get("ticker", [""])[0], q.get("t", [""])[0])
                if body is None:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send(body, "application/json")
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bind", default="0.0.0.0", help="address to listen on (default 0.0.0.0 = all)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--no-auth", action="store_true", help="no password (only allowed with --bind 127.0.0.1)")
    a = ap.parse_args()

    password = os.environ.get("KALBOT_WEB_PASSWORD")
    pw_file = HERE / "web_password.txt"
    if not password and pw_file.exists():
        password = pw_file.read_text(encoding="utf-8").strip()
    if a.no_auth:
        if a.bind not in ("127.0.0.1", "localhost"):
            raise SystemExit("--no-auth is only allowed with --bind 127.0.0.1")
        password = None
    elif not password or len(password) < 8:
        raise SystemExit("Set a password (8+ characters) in web_password.txt or KALBOT_WEB_PASSWORD.")

    snap = Snapshot()
    srv = ThreadingHTTPServer((a.bind, a.port), make_handler(snap, password))
    srv.daemon_threads = True
    print(f"[{datetime.now():%H:%M:%S}] kalbot_web serving on http://{a.bind}:{a.port}/ "
          f"({'password on' if password else 'NO password'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
