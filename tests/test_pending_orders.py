"""Unit tests for extracting pending final-bar orders from Backtrader."""

from types import SimpleNamespace

import backtrader as bt
import pandas as pd

from worker.simple_backtest_runner import SimpleBacktestRunner


class _FakeOrder:
    def __init__(self, status, *, buy=True, size=1000, ref=7):
        self.status = status
        self._buy = buy
        self.size = size
        self.ref = ref

    def isbuy(self):
        return self._buy


def test_extract_pending_orders_keeps_only_unfilled_buy_and_sell():
    cerebro = SimpleNamespace(
        broker=SimpleNamespace(
            orders=[
                _FakeOrder(bt.Order.Submitted, buy=True, size=1000, ref=1),
                _FakeOrder(bt.Order.Accepted, buy=False, size=-500, ref=2),
                _FakeOrder(bt.Order.Completed, buy=True, size=1000, ref=3),
                _FakeOrder(bt.Order.Canceled, buy=True, size=1000, ref=4),
            ]
        )
    )
    last_bar = {"last_date": "20260612", "last_close": 10.5}
    pending = SimpleBacktestRunner._extract_pending_orders(cerebro, last_bar)
    assert pending == [
        {
            "action": "buy",
            "quantity": 1000,
            "signal_date": "20260612",
            "signal_price": 10.5,
            "order_ref": 1,
        },
        {
            "action": "sell",
            "quantity": 500,
            "signal_date": "20260612",
            "signal_price": 10.5,
            "order_ref": 2,
        },
    ]


def test_last_bar_summary_reads_last_close_and_date():
    frame = pd.DataFrame(
        {"close": [9.8, 10.2]},
        index=pd.to_datetime(["2026-06-11", "2026-06-12"]),
    )
    assert SimpleBacktestRunner._last_bar_summary(frame) == {
        "last_close": 10.2,
        "last_date": "20260612",
    }
    assert SimpleBacktestRunner._last_bar_summary(None) == {}
