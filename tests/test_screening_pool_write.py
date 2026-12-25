"""Unit tests for strategy_stock_pool_v2 snapshot + outcome tracking writes.

No real Mongo is touched: the data loader, backtest runner, and collections
are all faked, so these run under `pytest -m "not integration"` in CI.
"""

from argparse import Namespace
from types import SimpleNamespace

import pandas as pd
import pytest

import daily_full_market_screening as d
from worker.pool_tracking import (
    ENTRY_PENDING,
    ENTRY_FILLED,
    POOL_COLLECTION_V2,
    SIGNAL_CLOSED,
    SIGNAL_PENDING,
    SNAPSHOT_VERSION,
    initial_tracking_fields,
    next_trading_day,
    prev_trading_day,
    prior_window,
)

END_DATE = "20260612"  # Friday


@pytest.fixture(autouse=True)
def no_mongo_calendar(monkeypatch):
    monkeypatch.setattr("worker.pool_tracking._trading_dates", lambda start, end: [])


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.ops = []  # [(filter, update), ...]
        self.indexes = []

    @staticmethod
    def _matches(doc, filt):
        for key, value in (filt or {}).items():
            if isinstance(value, dict):
                continue
            if doc.get(key) != value:
                return False
        return True

    def update_one(self, filt, update, upsert=False):
        self.ops.append((dict(filt), update))
        existing = [doc for doc in self.docs if self._matches(doc, filt)]
        if "$setOnInsert" in update:
            if existing:
                return SimpleNamespace(upserted_id=None)
            if upsert:
                self.docs.append({**filt, **update["$setOnInsert"]})
                return SimpleNamespace(upserted_id="fake")
            return SimpleNamespace(upserted_id=None)
        payload = update.get("$set", {})
        if existing:
            for doc in existing:
                doc.update(payload)
            return SimpleNamespace(upserted_id=None)
        if upsert:
            self.docs.append({**filt, **payload})
            return SimpleNamespace(upserted_id="fake")
        return SimpleNamespace(upserted_id=None)

    def find(self, query=None, projection=None):
        return [dict(doc) for doc in self.docs if self._matches(doc, query or {})]

    def create_index(self, keys, **kwargs):  # noqa: D102
        self.indexes.append(keys)


class FakeLoader:
    def __init__(self, symbols):
        self.symbols = symbols
        self.info_coll = SimpleNamespace(distinct=lambda field: sorted(self.symbols))

    def fetch_names(self, symbols):
        return {s: "name_" + s for s in symbols}


class FakeRunner:
    def __init__(self, results_by_symbol, builder=None, errors_by_symbol=None):
        self.results = results_by_symbol
        self.builder = builder
        self.errors = errors_by_symbol or {}
        self.calls = []
        self.call_counts = {}
        self._last_price_frame = None

    def run_backtest(self, **kwargs):
        self.calls.append(dict(kwargs))
        sym = kwargs["symbol"]
        self.call_counts[sym] = self.call_counts.get(sym, 0) + 1
        if sym in self.errors:
            raise self.errors[sym]
        if self.call_counts[sym] == 1:
            result = dict(self.results[sym])
            result.setdefault("pending_orders", [])
            self._last_price_frame = result.pop("_price_frame", None)
            return result
        # Subsequent calls are prior-window as-of backtests.
        prior = (self.builder or {}).get(sym, {})
        return {
            "trades": [],
            "metrics": prior,
            "last_close": None,
            "last_date": None,
            "pending_orders": [],
        }


def make_args(**overrides):
    base = dict(
        strategy_key="hidden_dragon",
        preset="dragon_default",
        days_back=180,
        initial_cash=1_000_000,
        limit_symbols=0,
        universe_index="",
        dry_run=False,
        sync_all=False,
        log_level="INFO",
        min_win_rate=0.50,
        min_trades=3,
        min_return=0.03,
    )
    base.update(overrides)
    return Namespace(**base)


def make_trade(dt, action, price=10.0, pnl=0.0, quantity=100):
    return {
        "datetime": dt,
        "action": action,
        "price": price,
        "quantity": quantity,
        "pnl": pnl,
        "cumulative_pnl": pnl,
    }


def make_pending(action="buy", signal_date=END_DATE, signal_price=10.2, quantity=1000):
    return {
        "action": action,
        "quantity": quantity,
        "signal_date": signal_date,
        "signal_price": signal_price,
        "order_ref": 1,
    }


