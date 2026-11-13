"""
ml_features.py - Build the ML feature table from the per-second KXBTC15M file.

One row per (window, decision second): every 5 s from 300 s to 15 s left
(58 snapshots x 8,718 windows ~ 505k rows). Every feature uses only data
up to that second (no look-ahead). Also stores the next second's asks so
ml_train.py can simulate the same fill model as strategies_backtest.py
(IOC at ask+1c, filled at t+1's ask, else missed).

--scalp: instead, every 10 s from 600 s to 20 s left, plus buy-then-sell
targets (net cents per contract after both fees) for each side:
  h30/h60/h120/h300 = sell H s after the fill; tp3/tp5/tp10 = sell as soon
  as the bid is >= fill + X c, else at 14 s left. Sell = 1 s after the
  decision at that second's bid; past the close = settle (no exit fee).
  -> kalshi_cache/ml_scalp.pkl (used by ml_scalp.py)

Input : kalshi_cache/kxbtc15m_1s.csv.gz
Output: kalshi_cache/ml_features.pkl  (pandas DataFrame)

  python ml_features.py
  python ml_features.py --scalp
"""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pandas as pd

from strategies_backtest import DATASET, MAX_AGE, ticker_close_time

HERE = Path(__file__).resolve().parent
OUT = HERE / "kalshi_cache" / "ml_features.pkl"
OUT_SCALP = HERE / "kalshi_cache" / "ml_scalp.pkl"
TIMES = range(600, 886, 5)          # seconds after open: 300 .. 15 s left
TIMES_SCALP = range(300, 881, 10)   # 600 .. 20 s left
HOLDS = (30, 60, 120, 300)
TAKE_PROFITS = (0.03, 0.05, 0.10)
LAST_SELL = 886                     # timeout sale at 14 s left
MOM_LAGS = (5, 10, 30, 60, 120, 180, 300)


def load_arrays() -> dict:
    df = pd.read_csv(DATASET)
    df["close_time"] = ticker_close_time(df["ticker"])
    df = df.sort_values(["close_time", "sec_left"], ascending=[True, False]).reset_index(drop=True)
    w = int(df["ticker"].nunique())
    if len(df) != w * 900:
        raise SystemExit("dataset is not 900 rows per window")
    g = lambda c: df[c].to_numpy(float).reshape(w, 900)
    bid, ask = g("bid"), g("ask")
    ok = (g("bid_age") <= MAX_AGE) & (g("ask_age") <= MAX_AGE) & (bid < ask)
    mid = np.where(ok, (bid + ask) / 2, np.nan)
    first = lambda c: df[c].to_numpy().reshape(w, 900)[:, 0]
    return dict(bid=bid, ask=ask, ok=ok, midf=pd.DataFrame(mid).ffill(axis=1).to_numpy(),
                bid_age=g("bid_age"), ask_age=g("ask_age"),
                yc=np.cumsum(g("yes_ct"), 1), nc=np.cumsum(g("no_ct"), 1), nn=np.cumsum(g("n"), 1),
                yes=(first("result") == "yes").astype(np.int8), ticker=first("ticker"),
                close=pd.to_datetime(first("close_time")).tz_convert("America/Chicago"))


def window_context(d: dict) -> pd.DataFrame:
    """Per-window features known at the window's open (from earlier windows)."""
    m, close = d["midf"], pd.Series(d["close"])
    W = len(close)
    vol_w = np.nanstd(np.diff(m, axis=1), axis=1)                 # each window's 1 s volatility
    move_w = m[:, 899] - m[:, 60]
    ctx = pd.DataFrame({"yes": d["yes"].astype(float), "vol": vol_w, "move": move_w})
    contiguous = (close.diff() == pd.Timedelta(minutes=15)).to_numpy()
    prev = ctx.shift(1)
    out = pd.DataFrame({
        "prev_yes": np.where(contiguous, prev["yes"], np.nan),
        "prev_move": np.where(contiguous, prev["move"], np.nan),
        "yes_last4": ctx["yes"].shift(1).rolling(4).sum().to_numpy(),
        "vol_2h": ctx["vol"].shift(1).rolling(8, min_periods=4).mean().to_numpy(),
        "vol_24h": ctx["vol"].shift(1).rolling(96, min_periods=24).mean().to_numpy(),
    })
    out.loc[:3, "yes_last4"] = np.nan
    assert len(out) == W
    return out


def fee_pc(p):
    """Taker fee per contract at 10 contracts: ceil(0.07*10*P*(1-P)) cents / 10."""
    return np.ceil(np.round(70 * p * (1 - p), 9)) / 1000


