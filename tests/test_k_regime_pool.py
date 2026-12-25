from datetime import datetime, timedelta
from pathlib import Path

import pytest

from worker.k_regime_pool import (
    DEFAULT_PRESET,
    STRATEGY_KEY,
    bars_map_from_rows,
    build_history_docs,
    build_pool_snapshots,
    compute_path_metrics,
    evaluate_bars,
    is_st_name,
    prior_metrics_for_signal,
    recent_bars_by_date,
    reconstruct_schedule,
    select_universe,
    tracking_update_for_signal,
    trades_from_schedule,
)
from worker.pool_tracking import (
    ENTRY_FILLED,
    ENTRY_PENDING,
    SIGNAL_CLOSED,
    SIGNAL_PENDING,
    SNAPSHOT_VERSION,
)


@pytest.fixture(autouse=True)
def no_mongo_calendar(monkeypatch):
    monkeypatch.setattr("worker.pool_tracking._trading_dates", lambda start, end: [])


def _rows(start: str, closes, *, vol=1_000_000.0, high_pad=0.01, low_pad=0.01):
    dt = datetime.strptime(start, "%Y%m%d")
    rows = []
    for idx, close in enumerate(closes):
        trade_date = (dt + timedelta(days=idx)).strftime("%Y%m%d")
        rows.append(
            {
                "trade_date": trade_date,
                "open": close,
                "high": close * (1.0 + high_pad),
                "low": close * (1.0 - low_pad),
                "close": close,
                "pre_close": closes[idx - 1] if idx else close,
                "vol": vol,
                "volume": vol,
            }
        )
    return rows


def _weekday_rows(start: str, closes, opens=None):
    dt = datetime.strptime(start, "%Y%m%d")
    rows = []
    idx = 0
    while len(rows) < len(closes):
        if dt.weekday() < 5:
            close = closes[len(rows)]
            stamp = dt.strftime("%Y%m%d")
            rows.append(
                {
                    "trade_date": stamp,
                    "open": (opens or {}).get(stamp, close),
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "pre_close": closes[len(rows) - 1] if rows else close,
                    "vol": 1_000_000.0,
                    "volume": 1_000_000.0,
                }
            )
        dt += timedelta(days=1)
    return rows


def test_is_st_name_catches_prefix_variants():
    assert is_st_name("*ST宇顺")
    assert is_st_name("ST长油")
    assert is_st_name("S*ST生化")
    assert not is_st_name("宁德时代")
    assert not is_st_name("生益科技")


def test_trades_from_schedule_records_flips_only():
    schedule = [
        {"score_date": "20240101", "action": "cash"},
        {"score_date": "20240102", "action": "cash"},
        {"score_date": "20240103", "action": "invest"},
        {"score_date": "20240104", "action": "invest"},
        {"score_date": "20240105", "action": "cash"},
    ]
    closes = {
        "20240101": 10.0,
        "20240102": 10.0,
        "20240103": 11.0,
        "20240104": 12.0,
        "20240105": 12.5,
    }
    trades = trades_from_schedule(schedule, closes)
    assert [item["action"] for item in trades] == ["BUY", "SELL"]
    assert trades[0]["date"] == "20240103"
    assert trades[0]["price"] == 11.0
    assert trades[1]["date"] == "20240105"
    assert trades[1]["pnl"] == 12.5 / 11.0 - 1.0


def test_initial_invest_is_not_a_buy():
    schedule = [
        {"score_date": "20240101", "action": "invest"},
        {"score_date": "20240102", "action": "invest"},
        {"score_date": "20240103", "action": "cash"},
    ]
    trades = trades_from_schedule(schedule, {"20240101": 10.0, "20240102": 11.0, "20240103": 9.0})
    assert [item["action"] for item in trades] == ["SELL"]
    assert trades[0]["date"] == "20240103"


def test_reconstruct_schedule_round_trips_flip_trades():
    dates = ["20240101", "20240102", "20240103", "20240104", "20240105"]
    closes = {"20240101": 10.0, "20240102": 10.0, "20240103": 11.0, "20240104": 12.0, "20240105": 12.5}
    schedule = [
        {"score_date": "20240101", "action": "cash"},
        {"score_date": "20240102", "action": "cash"},
        {"score_date": "20240103", "action": "invest"},
        {"score_date": "20240104", "action": "invest"},
        {"score_date": "20240105", "action": "cash"},
    ]
    trades = trades_from_schedule(schedule, closes)
    rows = [{"trade_date": d, "close": closes[d]} for d in dates]
    rebuilt = reconstruct_schedule(rows, trades)
    assert [item["action"] for item in rebuilt] == ["cash", "cash", "invest", "invest", "cash"]


