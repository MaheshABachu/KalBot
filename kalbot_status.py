#!/usr/bin/env python3
"""
kalbot_status.py — One-screen status of all three bots (momo, accel, velocity).

  python3 kalbot_status.py            # print once
  python3 kalbot_status.py --watch    # refresh every 10 s (Ctrl+C to quit)

Shows, per bot: service running?, last heartbeat, open position, today's and
all-time paper results (trades, win rate, EV/contract, P&L at 10 and 60
contracts). Momo results are looked up from Kalshi's public API (cached in
momo_results.json, same cache as momo_score.py). Read-only: never trades.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from kalshi_trade import Kalshi, fnum

HERE = Path(__file__).resolve().parent
PROD_HOST = "https://api.elections.kalshi.com"
SLIP = 0.01  # momo paper entry = ask + 1c, same as momo_score.py


def fee_pc(p: float, size: int = 100) -> float:
    return math.ceil(round(0.07 * size * p * (1 - p) * 100, 9)) / 100 / size


def service_state(unit: str) -> str:
    if not shutil.which("systemctl"):
        return "n/a"
    r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def ago(ts: float | None) -> str:
    if ts is None:
        return "never"
    s = time.time() - ts
    return f"{s:.0f}s ago" if s < 120 else f"{s/60:.0f}m ago" if s < 7200 else f"{s/3600:.1f}h ago"


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def summarize(pcs: list[float]) -> dict:
    n = len(pcs)
    if not n:
        return dict(n=0)
    ev = sum(pcs) / n
    sd = (sum((x - ev) ** 2 for x in pcs) / n) ** 0.5
    return dict(n=n, win=sum(x > 0 for x in pcs) / n, ev=ev, ci=1.96 * sd / math.sqrt(n), total=sum(pcs))


# ---------------------------------------------------------------- momo
def momo_stats(refresh: bool) -> tuple[dict, dict, int, float | None]:
    sig_path = HERE / "momo_signals.csv"
    rows = [r for r in read_csv(sig_path) if r.get("action", "").startswith(("dry-run: would buy", "ordered"))]
    cache_path = HERE / "momo_results.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    if refresh:
        api = Kalshi(None, None, PROD_HOST)
        for r in rows:
            if cache.get(r["ticker"]) in ("yes", "no"):
                continue
            try:
                res = api.get(f"/markets/{r['ticker']}")["market"].get("result")
            except SystemExit:
                continue
            if res in ("yes", "no"):
                cache[r["ticker"]] = res
        cache_path.write_text(json.dumps(cache))
    day = datetime.now().strftime("%Y-%m-%d")
    all_pcs, today_pcs, pending = [], [], 0
    for r in rows:
        res = cache.get(r["ticker"])
        if res not in ("yes", "no"):
            pending += 1
            continue
        e = min(fnum(r["ask"]) + SLIP, 0.99)
        pc = (1.0 if res == r["side"] else 0.0) - e - fee_pc(e)
        all_pcs.append(pc)
        if r["time_local"].startswith(day):
            today_pcs.append(pc)
    last = sig_path.stat().st_mtime if sig_path.exists() else None
    return summarize(today_pcs), summarize(all_pcs), pending, last


# ---------------------------------------------------------------- accel / velocity
def scalper_stats(prefix: str) -> tuple[dict, dict, str, float | None]:
    rows = read_csv(HERE / f"{prefix}_trades.csv")
    day = datetime.now().strftime("%Y-%m-%d")
    all_pcs = [fnum(r["pnl_per_contract"]) for r in rows]
    today_pcs = [fnum(r["pnl_per_contract"]) for r in rows if r["open_local"].startswith(day)]
    ticks = HERE / f"{prefix}_ticks_{day}.csv"
    last, pos = None, ""
    if ticks.exists():
        last = ticks.stat().st_mtime
        with ticks.open("rb") as fh:  # read just the tail
            fh.seek(max(0, ticks.stat().st_size - 4000))
            tail = fh.read().decode(errors="ignore").strip().splitlines()
        if tail:
            header = (HERE / ticks.name).open().readline().strip().split(",")
            vals = next(csv.reader([tail[-1]]))
            row = dict(zip(header, vals))
            if row.get("position"):
                pos = f"{row['position']}  ({row.get('note', '')})"
    return summarize(today_pcs), summarize(all_pcs), pos, last


# ---------------------------------------------------------------- render
def fmt(s: dict) -> str:
    if not s.get("n"):
        return f"{'0':>6}  {'-':>6}  {'-':>14}  {'-':>9}  {'-':>9}"
    ev = f"{s['ev']*100:+.1f}c ±{s['ci']*100:.0f}c"
    return f"{s['n']:>6}  {s['win']:>6.0%}  {ev:>14}  {s['total']*10:>+9.2f}  {s['total']*60:>+9.2f}"


def render(refresh_momo: bool) -> str:
    out = [f"KALBOT STATUS   {datetime.now():%Y-%m-%d %H:%M:%S}   (paper results, dry-run)", ""]
    hdr = f"{'trades':>6}  {'win':>6}  {'EV/contract':>14}  {'$ @10':>9}  {'$ @60':>9}"
    bots = []
    t, a, pending, last = momo_stats(refresh_momo)
    bots.append(("MOMENTUM", "kalbot", t, a, f"{pending} awaiting settlement" if pending else "",
                 f"last signal {ago(last)}"))
    for name, unit, prefix in (("ACCEL", "kalbot-accel", "accel"), ("VELOCITY", "kalbot-vel", "vel")):
        t, a, pos, last = scalper_stats(prefix)
        bots.append((name, unit, t, a, f"OPEN: {pos}" if pos else "no open position", f"last tick {ago(last)}"))
    for name, unit, t, a, extra, beat in bots:
        st = service_state(unit)
        flag = "●" if st == "active" else "○"
        out.append(f"{flag} {name:<9} service {unit}: {st:<9} {beat}")
        out.append(f"    {'':<9} {hdr}")
        out.append(f"    {'today':<9} {fmt(t)}")
        out.append(f"    {'all-time':<9} {fmt(a)}")
        if extra:
            out.append(f"    {extra}")
        out.append("")
    out.append("Win rate/EV are noise until ~300 trades. Details: momo_score.py, "
               "kalshi_accel_bot.py --report, kalshi_velocity_bot.py --report")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--watch", action="store_true", help="refresh every --every seconds")
    ap.add_argument("--every", type=float, default=10)
    a = ap.parse_args()
    if not a.watch:
        print(render(refresh_momo=True))
        return
    last_refresh = 0.0
    try:
        while True:
            refresh = time.time() - last_refresh > 60  # API lookups at most once a minute
            screen = render(refresh)
            if refresh:
                last_refresh = time.time()
            os.system("cls" if os.name == "nt" else "clear")
            print(screen)
            print(f"\n(refreshing every {a.every:g}s — Ctrl+C to quit)")
            time.sleep(a.every)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
