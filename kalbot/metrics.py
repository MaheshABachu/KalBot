"""Summary statistics for a set of backtested trades."""

from __future__ import annotations

import numpy as np
import pandas as pd

MIN_TRADES = 100  # below this, treat every number here as noise

# summarize() expects one row per completed trade:
#   price     entry price, $/contract (0-1)
#   payout    $/contract received at exit (1.0 or 0.0 if held to settlement)
#   contracts size filled (may be fractional)
#   fee       total $ fee for the trade


def summarize(trades_df: pd.DataFrame, bankroll: float = 100.0) -> dict:
    """Performance of a trade set, sized at a fixed 1% of `bankroll` per trade.

    Returns are per-trade on capital at risk, so a $1 stake on a 97c favorite
    and a $1 stake on a 50c coinflip are compared on equal footing.
    """
    n = len(trades_df)
    if n == 0:
        return {"trades": 0, "win_rate": np.nan, "breakeven_win_rate": np.nan,
                "avg_return": np.nan, "total_pnl": 0.0, "pnl_as_sized": 0.0,
                "max_drawdown": 0.0, "worst_loss": 0.0, "longest_losing_streak": 0,
                "unreliable": True}

    price = trades_df["price"].to_numpy(float)
    payout = trades_df["payout"].to_numpy(float)
    contracts = trades_df["contracts"].to_numpy(float)
    fee = trades_df["fee"].to_numpy(float)

    pnl = contracts * (payout - price) - fee
    cost = contracts * price
    ret = np.divide(pnl, cost, out=np.zeros_like(pnl), where=cost > 0)

    # A binary at price p needs p of the payout to break even, plus fees.
    fee_per_contract = np.divide(fee, contracts, out=np.zeros_like(fee), where=contracts > 0)
    breakeven = float(price.mean() + fee_per_contract.mean())

    stake = bankroll / 100.0
    equity = bankroll + np.cumsum(stake * ret)
    drawdown = np.maximum.accumulate(np.concatenate(([bankroll], equity))) - np.concatenate(([bankroll], equity))

    losing = pnl < 0
    streak = longest = 0
    for is_loss in losing:
        streak = streak + 1 if is_loss else 0
        longest = max(longest, streak)

    return {
        "trades": n,
        "win_rate": float((pnl > 0).mean()),
        "breakeven_win_rate": breakeven,
        "avg_return": float(ret.mean()),
        "total_pnl": float(stake * ret.sum()),
        "pnl_as_sized": float(pnl.sum()),
        "max_drawdown": float(drawdown.max()),
        "worst_loss": float(stake * ret.min()),
        "longest_losing_streak": int(longest),
        "unreliable": n < MIN_TRADES,
    }
