"""Unit tests for strategy pool v2 snapshot/outcome tracking helpers."""

from datetime import datetime, timedelta

import pytest

from worker.pool_tracking import (
    ENTRY_FILLED,
    ENTRY_NO_PRICE,
    ENTRY_PENDING,
    ENTRY_UNBUYABLE_LIMIT_UP,
    ENTRY_UNBUYABLE_SUSPENDED,
    SIGNAL_CLOSED,
    SIGNAL_OPEN,
    SIGNAL_PENDING,
    SIGNAL_UNBUYABLE,
    SNAPSHOT_VERSION,
    bars_by_date_from_frame,
    build_tracking_update,
    build_tracking_update_from_outcome,
    entry_fillability,
    forward_returns,
    initial_tracking_fields,
    net_return,
    next_trading_day,
    prev_trading_day,
    prior_window,
)
from worker.signal_metrics import compute_signal_returns


@pytest.fixture(autouse=True)
def no_mongo_calendar(monkeypatch):
    monkeypatch.setattr("worker.pool_tracking._trading_dates", lambda start, end: [])


def _weekday_dates(start: str, count: int):
    dt = datetime.strptime(start, "%Y%m%d")
    out = []
    while len(out) < count:
        if dt.weekday() < 5:
            out.append(dt.strftime("%Y%m%d"))
        dt += timedelta(days=1)
    return out


def _bars(dates, *, opens=None, closes=None, pre_close=None):
    out = {}
    opens = opens or {}
    closes = closes or {}
    for idx, date in enumerate(dates):
        prev_close = closes.get(dates[idx - 1], closes.get(date, 10.0)) if idx else 10.0
        out[date] = {
            "open": opens.get(date, closes.get(date, 10.0)),
            "high": closes.get(date, 10.0) * 1.02,
            "low": closes.get(date, 10.0) * 0.98,
            "close": closes.get(date, 10.0),
            "pre_close": pre_close.get(date, prev_close) if pre_close else prev_close,
        }
    return out


def _doc(entry_date="20260106", symbol="000001.SZ", name="平安银行", **extra):
    doc = {
        "snapshot_version": SNAPSHOT_VERSION,
        "date": "20260105",
        "signal_date": "20260105",
        "strategy": "hidden_dragon",
        "preset": "dragon_default",
        "symbol": symbol,
        "name": name,
        "entry_date": entry_date,
        "signal_close": 10.0,
        **initial_tracking_fields(),
    }
    doc.update(extra)
    return doc


def test_calendar_helpers_fall_back_to_weekdays_without_mongo():
    assert prev_trading_day("20260106") == "20260105"
    assert next_trading_day("20260109") == "20260112"
    assert prior_window("20260106", 10) == ("20251226", "20260105")