def scalp_targets(d: dict, t: int, ya, na) -> dict:
    """Net P&L per contract of buying each side at t (IOC ask+1c, filled at t+1) and selling later."""
    bid, ask, ok, y = d["bid"], d["ask"], d["ok"], d["yes"].astype(float)
    out = {}
    for side, ask_now in (("yes", ya), ("no", na)):
        sbid = np.where(ok, bid if side == "yes" else 1 - ask, np.nan)      # side's bid, usable seconds only
        sask1 = (ask[:, t + 1] if side == "yes" else 1 - bid[:, t + 1])
        entry = np.where(ok[:, t + 1] & (sask1 <= ask_now + 0.01 + 1e-9), sask1, np.nan)
        settle = y if side == "yes" else 1 - y
        cost = entry + fee_pc(entry)
        for h in HOLDS:
            s = t + 1 + h + 1                                               # sale fills here
            if s <= 899:
                ex = sbid[:, s]
                out[f"net_{side}_h{h}"] = ex - fee_pc(ex) - cost
                out[f"exit_{side}_h{h}"] = np.full(len(y), s)
            else:
                out[f"net_{side}_h{h}"] = settle - cost
                out[f"exit_{side}_h{h}"] = np.full(len(y), 900)
        path = sbid[:, t + 2:LAST_SELL]                                     # decision seconds t+2 .. 885
        for tp in TAKE_PROFITS:
            with np.errstate(invalid="ignore"):
                hit = path >= (entry + tp)[:, None]
            any_hit = hit.any(1)
            j = hit.argmax(1)
            dec = t + 2 + j                                                 # second the target was seen
            nxt = sbid[np.arange(len(y)), np.minimum(dec + 1, 899)]
            seen = path[np.arange(len(y)), j]
            ex_hit = np.where(np.isnan(nxt), seen - 0.01, nxt)              # sell 1 s later at that bid
            ex_to = sbid[:, LAST_SELL]
            sold_to = ~np.isnan(ex_to)
            ex_timeout = np.where(sold_to, ex_to, settle)
            fee_to = np.where(sold_to, fee_pc(np.nan_to_num(ex_to)), 0.0)
            net = np.where(any_hit, ex_hit - fee_pc(ex_hit), ex_timeout - fee_to) - cost
            name = f"tp{round(tp * 100)}"
            out[f"net_{side}_{name}"] = net
            out[f"exit_{side}_{name}"] = np.where(any_hit, dec + 1, np.where(sold_to, LAST_SELL, 900))
    return out


