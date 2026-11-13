"""
ml_train.py - Walk-forward ML test on the feature table from ml_features.py.

Question: can a model estimate P(YES wins) better than Kalshi's own price?
  1. Accuracy: log-loss of the model vs the market mid on UNSEEN periods.
  2. Money: buy a side when model_prob - ask - fee > margin, using the same
     fill model as strategies_backtest.py (IOC ask+1c, filled at t+1's ask,
     a miss lets it retry, one trade per window, hold to settlement, fee @10).

Periods (by window close, Chicago time): Aug | Sep 1-15 | Sep 16-30 | Oct 1-15 | Oct 16-31 | Nov.
Dev folds: train on all earlier periods, test the next (Sep 1-15 .. Oct 16-31).
November = FINAL EXAM, only scored with --final (do that once, at the end).

  python ml_train.py              # dev folds
  python ml_train.py --final      # + train Aug-Oct, test November
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.inspection import permutation_importance

HERE = Path(__file__).resolve().parent
FEATS = HERE / "kalshi_cache" / "ml_features.pkl"
NOT_FEATURES = {"w", "t", "ya", "na", "fill_ya", "fill_na", "y", "close", "ticker", "period", "ok"}
MARGINS = (0.0, 0.02, 0.03, 0.05, 0.08)
BOUNDS = ["2026-09-01", "2026-09-16", "2026-10-01", "2026-10-16", "2026-11-01"]


def fee_pc(p):
    """ceil(0.07*C*P*(1-P)) per order at C=10, per contract."""
    return np.ceil(np.round(70 * p * (1 - p), 9)) / 1000


def logloss(y, p):
    p = np.clip(p, 1e-4, 1 - 1e-4)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def make_model():
    return HistGradientBoostingClassifier(max_iter=250, learning_rate=0.04, max_leaf_nodes=15,
                                          min_samples_leaf=800, l2_regularization=1.0, random_state=0)


def trade(test: pd.DataFrame, p: np.ndarray, margin: float) -> pd.DataFrame:
    """First signal per window that fills (misses retry). Returns one row per trade."""
    d = test[["w", "t", "ya", "na", "fill_ya", "fill_na", "y", "close"]].copy()
    d["p"] = p
    e_yes = d["p"] - d["ya"] - fee_pc(d["ya"])
    e_no = (1 - d["p"]) - d["na"] - fee_pc(d["na"])
    d["side"] = np.where((e_yes >= e_no) & (e_yes > margin), "yes",
                         np.where((e_no > e_yes) & (e_no > margin), "no", ""))
    d["edge"] = np.maximum(e_yes, e_no)
    limit = np.where(d["side"] == "yes", d["ya"], d["na"]) + 0.01
    fill = np.where(d["side"] == "yes", d["fill_ya"], d["fill_na"])
    d["fill"] = fill
    d["filled"] = (d["side"] != "") & ~np.isnan(fill) & (fill <= limit + 1e-9)
    d["missed"] = (d["side"] != "") & ~d["filled"]
    tr = d[d["filled"]].sort_values(["w", "t"]).groupby("w").head(1).copy()
    tr["won"] = (tr["y"] == 1) == (tr["side"] == "yes")
    tr["pnl"] = tr["won"].astype(float) - tr["fill"] - fee_pc(tr["fill"])
    tr.attrs["misses"] = int(d["missed"].sum())
    return tr


def summary(tr: pd.DataFrame, days: float) -> str:
    n = len(tr)
    if n < 2:
        return f"n={n:4d}"
    p = tr["pnl"].to_numpy()
    ci = 1.96 * p.std(ddof=1) / math.sqrt(n)
    return (f"n={n:5d} ({n / days:4.1f}/day) win {tr['won'].mean() * 100:4.1f}% entry {tr['fill'].mean() * 100:4.1f}c "
            f"EV {p.mean() * 100:+5.1f}c +/-{ci * 100:4.1f}  $@10 {p.sum() * 10:+8.2f}  $@60 {p.sum() * 60:+9.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--final", action="store_true", help="also score the November hold-out (final exam)")
    ap.add_argument("--importance", action="store_true", help="permutation importance on the last dev fold")
    a = ap.parse_args()

    df = pd.read_pickle(FEATS)
    df = df[df["ok"] == 1].reset_index(drop=True)           # only moments with a usable quote
    close = pd.to_datetime(df["close"])
    df["period"] = np.searchsorted(np.array(pd.to_datetime(BOUNDS).tz_localize("America/Chicago")),
                                   close.to_numpy(), side="right")
    feats = [c for c in df.columns if c not in NOT_FEATURES]
    print(f"{len(df):,} rows, {df['w'].nunique()} windows, {len(feats)} features")

    folds = [(range(0, k), k) for k in range(1, 5)]
    if a.final:
        folds.append((range(0, 5), 5))
    all_tr = {m: [] for m in MARGINS}
    names = ["Aug", "Sep 1-15", "Sep 16-30", "Oct 1-15", "Oct 16-31", "Nov (FINAL)"]
    for train_p, test_p in folds:
        tr_df = df[df["period"].isin(list(train_p))]
        te_df = df[df["period"] == test_p]
        model = make_model().fit(tr_df[feats], tr_df["y"])
        p = model.predict_proba(te_df[feats])[:, 1]
        y = te_df["y"].to_numpy()
        ll_m, ll_k = logloss(y, p), logloss(y, te_df["mid"].to_numpy())
        days = te_df["w"].nunique() / 96
        print(f"\n== test {names[test_p]}  ({te_df['w'].nunique()} windows, trained on {tr_df['w'].nunique()})")
        print(f"   log-loss  model {ll_m:.4f}  vs market price {ll_k:.4f}  -> "
              f"{'MODEL BETTER' if ll_m < ll_k else 'market better'} by {abs(ll_k - ll_m):.4f}")
        for m in MARGINS:
            t = trade(te_df, p, m)
            all_tr[m].append(t)
            print(f"   margin {m * 100:2.0f}c  {summary(t, days)}  missed {t.attrs['misses']}")
        if a.importance and test_p == 4:
            sample = te_df.sample(min(60000, len(te_df)), random_state=0)
            imp = permutation_importance(model, sample[feats], sample["y"], scoring="neg_log_loss",
                                         n_repeats=3, random_state=0)
            order = np.argsort(-imp.importances_mean)
            print("   permutation importance (log-loss worse by, x1e4):")
            print("   " + ", ".join(f"{feats[i]} {imp.importances_mean[i] * 1e4:.1f}" for i in order[:20]))

    print("\n== ALL DEV TEST PERIODS COMBINED" + (" (incl. November)" if a.final else ""))
    test_days = sum(df.loc[df["period"] == k, "w"].nunique() for _, k in folds) / 96
    for m in MARGINS:
        print(f"   margin {m * 100:2.0f}c  {summary(pd.concat(all_tr[m]), test_days)}")


if __name__ == "__main__":
    main()
