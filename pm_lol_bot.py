#!/usr/bin/env python3
"""
pm_lol_bot.py - PAPER bot for the Polymarket LoL "Game 4 after 2-0" strategy (E).

Idea (backtest 2026-11-14, 302 BO5 series Feb-Nov 2026): every LoL best-of-5 has a
"Game 4 Winner" market listed before the series. If the series ends 3-0, Game 4 is never
played and the market settles 50/50 (each share pays $0.50). Once a team leads 2-0, the
leader also wins Game 3 ~70% of the time, but the cheaper Game 4 side (<50c) was priced
too low: +4.3c/share +/-3.1 after 1c slip + fee (all series), ~+2.8c on liquid series
(Game 1 volume >= $20k, not proven at 95%). Plan on half.

Rule: when Game 1 and Game 2 are won by the same team and Game 3 is not decided yet,
buy the Game 4 side whose mid is < 50c (and > 3c). Hold to settlement.

This bot NEVER sends orders. It reads public Polymarket APIs (no key), simulates a taker
fill by walking the real order book (fee = shares x rate x p x (1-p), rate from the
market's feeSchedule), and logs everything:
  pmlol_trades.csv   one row per paper trade (written at entry, then a settled row)
  pmlol_signals.csv  every 2-0 situation seen, with the decision (traded / skipped why)
  pmlol_books.csv    Game 4 order-book snapshot whenever a series' state changes
                     (pre-series, 1-0, 1-1, 2-0, ...) -> lets us re-test other entries
  pmlol_state.json   paper bankroll, open positions, slugs already handled
Kill file: STOP_PMLOL.   Report: --report.   One poll: --once.   Show live series: --scan.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
UA = {"User-Agent": "kalbot-paper/1.0", "Accept-Encoding": "gzip"}

TRADES = Path("pmlol_trades.csv")
SIGNALS = Path("pmlol_signals.csv")
BOOKS = Path("pmlol_books.csv")
STATE = Path("pmlol_state.json")
KILL = Path("STOP_PMLOL")

TRADE_FIELDS = ["time", "status", "slug", "title", "side", "score", "g1_vol", "liquid",
                "mid", "best_bid", "best_ask", "spread", "avg_price", "shares", "cost",
                "fee", "fee_rate", "stake_pct", "equity_before", "depth_2c", "depth_5c",
                "payout", "pnl", "result", "settled_time"]
SIGNAL_FIELDS = ["time", "slug", "title", "score", "leader", "g1_vol", "side", "mid",
                 "best_bid", "best_ask", "decision"]
BOOK_FIELDS = ["time", "slug", "title", "state", "score", "secs_to_start", "g1_vol",
               "team0", "team1", "bid0", "ask0", "bid1", "ask1", "depth0_2c", "depth1_2c",
               "g4_vol"]

DECIDED = 0.97   # a game market at >= 97c / <= 3c counts as decided (same as backtest)


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def append_csv(path: Path, fields: list[str], row: dict) -> None:
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def get(url: str, tries: int = 3):
    err = None
    for i in range(tries):
        try:
            raw = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read()
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
            return json.loads(raw)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            err = e
            time.sleep(1 + 2 * i)
    raise RuntimeError(f"GET failed {url[:90]}: {err!r}")


def ts(s: str | None) -> float | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T")).timestamp()


# ---------------------------------------------------------------- market parsing
def parse_event(ev: dict) -> dict | None:
    """Return the BO5 series with its Game 1-4 winner markets, or None."""
    title = ev.get("title") or ""
    if "(BO5)" not in title:
        return None
    games = {}
    for m in ev.get("markets") or []:
        r = re.search(r"Game (\d) Winner", m.get("question") or "")
        if r:
            games[int(r.group(1))] = m
    if not all(k in games for k in (1, 2, 3, 4)):
        return None
    names = json.loads(games[4].get("outcomes") or "[]")
    if len(names) != 2 or any(json.loads(games[k].get("outcomes") or "[]") != names for k in (1, 2, 3)):
        return None   # team order must match across games
    return {"slug": ev["slug"], "title": title, "start": ts(ev.get("startTime")),
            "score": ev.get("score") or "", "games": games, "teams": names}


def game_winner(m: dict) -> int | None:
    """0/1 if the game is decided (price >= 97c), else None."""
    try:
        p = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
    except ValueError:
        return None
    if len(p) != 2:
        return None
    if p[0] >= DECIDED:
        return 0
    if p[1] >= DECIDED:
        return 1
    return None


def series_state(s: dict) -> tuple[str, int | None]:
    """('2-0', leader) style state from Game 1-3 results (team0 score first)."""
    w = [game_winner(s["games"][k]) for k in (1, 2, 3)]
    a = b = 0
    for x in w:
        if x is None:
            break
        a += x == 0
        b += x == 1
    leader = 0 if a > b else 1 if b > a else None
    return f"{a}-{b}", leader


def book(token: str) -> tuple[list, list]:
    d = get(f"{CLOB}/book?token_id={token}")
    bids = sorted(((float(x["price"]), float(x["size"])) for x in d.get("bids", [])), reverse=True)
    asks = sorted((float(x["price"]), float(x["size"])) for x in d.get("asks", []))
    return bids, asks


def depth(levels: list, ref: float, width: float, side: str) -> float:
    """$ resting within `width` of ref (asks above / bids below)."""
    if side == "ask":
        return sum(p * s for p, s in levels if p <= ref + width + 1e-9)
    return sum(p * s for p, s in levels if p >= ref - width - 1e-9)


def fee_rate(m: dict) -> float:
    if not m.get("feesEnabled"):
        return 0.0
    return float((m.get("feeSchedule") or {}).get("rate") or 0.0)


def simulate_buy(asks: list, dollars: float, max_price: float, rate: float):
    """Walk the asks; spend up to `dollars` (incl. fee) at prices <= max_price."""
    shares = cost = fee = 0.0
    for p, size in asks:
        if p > max_price or dollars - cost - fee <= 0.01:
            break
        per = p + rate * p * (1 - p)                 # cash per share incl. fee
        take = min(size, (dollars - cost - fee) / per)
        shares += take
        cost += take * p
        fee += take * rate * p * (1 - p)
    return shares, cost, fee


# ---------------------------------------------------------------- state
def load_state(bankroll: float) -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"cash": bankroll, "open": {}, "done": [], "seen_state": {}}


def save_state(st: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
    tmp.replace(STATE)


def equity(st: dict) -> float:
    return st["cash"] + sum(p["cash_out"] for p in st["open"].values())


# ---------------------------------------------------------------- discovery
def list_series() -> list[dict]:
    out, off = [], 0
    while off < 2000:
        page = get(f"{GAMMA}/events?closed=false&limit=50&offset={off}&tag_slug=league-of-legends")
        if not page:
            break
        for ev in page:
            s = parse_event(ev)
            if s:
                out.append(s)
        off += 50
    return out


def refresh(slug: str) -> dict | None:
    d = get(f"{GAMMA}/events?slug={slug}")
    return parse_event(d[0]) if d else None


# ---------------------------------------------------------------- core
def snapshot_books(s: dict, state: str) -> dict:
    g4 = s["games"][4]
    toks = json.loads(g4["clobTokenIds"])
    b0, a0 = book(toks[0])
    b1, a1 = book(toks[1])
    bb0 = b0[0][0] if b0 else 0.0
    ba0 = a0[0][0] if a0 else 1.0
    bb1 = b1[0][0] if b1 else 0.0
    ba1 = a1[0][0] if a1 else 1.0
    row = {"time": stamp(), "slug": s["slug"], "title": s["title"], "state": state,
           "score": s["score"],
           "secs_to_start": round(s["start"] - time.time()) if s["start"] else "",
           "g1_vol": round(float(s["games"][1].get("volumeNum") or 0)),
           "team0": s["teams"][0], "team1": s["teams"][1],
           "bid0": bb0, "ask0": ba0, "bid1": bb1, "ask1": ba1,
           "depth0_2c": round(depth(a0, ba0, 0.02, "ask")), "depth1_2c": round(depth(a1, ba1, 0.02, "ask")),
           "g4_vol": round(float(g4.get("volumeNum") or 0))}
    append_csv(BOOKS, BOOK_FIELDS, row)
    return {"toks": toks, "books": [(b0, a0), (b1, a1)]}


def try_entry(s: dict, st: dict, args, leader: int, state: str) -> None:
    g1_vol = float(s["games"][1].get("volumeNum") or 0)
    liquid = g1_vol >= args.min_g1_vol
    snap = snapshot_books(s, state + " ENTRY-CHECK")
    mids = []
    for bids, asks in snap["books"]:
        bb = bids[0][0] if bids else 0.0
        ba = asks[0][0] if asks else 1.0
        mids.append(((bb + ba) / 2, bb, ba))
    j = 0 if mids[0][0] < mids[1][0] else 1
    mid, bb, ba = mids[j]
    sig = {"time": stamp(), "slug": s["slug"], "title": s["title"], "score": s["score"],
           "leader": s["teams"][leader], "g1_vol": round(g1_vol), "side": s["teams"][j],
           "mid": round(mid, 4), "best_bid": bb, "best_ask": ba}

    def skip(why: str) -> None:
        sig["decision"] = "skip: " + why
        append_csv(SIGNALS, SIGNAL_FIELDS, sig)
        st["done"].append(s["slug"])
        log(f"{s['title'][:60]} 2-0 -> SKIP {why}")

    if not (0.03 < mid < 0.5):
        return skip(f"mid {mid:.3f} outside 3-50c")
    if not liquid:
        return skip(f"illiquid (G1 vol ${g1_vol:,.0f} < ${args.min_g1_vol:,.0f})")
    if ba - bb > args.max_spread:
        return skip(f"spread {ba - bb:.3f} > {args.max_spread}")
    eq = equity(st)
    stake = min(st["cash"], eq * args.stake_pct / 100)
    rate = fee_rate(s["games"][4])
    shares, cost, fee = simulate_buy(snap["books"][j][1], stake, min(args.max_price, mid + args.max_slip), rate)
    if shares < 1:
        return skip("no ask depth under limit")
    avg = cost / shares
    st["cash"] -= cost + fee
    st["open"][s["slug"]] = {"side": j, "shares": shares, "cash_out": cost + fee, "title": s["title"],
                             "team": s["teams"][j], "opened": stamp()}
    st["done"].append(s["slug"])
    row = {"time": stamp(), "status": "OPEN", "slug": s["slug"], "title": s["title"],
           "side": s["teams"][j], "score": s["score"], "g1_vol": round(g1_vol), "liquid": liquid,
           "mid": round(mid, 4), "best_bid": bb, "best_ask": ba, "spread": round(ba - bb, 4),
           "avg_price": round(avg, 4), "shares": round(shares, 2), "cost": round(cost, 2),
           "fee": round(fee, 4), "fee_rate": rate, "stake_pct": args.stake_pct,
           "equity_before": round(eq, 2),
           "depth_2c": round(depth(snap["books"][j][1], ba, 0.02, "ask")),
           "depth_5c": round(depth(snap["books"][j][1], ba, 0.05, "ask"))}
    append_csv(TRADES, TRADE_FIELDS, row)
    sig["decision"] = f"BUY {shares:.0f} @ {avg:.3f}"
    append_csv(SIGNALS, SIGNAL_FIELDS, sig)
    log(f"PAPER BUY {s['teams'][j]} Game 4 x{shares:.0f} @ {avg:.3f} (+fee ${fee:.2f}) "
        f"= ${cost + fee:.2f} | {s['title'][:50]}")


def settle(st: dict) -> None:
    for slug, pos in list(st["open"].items()):
        try:
            d = get(f"{GAMMA}/events?slug={slug}")
        except RuntimeError as e:
            log(f"settle check failed {slug}: {e}")
            continue
        m = next((x for x in (d[0].get("markets") if d else []) or []
                  if "Game 4 Winner" in (x.get("question") or "")), None)
        if not m or not m.get("closed"):
            continue
        try:
            p = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
        except ValueError:
            continue
        pay = p[pos["side"]]
        if not (pay > 0.99 or pay < 0.01 or abs(pay - 0.5) < 0.01):
            continue   # not final yet
        payout = pos["shares"] * round(pay, 2)
        pnl = payout - pos["cash_out"]
        st["cash"] += payout
        del st["open"][slug]
        res = "VOID 50/50" if abs(pay - 0.5) < 0.01 else ("WON" if pay > 0.5 else "LOST")
        append_csv(TRADES, TRADE_FIELDS, {
            "time": pos["opened"], "status": "SETTLED", "slug": slug, "title": pos["title"],
            "side": pos["team"], "shares": round(pos["shares"], 2), "cost": round(pos["cash_out"], 2),
            "payout": round(payout, 2), "pnl": round(pnl, 2), "result": res, "settled_time": stamp()})
        log(f"SETTLED {pos['team']} G4 {res}: payout ${payout:.2f} pnl ${pnl:+.2f} | equity ${equity(st):.2f}")


def poll(st: dict, args, cache: dict) -> None:
    now = time.time()
    if now - cache.get("listed", 0) > args.list_every:
        cache["series"] = {s["slug"]: s for s in list_series()}
        cache["listed"] = now
        log(f"tracking {len(cache['series'])} open LoL BO5 series | equity ${equity(st):.2f} "
            f"| open positions {len(st['open'])}")
    for slug, s0 in list(cache["series"].items()):
        if not s0["start"] or not (s0["start"] - 3600 < now < s0["start"] + 10 * 3600):
            continue   # only series starting within 1 h or in progress (<= 10 h)
        s = refresh(slug)
        if not s:
            continue
        state, leader = series_state(s)
        label = state
        if state == "0-0" and now < s["start"]:
            label = "PRE" if s["start"] - now < 900 else "EARLY"   # book snapshot ~15 min before start
        if label != "EARLY" and st["seen_state"].get(slug) != label:
            st["seen_state"][slug] = label
            snapshot_books(s, label)
            log(f"{s['title'][:60]} state {label} (score {s['score']})")
        if state == "2-0" or state == "0-2":
            if slug not in st["done"] and leader is not None and game_winner(s["games"][3]) is None:
                try_entry(s, st, args, leader, state)
    settle(st)
    save_state(st)


def report(args) -> None:
    st = load_state(args.bankroll)
    rows = list(csv.DictReader(TRADES.open(encoding="utf-8"))) if TRADES.exists() else []
    done = [r for r in rows if r["status"] == "SETTLED"][-args.last:]
    print(f"Paper equity ${equity(st):.2f} (start ${args.bankroll:.0f}) | cash ${st['cash']:.2f} "
          f"| open {len(st['open'])}")
    for r in done:
        print(f"  {r['settled_time']}  {r['result']:10s} {r['side'][:22]:22s} x{float(r['shares']):6.0f} "
              f"cost ${float(r['cost']):7.2f} -> ${float(r['payout']):7.2f}  pnl ${float(r['pnl']):+7.2f}")
    allset = [r for r in rows if r["status"] == "SETTLED"]
    if allset:
        pnl = sum(float(r["pnl"]) for r in allset)
        cost = sum(float(r["cost"]) for r in allset)
        print(f"Settled {len(allset)} trades: pnl ${pnl:+.2f} on ${cost:.2f} staked ({100 * pnl / cost:+.1f}%) | "
              + " ".join(f"{k}:{sum(r['result'] == k for r in allset)}" for k in ("WON", "LOST", "VOID 50/50")))
    opens = [r for r in rows if r["status"] == "OPEN"]
    if opens:
        sp = [float(r["spread"]) for r in opens]
        print(f"Entries {len(opens)}: avg spread {100 * sum(sp) / len(sp):.1f}c, "
              f"avg paid vs mid {100 * sum(float(r['avg_price']) - float(r['mid']) for r in opens) / len(opens):+.1f}c")


def scan() -> None:
    now = time.time()
    for s in sorted(list_series(), key=lambda s: s["start"] or 0):
        state, _ = series_state(s)
        h = (s["start"] - now) / 3600 if s["start"] else float("nan")
        print(f"{h:+7.1f} h  {state:4s}  G1 vol ${float(s['games'][1].get('volumeNum') or 0):>11,.0f}  {s['title'][:70]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bankroll", type=float, default=1000.0, help="paper start bankroll $ (default 1000)")
    ap.add_argument("--stake-pct", type=float, default=3.0, help="%% of equity per trade (default 3)")
    ap.add_argument("--min-g1-vol", type=float, default=20000, help="liquid filter: Game 1 volume $ (default 20000)")
    ap.add_argument("--max-spread", type=float, default=0.05, help="skip if Game 4 spread wider (default 0.05)")
    ap.add_argument("--max-price", type=float, default=0.49, help="never pay more than this (default 0.49)")
    ap.add_argument("--max-slip", type=float, default=0.03, help="walk book up to mid + this (default 0.03)")
    ap.add_argument("--poll", type=float, default=20, help="seconds between polls (default 20)")
    ap.add_argument("--list-every", type=float, default=600, help="seconds between series list refresh")
    ap.add_argument("--once", action="store_true", help="one poll then exit")
    ap.add_argument("--report", action="store_true", help="print paper results and exit")
    ap.add_argument("--last", type=int, default=20, help="rows in --report")
    ap.add_argument("--scan", action="store_true", help="list open LoL BO5 series and exit")
    args = ap.parse_args()
    if args.report:
        return report(args)
    if args.scan:
        return scan()
    st = load_state(args.bankroll)
    log(f"PAPER pm_lol_bot: Game 4 after 2-0 | stake {args.stake_pct}% | liquid G1 >= ${args.min_g1_vol:,.0f} "
        f"| equity ${equity(st):.2f} | kill file {KILL}")
    cache: dict = {}
    while True:
        if KILL.exists():
            log("kill file found -> exit")
            return
        try:
            poll(st, args, cache)
        except RuntimeError as e:
            log(f"poll error: {e}")
        if args.once:
            return
        time.sleep(args.poll)


if __name__ == "__main__":
    sys.exit(main())