def make_frame(rows):
    """rows: [(YYYYMMDD, open, high, low, close, pre_close)]."""
    records = []
    index = []
    for stamp, open_, high, low, close, pre_close in rows:
        index.append(pd.Timestamp(stamp))
        records.append(
            {
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "pre_close": pre_close,
            }
        )
    frame = pd.DataFrame(records, index=index)
    return frame


def make_results(trades=None, pending_orders=None, metrics=None, **extra):
    out = {
        "trades": trades or [],
        "pending_orders": pending_orders or [],
        "metrics": metrics
        or {
            "win_rate": 0.6,
            "total_trades": 5,
            "total_return": 0.08,
            "sharpe_ratio": 1.2,
            "max_drawdown": 0.15,
            "calmar_ratio": 0.9,
        },
    }
    out.update(extra)
    return out


def run_screening(monkeypatch, args, results, builder=None, errors=None, existing_pool=None):
    pool_coll = FakeCollection(existing_pool)
    hist_coll = FakeCollection()
    db = {POOL_COLLECTION_V2: pool_coll, "strategy_trade_history": hist_coll}
    runner = FakeRunner(results, builder=builder, errors_by_symbol=errors)
    args = Namespace(**vars(args))

    monkeypatch.setattr(d, "_parse_args", lambda: args)
    monkeypatch.setattr(d, "_get_date_range", lambda days: ("20260101", END_DATE))
    monkeypatch.setattr(d, "_get_results_db", lambda: db)
    monkeypatch.setattr(d, "get_data_db", lambda *a, **k: None)
    monkeypatch.setattr(
        d,
        "StockPriceDataAccess",
        lambda *a, **k: FakeLoader(list(results.keys())),
    )
    monkeypatch.setattr(d, "SimpleBacktestRunner", lambda: runner)
    monkeypatch.setattr("quant_strategies.strategy_params.get_preset", lambda name: None)

    d.main()
    return pool_coll, hist_coll, runner


PRIOR = {
    "total_return": 0.08,
    "win_rate": 0.6,
    "total_trades": 5,
    "sharpe_ratio": 1.2,
    "max_drawdown": 0.15,
    "calmar_ratio": 0.9,
}


def test_pending_buy_writes_frozen_v2_snapshot_and_prior_metrics(monkeypatch):
    frame = make_frame([(END_DATE, 10.0, 10.5, 9.8, 10.3, 10.0)])
    results = {
        "000001.SZ": make_results(
            pending_orders=[make_pending()],
            last_close=10.3,
            last_date=END_DATE,
            _price_frame=frame,
        )
    }
    pool, hist, runner = run_screening(monkeypatch, make_args(), results, builder={"000001.SZ": PRIOR})

    assert len(pool.docs) == 1
    doc = pool.docs[0]
    assert doc["snapshot_version"] == SNAPSHOT_VERSION
    assert doc["date"] == END_DATE
    assert doc["signal_date"] == END_DATE
    assert doc["entry_date"] == next_trading_day(END_DATE) == "20260615"
    assert doc["symbol"] == "000001.SZ"
    assert doc["strategy"] == "hidden_dragon"
    assert doc["preset"] == "dragon_default"
    assert doc["action"] == "BUY"
    assert doc["signal_close"] == 10.2
    assert doc["prior_return"] == pytest.approx(0.08)
    assert doc["prior_win_rate"] == pytest.approx(0.6)
    assert doc["prior_total_trades"] == 5
    assert doc["prior_sharpe_ratio"] == pytest.approx(1.2)
    assert doc["prior_calmar_ratio"] == pytest.approx(0.9)
    expected_start, expected_end = prior_window(END_DATE, 180)
    assert doc["prior_window_start"] == expected_start
    assert doc["prior_window_end"] == expected_end
    assert doc["metrics_scope"] == "prior_to_signal"
    assert doc["qualified"] is True
    assert doc["entry_status"] == ENTRY_PENDING
    assert doc["signal_status"] == SIGNAL_PENDING
    assert doc["tracking_complete"] is False
    assert set(doc["forward_returns"]) == {"1", "3", "5", "10", "20"}

    # Main run plus one prior-window as-of run ending before the signal bar.
    assert runner.calls[0]["end_date"] == END_DATE
    assert runner.calls[1]["end_date"] == prev_trading_day(END_DATE)
    assert runner.calls[1]["start_date"] == expected_start

    assert len(hist.docs) == 0