def build(d: dict, times=TIMES, scalp: bool = False) -> pd.DataFrame:
    bid, ask, ok, m = d["bid"], d["ask"], d["ok"], d["midf"]
    W = len(d["yes"])
    d1 = np.diff(m, axis=1)                                         # d1[:, i] = m[i+1] - m[i]
    ctx = window_context(d)
    open_ct = d["close"] - pd.Timedelta(minutes=15)
    hour = open_ct.hour.to_numpy() + open_ct.minute.to_numpy() / 60
    wday = open_ct.weekday.to_numpy()
    mkt = ((wday < 5) & (hour >= 8.5) & (hour < 15)).astype(float)
    open_mid = m[:, 60]
    rows = []
    for t in times:
        okt = ok[:, t]
        mt = m[:, t]
        ya = np.where(okt, ask[:, t], np.nan)
        na = np.where(okt, 1 - bid[:, t], np.nan)
        f = {
            "w": np.arange(W), "t": np.full(W, t), "sec_left": np.full(W, 900 - t, float),
            "ok": okt.astype(float), "mid": mt, "spread": np.where(okt, ask[:, t] - bid[:, t], np.nan),
            "dist50": np.abs(mt - 0.5), "bid_age": d["bid_age"][:, t], "ask_age": d["ask_age"][:, t],
            "since_open": mt - open_mid,
        }
        for k in MOM_LAGS:
            f[f"mom{k}"] = mt - m[:, t - k]
        f["accel10"] = (mt - m[:, t - 10]) - (m[:, t - 10] - m[:, t - 20])
        with np.errstate(all="ignore"):
            win60 = m[:, t - 60:t + 1]
            f["range60"] = np.nanmax(win60, 1) - np.nanmin(win60, 1)
            f["vol30"] = np.nanstd(d1[:, t - 30:t], 1)
            f["vol120"] = np.nanstd(d1[:, t - 120:t], 1)
            f["jumps60"] = (np.abs(d1[:, t - 60:t]) >= 0.05).sum(1).astype(float)
            for k in (10, 60, 180):
                y = d["yc"][:, t] - d["yc"][:, t - k]
                n = d["nc"][:, t] - d["nc"][:, t - k]
                f[f"yes_flow{k}"] = y
                f[f"no_flow{k}"] = n
                f[f"imb{k}"] = np.where(y + n > 0, (y - n) / (y + n), np.nan)
            f["trades60"] = d["nn"][:, t] - d["nn"][:, t - 60]
            f["vol30_vs_2h"] = f["vol30"] / ctx["vol_2h"].to_numpy()
        f.update(hour=hour, weekday=wday.astype(float), mkt_hours=mkt)
        for c in ctx.columns:
            f[c] = ctx[c].to_numpy()

        # strategy flags: +1 = would buy YES, -1 = would buy NO, 0 = no signal
        left = 900 - t
        valid = okt & ~np.isnan(m[:, t - 60])
        ft = np.zeros(W)
        if 15 <= left <= 60:
            up = mt - m[:, t - 60]
            ft[valid & (up > 0.10) & (ya >= 0.60) & (ya <= 0.92)] = 1
            ft[valid & (-up > 0.10) & (na >= 0.60) & (na <= 0.92)] = -1
        sh = np.zeros(W)
        if 60 <= left <= 180:
            jump = m[:, t - 10] - m[:, t - 20]
            drift = mt - m[:, t - 10]
            hold = np.abs(drift) <= 0.02
            sh[valid & (jump > 0.10) & hold & (ya >= 0.25) & (ya <= 0.75)] = 1
            sh[valid & (-jump > 0.10) & hold & (na >= 0.25) & (na <= 0.75)] = -1
        ff = np.zeros(W)
        if 60 <= left <= 180:
            y, n = f["yes_flow60"], f["no_flow60"]
            tot = y + n
            up = mt - m[:, t - 60]
            with np.errstate(all="ignore"):
                heavy_yes = (tot >= 200) & (y / tot >= 0.65) & (up < 0.03)
                heavy_no = (tot >= 200) & (n / tot >= 0.65) & (-up < 0.03)
            ff[valid & heavy_yes & (na >= 0.25) & (na <= 0.75)] = -1
            ff[valid & heavy_no & (ya >= 0.25) & (ya <= 0.75)] = 1
        mo = np.zeros(W)
        if 120 <= left <= 300:
            mom = mt - m[:, t - 180]
            sp = f["spread"] <= 0.02 + 1e-9
            mo[valid & sp & (mom > 0.05) & (ya >= 0.30) & (ya < 0.50)] = 1
            mo[valid & sp & (-mom > 0.05) & (na >= 0.30) & (na < 0.50)] = -1
        f.update(sig_final_trend=ft, sig_surge_hold=sh, sig_flow_fade=ff, sig_momo=mo)

        # execution (NOT features): quotes now and 1 s later, for the fill simulation
        ok1 = ok[:, t + 1]
        f.update(ya=ya, na=na, fill_ya=np.where(ok1, ask[:, t + 1], np.nan),
                 fill_na=np.where(ok1, 1 - bid[:, t + 1], np.nan), y=d["yes"])
        if scalp:
            f.update(scalp_targets(d, t, ya, na))
        rows.append(pd.DataFrame(f))
    df = pd.concat(rows, ignore_index=True)
    df = df.astype({c: np.float32 for c in df.columns if df[c].dtype == np.float64})
    df = df.astype({c: np.int16 for c in df.columns if c.startswith("exit_")})
    wins = pd.DataFrame({"w": np.arange(W), "close": d["close"], "ticker": d["ticker"]})
    return df.merge(wins, on="w").sort_values(["w", "t"]).reset_index(drop=True)


def main():
    import sys
    scalp = "--scalp" in sys.argv
    t0 = time.time()
    d = load_arrays()
    print(f"loaded {len(d['yes'])} windows in {time.time() - t0:.0f}s", flush=True)
    df = build(d, TIMES_SCALP if scalp else TIMES, scalp)
    out = OUT_SCALP if scalp else OUT
    df.to_pickle(out)
    print(f"{len(df):,} rows x {df.shape[1]} cols -> {out}  ({time.time() - t0:.0f}s)")
    print(f"tradable rows (quote ok): {df['ok'].mean() * 100:.0f}%   YES won: {df.groupby('w')['y'].first().mean() * 100:.1f}%")


if __name__ == "__main__":
    main()
