"""Unit tests for per-signal return metrics (strategy pool left table)."""

import pytest

from worker.signal_metrics import compute_signal_returns


def _trade(action, date, price, quantity=100):
    return {
        "datetime": f"{date[:4]}-{date[4:6]}-{date[6:8]} 15:00:00",
        "action": action,
        "price": price,
        "quantity": quantity,
    }


def test_closed_round_uses_buy_and_sell_fill_prices():
    trades = [
        _trade("buy", "20260105", 10.0),
        _trade("sell", "20260112", 12.0),
    ]
    stats = compute_signal_returns(trades, last_close=13.0, last_date="20260120")
    assert stats[1] is None
    assert stats[0]["signal_return"] == pytest.approx(0.2)
    assert stats[0]["signal_status"] == "closed"
    assert stats[0]["signal_exit_date"] == "20260112"


def test_open_buy_marks_to_latest_close():
    trades = [_trade("buy", "20260105", 10.0)]
    stats = compute_signal_returns(trades, last_close=11.0, last_date="20260120")
    assert stats[0]["signal_return"] == pytest.approx(0.1)
    assert stats[0]["signal_status"] == "open"
    assert stats[0]["signal_exit_date"] == "20260120"


def test_pyramided_buys_allocate_sell_fifo_by_quantity():
    trades = [
        _trade("buy", "20260105", 10.0, quantity=100),
        _trade("buy", "20260106", 11.0, quantity=100),
        _trade("sell", "20260112", 12.0, quantity=200),
    ]
    stats = compute_signal_returns(trades)
    assert stats[0]["signal_return"] == pytest.approx(0.2)
    assert stats[1]["signal_return"] == pytest.approx(12.0 / 11.0 - 1.0)
    assert stats[0]["signal_status"] == stats[1]["signal_status"] == "closed"


def test_partial_sell_blends_realized_and_latest_close():
    trades = [
        _trade("buy", "20260105", 10.0, quantity=100),
        _trade("sell", "20260112", 12.0, quantity=40),
    ]
    stats = compute_signal_returns(trades, last_close=11.0, last_date="20260120")
    expected = (40 * 12.0 + 60 * 11.0) / 100.0 / 10.0 - 1.0
    assert stats[0]["signal_return"] == pytest.approx(expected)
    assert stats[0]["signal_status"] == "open"
    assert stats[0]["signal_exit_date"] == "20260120"


def test_event_mode_handles_zero_quantity_k_regime_trades():
    trades = [
        {"date": "20260105", "action": "BUY", "price": 10.0, "quantity": 0},
        {"date": "20260112", "action": "SELL", "price": 12.0, "quantity": 0},
        {"date": "20260115", "action": "BUY", "price": 13.0, "quantity": 0},
    ]
    stats = compute_signal_returns(
        trades,
        last_close=14.0,
        last_date="20260120",
        by_quantity=False,
    )
    assert stats[0]["signal_return"] == pytest.approx(0.2)
    assert stats[0]["signal_status"] == "closed"
    assert stats[0]["signal_exit_date"] == "20260112"
    assert stats[2]["signal_return"] == pytest.approx(14.0 / 13.0 - 1.0)
    assert stats[2]["signal_status"] == "open"
    assert stats[2]["signal_exit_date"] == "20260120"


def test_open_buy_without_latest_close_keeps_status_and_null_return():
    trades = [_trade("buy", "20260105", 10.0)]
    stats = compute_signal_returns(trades)
    assert stats[0]["signal_return"] is None
    assert stats[0]["signal_status"] == "open"
