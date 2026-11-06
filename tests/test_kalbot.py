import pandas as pd
import pytest

from kalbot import data, fees, metrics


# ---------------------------------------------------------------- fees
@pytest.mark.parametrize("contracts,price,expected", [
    (1, 0.50, 0.02),      # 0.0175 rounds up to a cent
    (100, 0.50, 1.75),    # exact in decimal; must not round up to 1.76
    (1, 0.99, 0.01),      # 0.000693 -> the minimum charge is a cent
    (0.05, 0.50, 0.01),   # fractional size still pays a whole cent
    (1, 1.00, 0.00),      # no fee at the bounds
    (1, 0.00, 0.00),
    (10, 0.95, 0.04),     # 0.07*10*0.95*0.05 = 0.03325
])
def test_taker_fee(contracts, price, expected):
    assert fees.taker_fee(contracts, price) == pytest.approx(expected)


def test_maker_fee_is_free_by_default_and_configurable():
    assert fees.maker_fee(1000, 0.5) == 0.0
    assert fees.maker_fee(100, 0.5, rate=0.0175) == pytest.approx(1.75)


# ----------------------------------------------------------- pagination
def _fake_api(pages):
    """Returns (_get stand-in, list of cursors it was called with)."""
    seen = []

    def _get(path, params, retries=6):
        seen.append(params.get("cursor"))
        return pages[len(seen) - 1]

    return _get, seen


def test_paginate_follows_cursor_to_the_end(monkeypatch):
    _get, seen = _fake_api([
        {"trades": [{"id": 1}, {"id": 2}], "cursor": "c1"},
        {"trades": [{"id": 3}], "cursor": "c2"},
        {"trades": [], "cursor": ""},
    ])
    monkeypatch.setattr(data, "_get", _get)
    assert data.paginate("/markets/trades", "trades", {"ticker": "T"}) == [
        {"id": 1}, {"id": 2}, {"id": 3}]
    assert seen == [None, "c1", "c2"]


def test_paginate_stops_without_a_cursor(monkeypatch):
    _get, seen = _fake_api([{"trades": [{"id": 1}]}])
    monkeypatch.setattr(data, "_get", _get)
    assert len(data.paginate("/markets/trades", "trades", {})) == 1
    assert seen == [None]


def test_paginate_stops_on_a_repeated_cursor(monkeypatch):
    """A server that keeps handing back the same cursor must not loop forever."""
    _get, seen = _fake_api([{"trades": [{"id": 1}], "cursor": "same"}] * 5)
    monkeypatch.setattr(data, "_get", _get)
    assert len(data.paginate("/markets/trades", "trades", {})) == 2
    assert seen == [None, "same"]


def test_load_trades_maps_api_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data, "paginate", lambda *a, **k: [
        {"created_time": "2026-11-06T19:59:59.310034Z", "yes_price_dollars": "0.9990",
         "no_price_dollars": "0.0010", "count_fp": "4579.77", "taker_side": "no",
         "is_block_trade": False},
        {"created_time": "2026-11-06T19:58:00Z", "yes_price_dollars": "0.5000",
         "no_price_dollars": "0.5000", "count_fp": "0.05", "taker_side": "yes",
         "is_block_trade": True},
    ])
    df = data.load_trades("KXBTC15M-TEST")
    assert list(df["yes_price"]) == [0.5, 0.999]  # sorted oldest first
    assert list(df["count"]) == [0.05, 4579.77]
    assert list(df["is_block_trade"]) == [True, False]
    assert str(df["ts"].dtype).endswith("UTC]")
    assert (tmp_path / "trades" / "KXBTC15M-TEST.parquet").exists()


def test_load_trades_uses_the_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data, "paginate", lambda *a, **k: [
        {"created_time": "2026-11-06T19:58:00Z", "yes_price_dollars": "0.5",
         "no_price_dollars": "0.5", "count_fp": "1", "taker_side": "yes"}])
    data.load_trades("CACHED")

    def boom(*a, **k):
        raise AssertionError("hit the network on a cached market")

    monkeypatch.setattr(data, "paginate", boom)
    assert len(data.load_trades("CACHED")) == 1


