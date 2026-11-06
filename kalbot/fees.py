"""Kalshi trading fees.

VERIFY against Kalshi's current fee schedule before trusting any backtest that
uses these numbers: https://kalshi.com/docs/kalshi-fee-schedule.pdf
Rates change, and they vary by series (some series DO charge makers).
"""

import math

TAKER_RATE = 0.07
MAKER_RATE = 0.0  # 0 on KXBTC15M; other series charge ~0.0175/contract.


def taker_fee(contracts: float, price: float, rate: float = TAKER_RATE) -> float:
    """ceil-to-the-cent(rate * C * P * (1-P)), charged per order.

    `contracts` may be fractional -- Kalshi fills sub-contract sizes (count_fp).
    `price` is dollars per contract in [0, 1].
    """
    raw = rate * contracts * price * (1.0 - price)
    # round() first: 0.07*100*0.5*0.5 is 1.7500000000000002 in binary float,
    # and a naive ceil would bill 1.76.
    return math.ceil(round(raw * 100, 9)) / 100


def maker_fee(contracts: float, price: float, rate: float = MAKER_RATE) -> float:
    """Resting-order fee. Free on KXBTC15M; pass `rate` for series that charge."""
    if rate == 0.0:
        return 0.0
    return math.ceil(round(rate * contracts * 100, 9)) / 100