def test_select_universe_keeps_five_l1_and_drops_st():
    members = [
        {"con_code": "300750.SZ", "l1_code": "801730.SI", "l1_name": "电力设备", "is_new": "Y"},
        {"con_code": "000001.SZ", "l1_code": "801780.SI", "l1_name": "银行", "is_new": "Y"},
        {"con_code": "002289.SZ", "l1_code": "801080.SI", "l1_name": "电子", "is_new": "Y"},
        {"con_code": "600105.SH", "l1_code": "801770.SI", "l1_name": "通信", "is_new": "N"},
    ]
    infos = {
        "300750.SZ": {"name": "宁德时代", "list_date": "20180611"},
        "002289.SZ": {"name": "*ST宇顺", "list_date": "20090903"},
        "000001.SZ": {"name": "平安银行", "list_date": "19910403"},
        "600105.SH": {"name": "永鼎股份", "list_date": "19970929"},
    }
    picked = select_universe(members, infos, list_date_before="20210101")
    assert [item["symbol"] for item in picked] == ["300750.SZ"]


def test_select_universe_drops_listings_on_or_after_cutoff():
    members = [
        {"con_code": "688981.SH", "l1_code": "801080.SI", "l1_name": "电子", "is_new": "Y"},
    ]
    infos = {"688981.SH": {"name": "中芯国际", "list_date": "20200716"}}
    assert select_universe(members, infos, list_date_before="20200716") == []
    assert select_universe(members, infos, list_date_before="20200717")[0]["symbol"] == "688981.SH"


def test_compute_path_metrics_counts_closed_wins():
    rows = [
        {"trade_date": "20240101", "close": 10.0},
        {"trade_date": "20240102", "close": 10.0},
        {"trade_date": "20240103", "close": 11.0},
        {"trade_date": "20240104", "close": 12.0},
        {"trade_date": "20240105", "close": 13.0},
        {"trade_date": "20240106", "close": 12.0},
    ]
    schedule = [
        {"score_date": "20240101", "action": "cash"},
        {"score_date": "20240102", "action": "invest"},
        {"score_date": "20240103", "action": "invest"},
        {"score_date": "20240104", "action": "invest"},
        {"score_date": "20240105", "action": "cash"},
        {"score_date": "20240106", "action": "cash"},
    ]
    trades = trades_from_schedule(
        schedule,
        {row["trade_date"]: row["close"] for row in rows},
    )
    metrics = compute_path_metrics(rows, schedule, trades)
    assert metrics["hist_total_trades"] == 1
    assert metrics["hist_win_rate"] == 1.0
    assert metrics["hist_return"] > 0


def test_evaluate_bars_emits_buy_on_confirmed_uptrend():
    warmup = [100.0 + idx * 0.02 for idx in range(160)]
    rally = [warmup[-1] * (1.04**idx) for idx in range(1, 40)]
    rows = _rows("20200101", warmup + rally, vol=2_000_000)
    result = evaluate_bars(rows, regime_rule="k_slow_anchor", confirm_days=5, min_bars=180)
    assert result is not None
    actions = [item["action"] for item in result["trades"]]
    assert "BUY" in actions
    assert result["last_action"] == "invest"


def test_evaluate_bars_returns_none_when_history_is_short():
    rows = _rows("20240101", [10.0, 11.0, 12.0])
    assert evaluate_bars(rows, min_bars=250) is None


def _sample_schedule_trades():
    rows = _weekday_rows("20260105", [10.0, 10.2, 10.1, 10.5, 11.0])
    closes = {row["trade_date"]: row["close"] for row in rows}
    schedule = [
        {"score_date": "20260105", "action": "cash"},
        {"score_date": "20260106", "action": "invest"},
        {"score_date": "20260107", "action": "invest"},
        {"score_date": "20260108", "action": "cash"},
        {"score_date": "20260109", "action": "invest"},
    ]
    trades = trades_from_schedule(schedule, closes)
    return rows, trades


def test_prior_metrics_for_signal_only_uses_bars_before_signal_date():
    rows, trades = _sample_schedule_trades()
    prior, start, end = prior_metrics_for_signal(rows, trades, "20260109")
    assert start == "20260105"
    assert end == "20260108"
    assert prior["prior_total_trades"] == 1
    assert prior["prior_win_rate"] == 1.0
    assert prior["prior_return"] > 0