# -------------------------------------------------------------- metrics
def _trades(outcomes, price=0.95, fee=0.01):
    return pd.DataFrame([{"price": price, "payout": float(o), "contracts": 1.0, "fee": fee}
                         for o in outcomes])


def test_summarize_empty():
    out = metrics.summarize(_trades([]))
    assert out["trades"] == 0 and out["unreliable"]


def test_summarize_favorite_that_loses_to_fees():
    # 95c favorite winning 90% of the time: breakeven is 0.95 + 0.01 = 0.96
    out = metrics.summarize(_trades([1] * 9 + [0]))
    assert out["trades"] == 10
    assert out["win_rate"] == pytest.approx(0.9)
    assert out["breakeven_win_rate"] == pytest.approx(0.96)
    assert out["pnl_as_sized"] == pytest.approx(9 * 0.04 - 1 * 0.96)
    assert out["avg_return"] < 0
    assert out["unreliable"] is True


def test_summarize_drawdown_and_streak():
    out = metrics.summarize(_trades([1, 0, 0, 0, 1, 0, 1]), bankroll=100.0)
    assert out["longest_losing_streak"] == 3
    # worst single trade: lose the 95c stake plus the fee, on a $1 stake
    assert out["worst_loss"] == pytest.approx(-0.96 / 0.95)
    # peak is after trade 1, trough after trade 6: 4 losses net of 1 win between them
    assert out["max_drawdown"] == pytest.approx((4 * 0.96 - 1 * 0.04) / 0.95, rel=1e-9)


def test_summarize_flags_small_samples():
    assert metrics.summarize(_trades([1] * 99))["unreliable"] is True
    assert metrics.summarize(_trades([1] * 100))["unreliable"] is False


def test_load_trades_since_sends_min_ts(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    captured = {}

    def fake_paginate(path, key, params, **kw):
        captured.update(params)
        return [{"created_time": "2026-11-06T19:57:00Z", "yes_price_dollars": "0.9",
                 "no_price_dollars": "0.1", "count_fp": "1", "taker_side": "yes"}]

    monkeypatch.setattr(data, "paginate", fake_paginate)
    since = datetime(2026, 11, 6, 19, 55, tzinfo=timezone.utc)
    data.load_trades("WINDOWED", since)
    assert captured["min_ts"] == int(since.timestamp())
    assert (tmp_path / "trades" / f"WINDOWED_from{int(since.timestamp())}.parquet").exists()


def test_load_trades_slices_a_cached_full_tape(monkeypatch, tmp_path):
    """A full tape already on disk covers any window -- don't re-download it."""
    from datetime import datetime, timezone
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data, "paginate", lambda *a, **k: [
        {"created_time": f"2026-11-06T19:5{m}:00Z", "yes_price_dollars": "0.9",
         "no_price_dollars": "0.1", "count_fp": "1", "taker_side": "yes"} for m in (3, 6, 9)])
    data.load_trades("FULL")

    def boom(*a, **k):
        raise AssertionError("re-downloaded a window already covered by the full tape")

    monkeypatch.setattr(data, "paginate", boom)
    windowed = data.load_trades("FULL", datetime(2026, 11, 6, 19, 55, tzinfo=timezone.utc))
    assert len(windowed) == 2  # 19:56 and 19:59, not 19:53


def test_load_trades_falls_back_to_a_cached_window(monkeypatch, tmp_path, capsys):
    """Asking for the full tape must not silently re-download ~47 pages/market."""
    from datetime import datetime, timezone
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data, "paginate", lambda *a, **k: [
        {"created_time": "2026-11-06T19:57:00Z", "yes_price_dollars": "0.9",
         "no_price_dollars": "0.1", "count_fp": "1", "taker_side": "yes"}])
    data.load_trades("W", datetime(2026, 11, 6, 19, 55, tzinfo=timezone.utc))

    def boom(*a, **k):
        raise AssertionError("re-downloaded the full tape instead of using the window")

    monkeypatch.setattr(data, "paginate", boom)
    assert len(data.load_trades("W")) == 1
    assert "no full tape cached" in capsys.readouterr().err
