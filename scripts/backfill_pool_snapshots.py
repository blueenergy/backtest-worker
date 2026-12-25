#!/usr/bin/env python3
"""Backfill frozen v2 snapshots for recent legacy pool signals.

Reads legacy ``finance.strategy_stock_pool`` docs for a recent date window
(default: last 60 calendar days) and writes frozen snapshots to
``finance.strategy_stock_pool_v2`` with prior-only metrics (window ending
before the signal date) plus T+1-open outcome tracking.

This script is SAFE-BY-DEFAULT: it runs as a dry run unless ``--apply`` is
passed.  It only inserts missing v2 snapshots (``$setOnInsert``) and never
modifies legacy collections.

Semantics mapping from legacy docs
----------------------------------
- Backtrader strategies (hidden_dragon / single_yang / turtle): legacy ``date``
  is the fill date T (old open).  New signal date is the previous trading day;
  entry date is the legacy fill date.
- k_regime: legacy ``date`` is the flip decision date T; new entry date is the
  next trading day T+1.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(CURRENT_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from worker.pool_tracking import (  # noqa: E402
    ENTRY_PENDING,
    FORWARD_HORIZONS,
    POOL_COLLECTION_V2,
    SIGNAL_PENDING,
    SNAPSHOT_VERSION,
    bars_by_date_from_frame,
    build_tracking_update,
    initial_tracking_fields,
    next_trading_day,
    prev_trading_day,
    prior_window,
    yyyymmdd,
)

log = logging.getLogger("backfill_pool_snapshots")

BACKTRADER_STRATEGIES = ("hidden_dragon", "single_yang", "turtle")
ALL_STRATEGIES = BACKTRADER_STRATEGIES + ("k_regime",)


def _parse_args() -> argparse.Namespace:
    today = datetime.today().strftime("%Y%m%d")
    default_start = (
        datetime.today() - timedelta(days=60)
    ).strftime("%Y%m%d")
    parser = argparse.ArgumentParser(
        description="Backfill strategy_stock_pool_v2 snapshots from legacy pool docs"
    )
    parser.add_argument("--start-date", default=default_start, help="Legacy pool date >= YYYYMMDD (default: today-60d)")
    parser.add_argument("--end-date", default=today, help="Legacy pool date <= YYYYMMDD (default: today)")
    parser.add_argument(
        "--strategy-key",
        default="all",
        choices=["all", *ALL_STRATEGIES],
        help="Which strategy to backfill (default: all)",
    )
    parser.add_argument("--days-back", type=int, default=250, help="Prior backtest window in calendar days")
    parser.add_argument("--initial-cash", type=float, default=1_000_000.0)
    parser.add_argument("--limit", type=int, default=0, help="Cap number of legacy signals (smoke tests)")
    parser.add_argument("--workers", type=int, default=max(1, min(4, os.cpu_count() or 1)))
    parser.add_argument("--apply", action="store_true", help="Actually write to Mongo (default: dry run)")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args()


def _results_db():
    from stock_data_access.mongo_context import get_db

    db_name = (
        os.getenv("SCREENING_RESULTS_DB_NAME")
        or os.getenv("DB_NAME")
        or "finance"
    )
    return get_db(db_name=db_name)


def _prior_metrics(metrics: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    metrics = metrics or {}
    return {
        "prior_return": float(metrics.get("total_return", 0) or 0),
        "prior_win_rate": float(metrics.get("win_rate", 0) or 0),
        "prior_total_trades": int(metrics.get("total_trades", 0) or 0),
        "prior_sharpe_ratio": float(metrics.get("sharpe_ratio", 0) or 0),
        "prior_max_drawdown": float(metrics.get("max_drawdown", 0) or 0),
        "prior_calmar_ratio": float(metrics.get("calmar_ratio", 0) or 0),
    }


def _qualified(prior: Dict[str, Any], *, min_trades: int = 3, min_win_rate: float = 0.50, min_return: float = 0.03) -> bool:
    return (
        prior.get("prior_total_trades", 0) >= min_trades
        and prior.get("prior_win_rate", 0) >= min_win_rate
        and prior.get("prior_return", 0) >= min_return
    )


def _snapshot(
    *,
    signal_date: str,
    entry_date: str,
    strategy: str,
    preset: str,
    symbol: str,
    name: str,
    industry: str,
    params_used: Dict[str, Any],
    signal_close: Optional[float],
    prior: Dict[str, Any],
    prior_start: str,
    prior_end: str,
) -> Dict[str, Any]:
    return {
        "snapshot_version": SNAPSHOT_VERSION,
        "date": signal_date,
        "signal_date": signal_date,
        "strategy": strategy,
        "preset": preset,
        "symbol": symbol,
        "name": name,
        "industry": industry,
        "params_used": dict(params_used or {}),
        "action": "BUY",
        "signal_close": float(signal_close) if signal_close is not None else None,
        "entry_date": entry_date,
        "prior_return": prior["prior_return"],
        "prior_win_rate": prior["prior_win_rate"],
        "prior_total_trades": prior["prior_total_trades"],
        "prior_sharpe_ratio": prior["prior_sharpe_ratio"],
        "prior_max_drawdown": prior["prior_max_drawdown"],
        "prior_calmar_ratio": prior["prior_calmar_ratio"],
        "prior_window_start": prior_start,
        "prior_window_end": prior_end,
        "metrics_scope": "prior_to_signal",
        "qualified": _qualified(prior),
        **initial_tracking_fields(),
        "created_at": datetime.utcnow(),
    }


def _load_preset_params(strategy: str, preset: str) -> Dict[str, Any]:
    if not preset or preset == "default":
        return {}
    try:
        from quant_strategies.strategy_params import get_preset

        loaded = get_preset(preset)
        if loaded is None:
            return {}
        if hasattr(loaded, "to_dict"):
            return dict(loaded.to_dict())
        if isinstance(loaded, dict):
            return dict(loaded)
    except Exception:
        return {}
    return {}


def _compute_backtrader(job: Dict[str, Any]) -> Dict[str, Any]:
    from quant_strategies.strategies import STRATEGY_MAP

    from worker.pool_tracking import bars_by_date_from_frame  # local alias
    from worker.signal_metrics import compute_signal_returns
    from worker.simple_backtest_runner import SimpleBacktestRunner

    doc = job["doc"]
    symbol = str(doc.get("symbol") or "")
    strategy_key = str(doc.get("strategy") or "")
    preset = str(doc.get("preset") or "default")
    fill_date = yyyymmdd(doc.get("date"))
    if not symbol or not fill_date:
        return {"status": "skip", "error": "missing symbol/date"}
    strategy_class = STRATEGY_MAP.get(strategy_key)
    if strategy_class is None:
        return {"status": "skip", "error": f"unknown strategy {strategy_key}"}

    signal_date = prev_trading_day(fill_date)
    entry_date = next_trading_day(signal_date)
    if not signal_date:
        return {"status": "skip", "error": "cannot resolve signal_date"}
    prior_start, prior_end = prior_window(signal_date, int(job["days_back"]))
    params = dict(doc.get("params_used") or {}) or _load_preset_params(strategy_key, preset)
    initial_cash = float(job.get("initial_cash") or 1_000_000.0)

    runner = SimpleBacktestRunner()
    prior_result = runner.run_backtest(
        symbol=symbol,
        strategy_class=strategy_class,
        strategy_params=params or None,
        start_date=prior_start,
        end_date=prior_end,
        initial_cash=initial_cash,
    )
    prior = _prior_metrics(prior_result.get("metrics"))

    main_result = runner.run_backtest(
        symbol=symbol,
        strategy_class=strategy_class,
        strategy_params=params or None,
        start_date=prior_start,
        end_date=job["end_date"],
        initial_cash=initial_cash,
    )
    price_frame = getattr(runner, "_last_price_frame", None)
    bars = bars_by_date_from_frame(price_frame)
    signal_bar = bars.get(signal_date) or {}
    signal_close = signal_bar.get("close")
    if signal_close is None:
        signal_close = doc.get("price")

    snapshot = _snapshot(
        signal_date=signal_date,
        entry_date=entry_date,
        strategy=strategy_key,
        preset=preset,
        symbol=symbol,
        name=str(doc.get("name") or ""),
        industry=str(doc.get("industry") or ""),
        params_used=params,
        signal_close=signal_close,
        prior=prior,
        prior_start=prior_start,
        prior_end=prior_end,
    )

    trades = list(main_result.get("trades") or [])
    signal_stats = compute_signal_returns(
        trades,
        last_close=main_result.get("last_close"),
        last_date=main_result.get("last_date") or job["end_date"],
        by_quantity=True,
    )
    update = build_tracking_update(
        snapshot,
        trades=trades,
        signal_stats=signal_stats,
        bars_by_date=bars,
        last_close=main_result.get("last_close"),
        last_date=main_result.get("last_date") or job["end_date"],
    )
    return {"status": "ok", "snapshot": snapshot, "tracking": update}


def _compute_k_regime(job: Dict[str, Any]) -> Dict[str, Any]:
    from stock_data_access.prices import AdjustedPriceDataAccess

    from worker.k_regime_pool import (
        DEFAULT_ADJUST,
        DEFAULT_PARAMS,
        DEFAULT_REGIME_RULE,
        MIN_BARS,
        bars_map_from_rows,
        build_pool_snapshots,
        evaluate_bars,
        tracking_update_for_signal,
    )
    from stock_data_access.regime import CONFIRM_DAYS_DEFAULT, EXIT_CONFIRM_DAYS_DEFAULT

    doc = job["doc"]
    symbol = str(doc.get("symbol") or "")
    preset = str(doc.get("preset") or "k_regime_default")
    signal_date = yyyymmdd(doc.get("date"))
    if not symbol or not signal_date:
        return {"status": "skip", "error": "missing symbol/date"}

    params = dict(DEFAULT_PARAMS)
    if isinstance(doc.get("params_used"), dict):
        params.update(doc["params_used"])
    dao = AdjustedPriceDataAccess()
    frame = dao.load_adjusted_ohlc(symbol, "20200101", job["end_date"], adjust=DEFAULT_ADJUST)
    if frame is None or getattr(frame, "empty", True):
        return {"status": "skip", "error": "no price data"}
    rows = frame.reset_index(drop=True).to_dict("records")
    for row in rows:
        row.setdefault("vol", row.get("volume"))
    evaluation = evaluate_bars(
        rows,
        regime_rule=str(params.get("regime_rule") or DEFAULT_REGIME_RULE),
        confirm_days=int(params.get("confirm_days", CONFIRM_DAYS_DEFAULT)),
        exit_confirm_days=int(params.get("exit_confirm_days", EXIT_CONFIRM_DAYS_DEFAULT)),
        min_bars=int(MIN_BARS),
    )
    if evaluation is None:
        return {"status": "skip", "error": "too few bars"}
    bars = bars_map_from_rows(rows)
    snapshots = build_pool_snapshots(
        symbol=symbol,
        name=str(doc.get("name") or ""),
        industry=str(doc.get("industry") or ""),
        preset=preset,
        params=params,
        evaluation=evaluation,
        rows=rows,
        pool_start=signal_date,
        bars_by_date=bars,
    )
    snapshot = next((item for item in snapshots if item.get("date") == signal_date), None)
    if snapshot is None:
        return {"status": "skip", "error": "signal not reproduced by k_regime schedule"}
    update = tracking_update_for_signal(
        snapshot,
        trades=evaluation.get("trades") or [],
        bars_by_date=bars,
        last_close=evaluation.get("last_close"),
        last_date=evaluation.get("last_date") or job["end_date"],
    )
    return {"status": "ok", "snapshot": snapshot, "tracking": update}


def _compute(job: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if job["doc"].get("strategy") == "k_regime":
            out = _compute_k_regime(job)
        else:
            out = _compute_backtrader(job)
        out["key"] = {
            "date": job["doc"].get("date"),
            "strategy": job["doc"].get("strategy"),
            "preset": job["doc"].get("preset"),
            "symbol": job["doc"].get("symbol"),
        }
        if isinstance(out.get("snapshot"), dict):
            snap = out["snapshot"]
            out["key"] = {
                "date": snap["date"],
                "strategy": snap["strategy"],
                "preset": snap["preset"],
                "symbol": snap["symbol"],
            }
        return out
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "key": {
                "date": job["doc"].get("date"),
                "strategy": job["doc"].get("strategy"),
                "preset": job["doc"].get("preset"),
                "symbol": job["doc"].get("symbol"),
            },
        }


def _load_legacy_docs(db, args) -> List[Dict[str, Any]]:
    strategy = args.strategy_key
    query: Dict[str, Any] = {
        "date": {"$gte": args.start_date, "$lte": args.end_date},
        "action": "BUY",
    }
    if strategy != "all":
        query["strategy"] = strategy
    else:
        query["strategy"] = {"$in": list(ALL_STRATEGIES)}
    docs = list(db["strategy_stock_pool"].find(query, {"_id": 0}).sort("date", 1))
    seen = set()
    unique: List[Dict[str, Any]] = []
    for doc in docs:
        key = (
            yyyymmdd(doc.get("date")),
            str(doc.get("strategy") or ""),
            str(doc.get("preset") or "default"),
            str(doc.get("symbol") or ""),
        )
        if not all(key) or key in seen:
            continue
        seen.add(key)
        unique.append(doc)
    if args.limit and args.limit > 0:
        unique = unique[: args.limit]
    return unique


def main() -> int:
    args = _parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    args.start_date = yyyymmdd(args.start_date)
    args.end_date = yyyymmdd(args.end_date)
    dry_run = not args.apply
    db = _results_db()
    legacy_docs = _load_legacy_docs(db, args)
    log.info(
        "Backfill %s | legacy signals=%d | strategy=%s | range=%s..%s",
        "DRY RUN (pass --apply to write)" if dry_run else "APPLY",
        len(legacy_docs),
        args.strategy_key,
        args.start_date,
        args.end_date,
    )

    jobs = [
        {
            "doc": doc,
            "days_back": args.days_back,
            "initial_cash": args.initial_cash,
            "end_date": args.end_date,
        }
        for doc in legacy_docs
    ]
    results: List[Dict[str, Any]] = []
    workers = max(1, int(args.workers))
    if workers == 1:
        for job in jobs:
            results.append(_compute(job))
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_compute, job): job for job in jobs}
            done = 0
            for future in as_completed(futures):
                results.append(future.result())
                done += 1
                if done % 25 == 0:
                    log.info("Progress %d/%d", done, len(jobs))

    inserted = 0
    updated_tracking = 0
    skipped = 0
    errors = 0
    pool_coll = db[POOL_COLLECTION_V2]
    if not dry_run:
        try:
            pool_coll.create_index([("date", 1), ("strategy", 1), ("preset", 1)])
            pool_coll.create_index([("symbol", 1), ("strategy", 1), ("preset", 1), ("date", 1)])
            pool_coll.create_index([("preset", 1), ("date", -1)])
        except Exception as exc:  # noqa: BLE001
            log.warning("Index creation skipped: %s", exc)

    for item in results:
        if item.get("status") == "skip":
            skipped += 1
            log.debug("skip %s: %s", item.get("key"), item.get("error"))
            continue
        if item.get("status") == "error":
            errors += 1
            log.warning("error %s: %s", item.get("key"), item.get("error"))
            continue
        snapshot = item.get("snapshot")
        key = item.get("key")
        if not dry_run and snapshot and key:
            res = pool_coll.update_one(key, {"$setOnInsert": snapshot}, upsert=True)
            if getattr(res, "upserted_id", None) is not None:
                inserted += 1
            current = pool_coll.find_one(key) or snapshot
            update = item.get("tracking")
            if update and not current.get("tracking_complete"):
                changed = {k: v for k, v in update.items() if current.get(k) != v}
                if changed:
                    pool_coll.update_one(key, {"$set": changed})
                    updated_tracking += 1
        else:
            if snapshot:
                inserted += 1

    log.info(
        "Done. processed=%d inserted=%d updated_tracking=%d skipped=%d errors=%d dry_run=%s",
        len(results),
        inserted,
        updated_tracking,
        skipped,
        errors,
        dry_run,
    )
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