def test_entry_fillability_classifies_filled_limit_up_suspended_and_missing_open():
    bars = {
        "20260106": {"open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "pre_close": 10.0},
        "20260107": {"open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "pre_close": 10.0},
        "20260108": {"open": None, "high": None, "low": None, "close": 10.0, "pre_close": 10.0},
    }
    assert entry_fillability(bars, "20260106", "000001.SZ") == ENTRY_FILLED
    assert entry_fillability(bars, "20260107", "000001.SZ") == ENTRY_UNBUYABLE_LIMIT_UP
    assert entry_fillability(bars, "20260108", "000001.SZ") == ENTRY_NO_PRICE
    assert entry_fillability(bars, "20260109", "000001.SZ") == ENTRY_UNBUYABLE_SUSPENDED
    assert entry_fillability({"20260106": {"open": 10.5, "pre_close": 10.0}}, "20260106", "600001.SH", "ST测试") == ENTRY_UNBUYABLE_LIMIT_UP


def test_forward_returns_measured_from_entry_price_to_future_close():
    dates = _weekday_dates("20260106", 6)
    closes = {dates[0]: 10.0, dates[1]: 10.5, dates[2]: 11.0, dates[3]: 11.5, dates[4]: 12.0, dates[5]: 12.5}
    bars = _bars(dates, closes=closes)
    out = forward_returns(bars, dates[0], 10.0, horizons=(1, 3, 5, 10))
    assert out["1"] == pytest.approx(0.05)
    assert out["3"] == pytest.approx(0.15)
    assert out["5"] == pytest.approx(0.25)
    assert out["10"] is None


def test_net_return_applies_commission_transfer_and_stamp():
    expected = (11.0 * (1 - (0.0001 + 0.00001 + 0.0005))) / (10.0 * (1 + 0.0001 + 0.00001)) - 1.0
    assert net_return(10.0, 11.0) == pytest.approx(expected)
    # With quantity, the CNY 5 minimum commission applies.
    expected_qty = (1000 * 11.0 - 1000 * 11.0 * (0.0001 + 0.00001 + 0.0005)) / (1000 * 10.0 + 5.0) - 1.0
    assert net_return(10.0, 11.0, 1000) == pytest.approx(expected_qty)
    assert net_return(None, 11.0) is None
    assert net_return(0.0, 11.0) is None


def test_bars_by_date_from_frame_parses_ohlc_and_pre_close():
    import pandas as pd

    idx = pd.to_datetime(["2026-01-06", "2026-01-07"])
    frame = pd.DataFrame(
        {
            "open": [10.0, 10.2],
            "high": [10.4, 10.5],
            "low": [9.9, 10.1],
            "close": [10.2, 10.4],
            "pre_close": [10.0, 10.2],
        },
        index=idx,
    )
    bars = bars_by_date_from_frame(frame)
    assert bars["20260106"]["open"] == 10.0
    assert bars["20260107"]["pre_close"] == 10.2


def test_build_tracking_update_marks_closed_buy_at_exit_open():
    dates = _weekday_dates("20260106", 4)
    bars = _bars(
        dates,
        opens={dates[0]: 10.0, dates[1]: 10.5, dates[2]: 11.0, dates[3]: 11.2},
        closes={dates[0]: 10.2, dates[1]: 10.8, dates[2]: 11.1, dates[3]: 11.4},
    )
    trades = [
        {"datetime": f"{dates[0][:4]}-{dates[0][4:6]}-{dates[0][6:]} 09:30:00", "action": "buy", "price": 10.0, "quantity": 1000},
        {"datetime": f"{dates[2][:4]}-{dates[2][4:6]}-{dates[2][6:]} 09:30:00", "action": "sell", "price": 11.0, "quantity": 1000},
    ]
    stats = compute_signal_returns(trades, last_close=11.4, last_date=dates[-1], by_quantity=True)
    doc = _doc(entry_date=dates[0])
    update = build_tracking_update(
        doc,
        trades=trades,
        signal_stats=stats,
        bars_by_date=bars,
        last_close=11.4,
        last_date=dates[-1],
    )
    state = {**doc, **update}
    assert state["entry_status"] == ENTRY_FILLED
    assert state["entry_price"] == 10.0
    assert state["entry_quantity"] == 1000
    assert state["signal_status"] == SIGNAL_CLOSED
    assert state["signal_exit_date"] == dates[2]
    assert state["signal_exit_price"] == 11.0
    assert state["signal_return"] == pytest.approx(0.1)
    assert state["signal_return_net"] == pytest.approx(net_return(10.0, 11.0, 1000))
    assert state["forward_returns"]["1"] == pytest.approx(10.8 / 10.0 - 1.0)
    assert state["tracking_complete"] is False


def test_build_tracking_update_marks_open_buy_to_latest_close():
    dates = _weekday_dates("20260106", 3)
    bars = _bars(dates, closes={dates[0]: 10.0, dates[1]: 10.5, dates[2]: 11.0})
    trades = [{"date": dates[0], "action": "buy", "price": 10.0, "quantity": 100}]
    stats = compute_signal_returns(trades, last_close=11.0, last_date=dates[-1], by_quantity=True)
    doc = _doc(entry_date=dates[0])
    update = build_tracking_update(
        doc,
        trades=trades,
        signal_stats=stats,
        bars_by_date=bars,
        last_close=11.0,
        last_date=dates[-1],
    )
    state = {**doc, **update}
    assert state["signal_status"] == SIGNAL_OPEN
    assert state["signal_exit_date"] == dates[-1]
    assert state["signal_exit_price"] == 11.0
    assert state["signal_return"] == pytest.approx(0.1)
    assert state["tracking_complete"] is False


def test_build_tracking_update_marks_limit_up_entry_unbuyable_and_complete():
    dates = _weekday_dates("20260106", 3)
    bars = _bars(dates)
    bars[dates[0]] = {"open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "pre_close": 10.0}
    doc = _doc(entry_date=dates[0])
    update = build_tracking_update(
        doc,
        trades=[],
        signal_stats=[],
        bars_by_date=bars,
        last_close=11.0,
        last_date=dates[-1],
    )
    state = {**doc, **update}
    assert state["entry_status"] == ENTRY_UNBUYABLE_LIMIT_UP
    assert state["signal_status"] == SIGNAL_UNBUYABLE
    assert state["signal_return"] is None
    assert state["tracking_complete"] is True


def test_build_tracking_update_guards_future_and_complete_docs():
    dates = _weekday_dates("20260106", 2)
    bars = _bars(dates)
    doc = _doc(entry_date=next_trading_day(dates[-1]))
    assert build_tracking_update(doc, trades=[], signal_stats=[], bars_by_date=bars, last_close=10.0, last_date=dates[-1]) is None
    done = _doc(entry_date=dates[0], tracking_complete=True, entry_status=ENTRY_FILLED)
    assert build_tracking_update(done, trades=[], signal_stats=[], bars_by_date=bars, last_close=10.0, last_date=dates[-1]) is None


def test_build_tracking_update_returns_none_when_nothing_changed():
    dates = _weekday_dates("20260106", 2)
    bars = _bars(dates)
    trades = [{"date": dates[0], "action": "buy", "price": 10.0, "quantity": 100}]
    stats = compute_signal_returns(trades, last_close=10.0, last_date=dates[-1], by_quantity=True)
    doc = _doc(entry_date=dates[0])
    first = build_tracking_update(doc, trades=trades, signal_stats=stats, bars_by_date=bars, last_close=10.0, last_date=dates[-1])
    assert first
    doc.update(first)
    second = build_tracking_update(doc, trades=trades, signal_stats=stats, bars_by_date=bars, last_close=10.0, last_date=dates[-1])
    assert second is None


def test_build_tracking_update_from_outcome_closed_and_open():
    dates = _weekday_dates("20260106", 4)
    bars = _bars(dates, opens={dates[0]: 10.0, dates[2]: 11.0}, closes={dates[0]: 10.1, dates[1]: 10.5, dates[2]: 11.1, dates[3]: 11.2})
    doc = _doc(entry_date=dates[0])
    closed = build_tracking_update_from_outcome(
        doc,
        exit_date=dates[2],
        exit_price=11.0,
        closed=True,
        quantity=0,
        bars_by_date=bars,
        last_close=11.2,
        last_date=dates[-1],
    )
    closed_state = {**doc, **closed}
    assert closed_state["signal_status"] == SIGNAL_CLOSED
    assert closed_state["signal_exit_date"] == dates[2]
    assert closed_state["signal_return"] == pytest.approx(0.1)
    assert closed_state["entry_quantity"] == 0

    open_ = build_tracking_update_from_outcome(
        doc,
        closed=False,
        bars_by_date=bars,
        last_close=11.2,
        last_date=dates[-1],
    )
    open_state = {**doc, **open_}
    assert open_state["signal_status"] == SIGNAL_OPEN
    assert open_state["signal_exit_date"] == dates[-1]
    assert open_state["signal_return"] == pytest.approx(0.12)


def test_initial_tracking_fields_are_pending():
    fields = initial_tracking_fields()
    assert fields["entry_status"] == ENTRY_PENDING
    assert fields["signal_status"] == SIGNAL_PENDING
    assert fields["tracking_complete"] is False
    assert set(fields["forward_returns"]) == {"1", "3", "5", "10", "20"}