def test_build_pool_snapshots_is_buy_only_and_uses_t_plus_one_entry():
    rows, trades = _sample_schedule_trades()
    evaluation = {
        "trades": trades,
        "metrics": {
            "hist_win_rate": 0.5,
            "hist_total_trades": 2,
            "hist_return": 0.1,
            "hist_sharpe_ratio": 0.8,
            "hist_max_drawdown": -0.2,
            "hist_calmar_ratio": 0.4,
        },
    }
    snaps = build_pool_snapshots(
        symbol="300750.SZ",
        name="宁德时代",
        industry="电力设备",
        preset=DEFAULT_PRESET,
        params={"regime_rule": "k_slow_anchor_with_vol_and_atr"},
        evaluation=evaluation,
        rows=rows,
        pool_start="20260109",
    )
    assert len(snaps) == 1
    doc = snaps[0]
    assert doc["snapshot_version"] == SNAPSHOT_VERSION
    assert doc["date"] == "20260109"
    assert doc["signal_date"] == "20260109"
    assert doc["entry_date"] == "20260112"  # next Monday
    assert doc["signal_close"] == 11.0
    assert doc["action"] == "BUY"
    assert doc["strategy"] == STRATEGY_KEY
    assert doc["industry"] == "电力设备"
    assert doc["prior_window_end"] == "20260108"
    assert doc["prior_total_trades"] == 1
    assert doc["entry_status"] == ENTRY_PENDING
    assert doc["signal_status"] == SIGNAL_PENDING
    # No post-signal hist fields are stored on v2 snapshots.
    assert "hist_return" not in doc
    assert doc["signal_return"] is None


def test_build_history_docs_keeps_trade_history_for_chart_and_modal():
    rows, trades = _sample_schedule_trades()
    evaluation = {
        "metrics": {
            "hist_win_rate": 0.5,
            "hist_total_trades": 2,
            "hist_return": 0.1,
            "hist_sharpe_ratio": 0.8,
            "hist_max_drawdown": -0.2,
            "hist_calmar_ratio": 0.4,
        },
        "trades": trades,
    }
    history = build_history_docs(
        symbol="300750.SZ",
        name="宁德时代",
        industry="电力设备",
        preset=DEFAULT_PRESET,
        params={"regime_rule": "k_slow_anchor_with_vol_and_atr"},
        evaluation=evaluation,
    )
    assert {doc["action"] for doc in history} == {"BUY", "SELL"}
    assert all(doc["strategy"] == STRATEGY_KEY for doc in history)
    assert history[0]["hist_calmar_ratio"] == 0.4


def test_tracking_update_for_signal_closes_at_next_day_open():
    rows = _weekday_rows(
        "20260105",
        [10.0, 10.2, 10.4, 10.8, 11.2],
        opens={"20260109": 11.0},
    )
    bars = bars_map_from_rows(rows)
    decision_trades = [
        {"date": "20260106", "action": "BUY", "price": 10.2, "quantity": 0},
        {"date": "20260108", "action": "SELL", "price": 10.8, "quantity": 0},
        {"date": "20260109", "action": "BUY", "price": 11.2, "quantity": 0},
    ]
    doc = {
        "date": "20260106",
        "signal_date": "20260106",
        "entry_date": "20260107",
        "symbol": "300750.SZ",
        "name": "宁德时代",
        **{
            key: value
            for key, value in build_pool_snapshots(
                symbol="300750.SZ",
                name="宁德时代",
                industry="电力设备",
                preset=DEFAULT_PRESET,
                params={},
                evaluation={"trades": decision_trades},
                rows=rows,
                pool_start="20260106",
            )[0].items()
        },
    }
    update = tracking_update_for_signal(
        doc,
        trades=decision_trades,
        bars_by_date=bars,
        last_close=11.2,
        last_date="20260109",
    )
    assert update["entry_status"] == ENTRY_FILLED
    assert update["entry_price"] == 10.4
    assert update["signal_status"] == SIGNAL_CLOSED
    assert update["signal_exit_date"] == "20260109"
    assert update["signal_exit_price"] == 11.0
    assert update["signal_return"] == pytest.approx(11.0 / 10.4 - 1.0)


def test_recent_bars_by_date_keeps_only_recent_window():
    rows = _rows("20260101", [10.0 + idx for idx in range(10)])
    recent = recent_bars_by_date(rows, rows[-1]["trade_date"], days=3)
    assert rows[-1]["trade_date"] in recent
    assert rows[0]["trade_date"] not in recent


def test_screening_scheduler_runs_the_k_regime_scan():
    """The scan is scheduled by the screening loop, not by a scorer cron.

    It used to be a 21:00 entry in stock-scoring-system's scorer crontab, which
    made a stock-pool producer depend on the scoring service. The pool writes the
    same collections as strategy screening, so it runs inside that scheduler's
    distributed lock instead.
    """
    scheduler = Path(__file__).resolve().parents[1] / "screening_scheduler.py"
    text = scheduler.read_text(encoding="utf-8")
    assert "scan_k_regime_pool.py" in text
    assert "run_k_regime_pool()" in text
    # Must run inside run_screening, i.e. while the lock is held.
    body = text.split("def run_screening(", 1)[1].split("\ndef ", 1)[0]
    assert "run_k_regime_pool()" in body