def test_snapshot_is_immutable_when_key_already_exists(monkeypatch):
    existing = {
        "snapshot_version": SNAPSHOT_VERSION,
        "date": END_DATE,
        "signal_date": END_DATE,
        "strategy": "hidden_dragon",
        "preset": "dragon_default",
        "symbol": "000001.SZ",
        "name": "old",
        "entry_date": next_trading_day(END_DATE),
        "prior_return": 0.5,
        "qualified": True,
        **initial_tracking_fields(),
        "marker": "keep",
    }
    results = {"000001.SZ": make_results(pending_orders=[make_pending()], last_date=END_DATE)}
    pool, _, _ = run_screening(
        monkeypatch,
        make_args(),
        results,
        builder={"000001.SZ": PRIOR},
        existing_pool=[existing],
    )
    assert len(pool.docs) == 1
    assert pool.docs[0]["prior_return"] == 0.5
    assert pool.docs[0]["marker"] == "keep"
    assert pool.docs[0]["name"] == "old"


def test_insufficient_prior_trades_marks_not_qualified_and_logs_reason(monkeypatch, caplog):
    results = {"000002.SZ": make_results(pending_orders=[make_pending()], last_date=END_DATE)}
    prior = {"total_return": 0.5, "win_rate": 1.0, "total_trades": 1}
    with caplog.at_level("INFO", logger="daily_full_market_screening"):
        pool, _, _ = run_screening(monkeypatch, make_args(), results, builder={"000002.SZ": prior})
    assert pool.docs[0]["qualified"] is False
    messages = [r.message for r in caplog.records if r.message.startswith("[NOT_QUALIFIED]")]
    assert messages and "trades=1<3" in messages[0]


def test_low_win_rate_and_low_return_are_not_qualified(monkeypatch):
    results = {
        "000003.SZ": make_results(pending_orders=[make_pending()], last_date=END_DATE),
        "000004.SZ": make_results(pending_orders=[make_pending()], last_date=END_DATE),
    }
    builder = {
        "000003.SZ": {"total_return": 0.5, "win_rate": 0.2, "total_trades": 5},
        "000004.SZ": {"total_return": 0.01, "win_rate": 0.8, "total_trades": 5},
    }
    pool, _, _ = run_screening(monkeypatch, make_args(), results, builder=builder)
    by_symbol = {doc["symbol"]: doc for doc in pool.docs}
    assert by_symbol["000003.SZ"]["qualified"] is False
    assert by_symbol["000004.SZ"]["qualified"] is False


def test_pending_sell_or_no_trades_writes_nothing(monkeypatch):
    results = {
        "000005.SZ": make_results(pending_orders=[make_pending(action="sell")], last_date=END_DATE),
        "000006.SZ": make_results(last_date=END_DATE),
    }
    pool, hist, _ = run_screening(monkeypatch, make_args(), results)
    assert pool.docs == []
    assert hist.docs == []


def test_sell_only_trade_writes_history_not_pool(monkeypatch):
    results = {
        "000007.SZ": make_results(
            trades=[make_trade("20260601 11:00:00", "sell")],
            last_date=END_DATE,
        )
    }
    pool, hist, _ = run_screening(monkeypatch, make_args(), results)
    assert pool.docs == []
    assert len(hist.docs) == 1
    assert hist.docs[0]["action"] == "SELL"
    for downstream_field in ("hist_return", "hist_win_rate", "hist_total_trades", "qualified"):
        assert downstream_field not in hist.docs[0]


def test_dry_run_writes_nothing(monkeypatch):
    results = {
        "000008.SZ": make_results(
            trades=[make_trade(f"{END_DATE} 10:00:00", "buy")],
            pending_orders=[make_pending()],
            last_date=END_DATE,
        )
    }
    pool, hist, _ = run_screening(monkeypatch, make_args(dry_run=True), results, builder={"000008.SZ": PRIOR})
    assert pool.docs == []
    assert hist.docs == []
    assert len(pool.ops) == 0 and len(hist.ops) == 0


