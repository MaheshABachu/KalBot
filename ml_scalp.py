"""
ml_scalp.py - Can a model predict when a side's price will RISE enough to buy
now and sell later at a profit (after spread + both fees)?

Uses kalshi_cache/ml_scalp.pkl from `python ml_features.py --scalp`.
Exit plans (per side): h30/h60/h120/h300 = sell after H s; tp3/tp5/tp10 =
sell as soon as the bid is X c above the fill, else at 14 s left.

  1. Base rates (no model): how often does the price rise enough, by price/time left?
  2. Model: gradient boosting predicts each plan's net profit; trade when the
     prediction > margin, one open position per window at a time. Walk-forward
     half-months Sep 1 .. Oct 31 (train on all earlier). November untouched
     unless --final.

  python ml_scalp.py            # base rates + dev folds
  python ml_scalp.py --final    # + November hold-out (do this once, at the end)
"""
from __future__ import annotations

import argparse
import math
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

warnings.filterwarnings("ignore")
HERE = Path(__file__).resolve().parent
DATA = HERE / "kalshi_cache" / "ml_scalp.pkl"
PLANS = ("h30", "h60", "h120", "h300", "tp3", "tp5", "tp10")
MARGINS = (0.0, 0.01, 0.02, 0.04)
BOUNDS = ["2026-09-01", "2026-09-16", "2026-10-01", "2026-10-16", "2026-11-01"]
NAMES = ["Aug", "Sep 1-15", "Sep 16-30", "Oct 1-15", "Oct 16-31", "Nov (FINAL)"]


def ci(x) -> str:
    x = np.asarray(x, float)
    x = x[~np.isnan(x)]
    if len(x) < 2:
        return f"n={len(x)}"
    return f"{x.mean() * 100:+5.1f}c +/-{1.96 * x.std(ddof=1) / math.sqrt(len(x)) * 100:3.1f}"


def base_rates(df: pd.DataFrame) -> None:
    print("\n=== 1. BASE RATES (buy every moment, no model). Net cents/contract after spread + fees")
    left = pd.cut(df["sec_left"], [0, 120, 300, 600], labels=["120-20s", "300-120s", "600-300s"])
    for side in ("yes", "no"):
        ask = df["ya"] if side == "yes" else df["na"]
        price = pd.cut(ask, [0, .2, .4, .6, .8, 1], labels=["<20c", "20-40c", "40-60c", "60-80c", ">80c"])
        print(f" side {side.upper()}:")
        print("   plan   all            " + "  ".join(f"{p:>14}" for p in price.cat.categories) + "   % profitable")
        for plan in PLANS:
            col = df[f"net_{side}_{plan}"]
            cells = [ci(col[price == p]) for p in price.cat.categories]
            print(f"   {plan:<6} {ci(col):<14} " + "  ".join(f"{c:>14}" for c in cells) +
                  f"   {(col > 0).mean() / col.notna().mean() * 100:5.1f}%")
    # the user's hypothesis: does a cheap side rise more often than not with lots of time left?
    g = df.groupby("w")
    fut = g["mid"].shift(-6)                                           # mid 60 s later (rows every 10 s)
    chg = (fut - df["mid"]).where(df["sec_left"] > 80)
    print("\n   YES mid change over the next 60 s (before any costs), by YES price and time left:")
    ymid = pd.cut(df["mid"], [0, .2, .4, .6, .8, 1], labels=["<20c", "20-40c", "40-60c", "60-80c", ">80c"])
    for lb in left.cat.categories[::-1]:
        m = left == lb
        cells = [f"up {(chg[m & (ymid == p)] > 0).mean() * 100:3.0f}% avg {chg[m & (ymid == p)].mean() * 100:+4.1f}c"
                 for p in ymid.cat.categories]
        print(f"   {lb:<9} " + " | ".join(cells))


def simulate(te: pd.DataFrame, preds: dict, plan: str, margin: float) -> list:
    """Greedy, one open position per window. Misses (no fill) let it keep watching."""
    d = te[["w", "t"]].copy()
    d["py"], d["pn"] = preds["yes"], preds["no"]
    d["ny"], d["nn"] = te[f"net_yes_{plan}"], te[f"net_no_{plan}"]
    d["ey"], d["en"] = te[f"exit_yes_{plan}"], te[f"exit_no_{plan}"]
    d = d[(d["py"] > margin) | (d["pn"] > margin)]
    pnl = []
    for _, g in d.groupby("w", sort=False):
        free = -1
        for r in g.itertuples(index=False):
            if r.t < free:
                continue
            yes = r.py >= r.pn
            net, ex = (r.ny, r.ey) if yes else (r.nn, r.en)
            if np.isnan(net):
                continue                                               # IOC missed
            pnl.append(net)
            free = ex
    return pnl


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--no-base", action="store_true", help="skip base-rate tables")
    a = ap.parse_args()

    df = pd.read_pickle(DATA)
    df = df[df["ok"] == 1].reset_index(drop=True)
    close = pd.to_datetime(df["close"])
    df["period"] = np.searchsorted(np.array(pd.to_datetime(BOUNDS).tz_localize("America/Chicago")),
                                   close.to_numpy(), side="right")
    target_cols = [c for c in df.columns if c.startswith(("net_", "exit_"))]
    skip = {"w", "t", "ya", "na", "fill_ya", "fill_na", "y", "close", "ticker", "period", "ok", *target_cols}
    feats = [c for c in df.columns if c not in skip]
    print(f"{len(df):,} rows, {df['w'].nunique()} windows, {len(feats)} features")
    dev = df[df["period"] <= 4]
    if not a.no_base:
        base_rates(dev)

    print("\n=== 2. MODEL, walk-forward (test periods never seen in training)")
    folds = [k for k in range(1, 5)] + ([5] if a.final else [])
    for plan in PLANS:
        res = {m: [] for m in MARGINS}
        corr = []
        for k in folds:
            tr, te = df[df["period"] < k], df[df["period"] == k]
            preds = {}
            for side in ("yes", "no"):
                col = f"net_{side}_{plan}"
                trs = tr[tr[col].notna()]
                model = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.04, max_leaf_nodes=15,
                                                      min_samples_leaf=1000, l2_regularization=5.0,
                                                      random_state=0).fit(trs[feats], trs[col])
                preds[side] = model.predict(te[feats])
                ok = te[col].notna().to_numpy()
                corr.append(np.corrcoef(preds[side][ok], te[col].to_numpy()[ok])[0, 1])
            for m in MARGINS:
                res[m] += simulate(te, preds, plan, m)
        days = df.loc[df["period"].isin(folds), "w"].nunique() / 96
        print(f" plan {plan:<5} prediction-vs-actual correlation {np.mean(corr):+.3f}")
        for m in MARGINS:
            p = np.array(res[m])
            print(f"   margin {m * 100:2.0f}c  trades {len(p):6d} ({len(p) / days:5.1f}/day)  "
                  f"win {np.mean(p > 0) * 100 if len(p) else 0:4.1f}%  EV {ci(p)}  "
                  f"$@10 {p.sum() * 10:+9.2f}  $@60 {p.sum() * 60:+10.2f}", flush=True)


if __name__ == "__main__":
    main()