def test_tracking_updates_existing_v2_doc_for_closed_signal(monkeypatch):
    signal_date = "20260610"
    entry_date = "20260611"
    doc = {
        "snapshot_version": SNAPSHOT_VERSION,
        "date": signal_date,
        "signal_date": signal_date,
        "strategy": "hidden_dragon",
        "preset": "dragon_default",
        "symbol": "000009.SZ",
        "name": "name_000009.SZ",
        "entry_date": entry_date,
        "signal_close": 10.0,
        **initial_tracking_fields(),
    }
    frame = make_frame(
        [
            (entry_date, 10.0, 10.6, 9.9, 10.4, 10.0),
            (END_DATE, 11.0, 11.2, 10.8, 11.1, 10.4),
        ]
    )
    results = {
        "000009.SZ": make_results(
            trades=[
                make_trade(f"{entry_date[:4]}-{entry_date[4:6]}-{entry_date[6:]} 09:30:00", "buy", price=10.0, quantity=1000),
                make_trade(f"{END_DATE[:4]}-{END_DATE[4:6]}-{END_DATE[6:]} 09:30:00", "sell", price=11.0, quantity=1000),
            ],
            last_close=11.1,
            last_date=END_DATE,
            _price_frame=frame,
        )
    }
    pool, _, _ = run_screening(
        monkeypatch, make_args(), results, existing_pool=[doc]
    )
    updated = pool.docs[0]
    assert updated["date"] == signal_date
    assert updated["entry_status"] == ENTRY_FILLED
    assert updated["entry_price"] == 10.0
    assert updated["entry_quantity"] == 1000
    assert updated["signal_status"] == SIGNAL_CLOSED
    assert updated["signal_exit_date"] == END_DATE
    assert updated["signal_exit_price"] == 11.0
    assert updated["signal_return"] == pytest.approx(0.1)


def test_not_qualified_reason_log_and_candidates_counters(monkeypatch, caplog):
    results = {
        "000010.SZ": make_results(pending_orders=[make_pending()], last_date=END_DATE),
        "000011.SZ": make_results(pending_orders=[make_pending()], last_date=END_DATE),
        "000012.SZ": make_results(pending_orders=[make_pending(signal_date="20260301")], last_date=END_DATE),
    }
    builder = {
        "000010.SZ": PRIOR,
        "000011.SZ": {"total_return": 0.5, "win_rate": 0.1, "total_trades": 1},
        "000012.SZ": PRIOR,
    }
    with caplog.at_level("INFO", logger="daily_full_market_screening"):
        pool, _, _ = run_screening(monkeypatch, make_args(), results, builder=builder)
    assert len(pool.docs) == 3
    summary = [r.message for r in caplog.records if r.message.startswith("Screening done")]
    assert summary
    assert "candidates=2" in summary[-1]
    assert "qualified=1" in summary[-1]
    assert "not_qualified=1" in summary[-1]
    not_qualified = [r.message for r in caplog.records if r.message.startswith("[NOT_QUALIFIED]")]
    assert not_qualified and "trades=1<3" in not_qualified[0]


def test_no_data_valueerror_and_unexpected_exception_counters(monkeypatch, caplog):
    results = {
        "000015.SZ": make_results(last_date=END_DATE),
        "000016.SZ": make_results(last_date=END_DATE),
    }
    errors = {
        "000015.SZ": ValueError("No data found"),
        "000016.SZ": RuntimeError("boom"),
    }
    with caplog.at_level("INFO", logger="daily_full_market_screening"):
        pool, hist, _ = run_screening(monkeypatch, make_args(), results, errors=errors)
    assert pool.docs == [] and hist.docs == []
    summary = [r.message for r in caplog.records if r.message.startswith("Screening done")]
    assert "skipped_no_data=1" in summary[-1]
    assert "errors=1" in summary[-1]


def test_ensure_indexes_created_on_v2_collection(monkeypatch):
    results = {"000017.SZ": make_results(pending_orders=[make_pending()], last_date=END_DATE)}
    pool, hist, _ = run_screening(monkeypatch, make_args(), results, builder={"000017.SZ": PRIOR})
    assert [("date", 1), ("strategy", 1), ("preset", 1)] in pool.indexes
    assert [("preset", 1), ("date", -1)] in pool.indexes
    assert [("symbol", 1), ("strategy", 1), ("preset", 1), ("date", 1)] in pool.indexes
    assert [("strategy", 1), ("preset", 1), ("entry_date", 1)] in pool.indexes
    assert hist.indexes == [[("symbol", 1), ("strategy", 1), ("preset", 1), ("datetime", 1)]]


def test_arg_defaults_match_production_thresholds(monkeypatch):
    for name in ("SCREENING_MIN_WIN_RATE", "SCREENING_MIN_TRADES", "SCREENING_MIN_RETURN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.argv", ["prog"])
    args = d._parse_args()
    assert args.min_win_rate == 0.50
    assert args.min_trades == 3
    assert args.min_return == 0.03
