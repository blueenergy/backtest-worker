#!/usr/bin/env python3
"""Daily full-market screening job for Hidden Dragon (and other) strategies.

This script runs backtests over a universe of symbols using backtest-worker's
SimpleBacktestRunner (quant-strategies + data-access-lib) and writes
"today has BUY signal" candidates into MongoDB, so that the frontend can
render a strategy stock pool.

Key behavior:
- Universe: all symbols from `stock_info.symbol` (via StockPriceDataAccess)
- Data: daily bars via data-access-lib (StockPriceDataAccess, minute=False)
- Engine: SimpleBacktestRunner (Backtrader under the hood)
- Strategy: default `hidden_dragon`, but can be overridden via CLI
- Output: Mongo collection `strategy_stock_pool_v2` with one document per
  (signal_date, strategy, preset, symbol).  ``date`` is the decision bar T
  (signal generated after close); entry is the next trading day T+1 open;
  ``prior_*`` metrics come from a backtest window ending before T and are
  frozen forever; tracking fields are updated by the outcome updater.

Usage (example):
    cd backtest-worker
    python daily_full_market_screening.py \
        --strategy-key hidden_dragon \
        --days-back 180 \
        --initial-cash 1000000

You can also limit symbols for quick testing:
    python daily_full_market_screening.py --limit-symbols 50 --dry-run
"""

from __future__ import annotations

import argparse
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List

from stock_data_access import StockPriceDataAccess, get_trading_dates
from stock_data_access.mongo_context import get_db as get_data_db

from worker.simple_backtest_runner import SimpleBacktestRunner
from worker.signal_metrics import compute_signal_returns
from worker.pool_tracking import (
    ENTRY_PENDING,
    FORWARD_HORIZONS,
    POOL_COLLECTION_V2,
    SIGNAL_PENDING,
    SNAPSHOT_VERSION,
    bars_by_date_from_frame,
    build_tracking_update,
    next_trading_day,
    prior_window,
    yyyymmdd,
)
from quant_strategies.strategies import STRATEGY_MAP


def _env_float(name: str, default: float) -> float:
    """Read a numeric env var, falling back to ``default`` when unset/invalid."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Daily full-market screening using SimpleBacktestRunner"
    )

    parser.add_argument(
        "--strategy-key",
        default="hidden_dragon",
        choices=list(STRATEGY_MAP.keys()),
        help="Strategy key from quant_strategies.STRATEGY_MAP (default: hidden_dragon)",
    )

    parser.add_argument(
        "--preset",
        default=None,
        type=str,
        help="Optional preset name (e.g., turtle_selective, yang_selective). "
             "If provided, uses preset parameters instead of defaults.",
    )

    parser.add_argument(
        "--days-back",
        type=int,
        default=180,
        help="Number of calendar days to look back for backtest window (default: 180)",
    )

    parser.add_argument(
        "--initial-cash",
        type=float,
        default=1_000_000.0,
        help="Initial cash for each single-symbol backtest (default: 1,000,000)",
    )

    parser.add_argument(
        "--limit-symbols",
        type=int,
        default=0,
        help="Optional cap on number of symbols (for testing). 0 means no limit.",
    )

    parser.add_argument(
        "--universe-index",
        default="",
        type=str,
        help="Optional index universe from Mongo index_constituents, e.g. csi1000.",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run screening but do NOT write to Mongo; only log candidates.",
    )

    parser.add_argument(
        "--sync-all",
        action="store_true",
        help="Deprecated (kept for CLI compatibility). Historical signal backfill "
             "now lives in scripts/backfill_pool_snapshots.py.",
    )

    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO)",
    )

    parser.add_argument(
        "--min-win-rate",
        type=float,
        default=_env_float("SCREENING_MIN_WIN_RATE", 0.50),
        help="Win-rate threshold for the qualified flag. ALL BUY signals are written "
             "to the pool regardless; this only controls the qualified marker. "
             "Default: 0.50 (env SCREENING_MIN_WIN_RATE)",
    )

    parser.add_argument(
        "--min-trades",
        type=int,
        default=int(_env_float("SCREENING_MIN_TRADES", 3)),
        help="Minimum closed-trade count for the qualified flag. Default: 3 "
             "(env SCREENING_MIN_TRADES)",
    )

    parser.add_argument(
        "--min-return",
        type=float,
        default=_env_float("SCREENING_MIN_RETURN", 0.03),
        help="Minimum historical total return (decimal) for the qualified flag. "
             "Default: 0.03 (env SCREENING_MIN_RETURN)",
    )

    return parser.parse_args()


def _init_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s - %(levelname)s - %(message)s",
    )


def _get_date_range(days_back: int) -> tuple[str, str]:
    """Compute (start_date, end_date) in YYYYMMDD.

    start_date: today - days_back (calendar);
    end_date: last trading day <= today (using trading calendar).
    """
    today = datetime.today().date()
    calendar_start = (today - timedelta(days=days_back)).strftime("%Y%m%d")
    calendar_end = today.strftime("%Y%m%d")

    # Prefer trading calendar (tushare -> Mongo fallback)
    trading_days = get_trading_dates(calendar_start, calendar_end)
    if trading_days:
        end = trading_days[-1]
        return calendar_start, end

    # Fallback: use calendar dates if no trading calendar available
    return calendar_start, calendar_end


def _get_results_db():
    """Return the finance DB used by quantFinance for screening results."""
    db_name = (
        os.getenv("SCREENING_RESULTS_DB_NAME")
        or os.getenv("DB_NAME")
        or "finance"
    )
    return get_data_db(db_name=db_name)


def _ensure_indexes(db) -> None:
    """Idempotent index creation for the screening write targets."""
    log = logging.getLogger("daily_full_market_screening")
    try:
        pool = db[POOL_COLLECTION_V2]
        pool.create_index([("date", 1), ("strategy", 1), ("preset", 1)])
        pool.create_index([("preset", 1), ("date", -1)])
        pool.create_index([("symbol", 1), ("strategy", 1), ("preset", 1), ("date", 1)])
        pool.create_index([("strategy", 1), ("preset", 1), ("entry_date", 1)])
        hist = db["strategy_trade_history"]
        hist.create_index([("symbol", 1), ("strategy", 1), ("preset", 1), ("datetime", 1)])
        log.info("Ensured screening indexes on %s / strategy_trade_history", POOL_COLLECTION_V2)
    except Exception as e:  # noqa: BLE001
        log.warning("Index creation skipped (continuing anyway): %s", e)


def _load_index_universe_symbols(db, index_code: str) -> List[str]:
    """Load latest index constituent symbols from index_constituents."""
    normalized = index_code.strip()
    if not normalized:
        return []

    coll = db["index_constituents"]
    latest = coll.find_one(
        {"index_code": normalized},
        {"_id": 0, "weight_trade_date": 1, "update_date": 1},
        sort=[("weight_trade_date", -1), ("update_date", -1)],
    )
    if not latest:
        return []

    query = {"index_code": normalized}
    if latest.get("weight_trade_date"):
        query["weight_trade_date"] = latest["weight_trade_date"]
    if latest.get("update_date"):
        query["update_date"] = latest["update_date"]

    seen = set()
    symbols = []
    for d in coll.find(query, {"_id": 0, "symbol": 1}).sort("symbol", 1):
        symbol = d.get("symbol")
        if not isinstance(symbol, str):
            continue
        symbol = symbol.strip()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        symbols.append(symbol)
    return symbols


def _load_universe_symbols(
    loader: StockPriceDataAccess,
    db,
    limit: int = 0,
    index_code: str = "",
) -> List[str]:
    """Load full symbol universe from stock_info.

    Uses `stock_info.symbol` as the canonical symbol (with suffix).
    """
    if index_code:
        symbols = _load_index_universe_symbols(db, index_code)
    else:
        info_coll = loader.info_coll
        symbols = [s for s in info_coll.distinct("symbol") if isinstance(s, str) and s.strip()]
        symbols.sort()

    if limit and limit > 0:
        return symbols[:limit]
    return symbols


def _prior_metrics_from_result(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """Map a backtest metrics dict into frozen prior_* fields."""
    metrics = metrics or {}
    return {
        "prior_return": float(metrics.get("total_return", 0) or 0),
        "prior_win_rate": float(metrics.get("win_rate", 0) or 0),
        "prior_total_trades": int(metrics.get("total_trades", 0) or 0),
        "prior_sharpe_ratio": float(metrics.get("sharpe_ratio", 0) or 0),
        "prior_max_drawdown": float(metrics.get("max_drawdown", 0) or 0),
        "prior_calmar_ratio": float(metrics.get("calmar_ratio", 0) or 0),
    }


def _qualification_reasons(args: argparse.Namespace, prior: Dict[str, Any]) -> List[str]:
    reasons: List[str] = []
    trades = prior.get("prior_total_trades", 0)
    win_rate = prior.get("prior_win_rate", 0)
    total_return = prior.get("prior_return", 0)
    if trades < args.min_trades:
        reasons.append(f"trades={trades}<{args.min_trades}")
    if args.min_win_rate > 0 and win_rate < args.min_win_rate:
        reasons.append(f"win_rate={win_rate:.1%}<{args.min_win_rate:.1%}")
    if args.min_return is not None and total_return < args.min_return:
        reasons.append(f"return={total_return:.2%}<{args.min_return:.2%}")
    return reasons


def _empty_prior_metrics() -> Dict[str, Any]:
    return _prior_metrics_from_result({})


def _run_prior_backtest(
    runner,
    *,
    symbol: str,
    strategy_class: type,
    strategy_params,
    signal_date: str,
    days_back: int,
    initial_cash: float,
    log,
) -> tuple[Dict[str, Any], str, str]:
    """As-of metrics known at signal time: window ends before signal_date."""
    start, end = prior_window(signal_date, days_back)
    if not start or not end:
        return _empty_prior_metrics(), start, end
    try:
        result = runner.run_backtest(
            symbol=symbol,
            strategy_class=strategy_class,
            strategy_params=strategy_params,
            start_date=start,
            end_date=end,
            initial_cash=initial_cash,
        )
        return _prior_metrics_from_result(result.get("metrics") or {}), start, end
    except Exception as e:  # noqa: BLE001
        log.warning(
            "Prior-window backtest failed for %s (%s..%s): %s; using zero prior metrics",
            symbol, start, end, e,
        )
        return _empty_prior_metrics(), start, end


def _snapshot_doc(
    *,
    signal_date: str,
    entry_date: str,
    strategy_key: str,
    preset: str,
    symbol: str,
    stock_name: str,
    params_used: Dict[str, Any],
    signal_close,
    prior: Dict[str, Any],
    prior_start: str,
    prior_end: str,
    qualified: bool,
) -> Dict[str, Any]:
    now = datetime.utcnow()
    return {
        "snapshot_version": SNAPSHOT_VERSION,
        "date": signal_date,
        "signal_date": signal_date,
        "strategy": strategy_key,
        "preset": preset,
        "symbol": symbol,
        "name": stock_name,
        "industry": "",
        "params_used": params_used,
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
        "qualified": bool(qualified),
        # Initial tracking state; updated later by the outcome updater only.
        "entry_status": ENTRY_PENDING,
        "entry_price": None,
        "entry_quantity": 0,
        "signal_status": SIGNAL_PENDING,
        "signal_exit_date": None,
        "signal_exit_price": None,
        "signal_return": None,
        "signal_return_net": None,
        "forward_returns": {str(h): None for h in FORWARD_HORIZONS},
        "tracked_at": None,
        "last_price_date": None,
        "tracking_complete": False,
        "created_at": now,
    }


def _trade_doc(
    *,
    date_part: str,
    strategy_key: str,
    preset: str,
    sym: str,
    stock_name: str,
    params_used: Dict[str, Any],
    action: str,
    trade: Dict[str, Any],
    dt_str: str,
) -> Dict[str, Any]:
    return {
        "date": date_part,
        "strategy": strategy_key,
        "preset": preset,
        "symbol": sym,
        "name": stock_name,
        "params_used": params_used,
        "action": action.upper(),
        "price": trade.get("price"),
        "quantity": trade.get("quantity", 0),
        "datetime": dt_str,
        "pnl": trade.get("pnl", 0),
        "cumulative_pnl": trade.get("cumulative_pnl", 0),
        "created_at": datetime.utcnow(),
    }


def main() -> None:
    args = _parse_args()
    _init_logging(args.log_level)
    log = logging.getLogger("daily_full_market_screening")

    strategy_key: str = args.strategy_key
    preset_name: str = args.preset
    preset = preset_name or "default"
    days_back: int = args.days_back
    initial_cash: float = args.initial_cash
    limit_symbols: int = args.limit_symbols
    universe_index: str = args.universe_index.strip()
    dry_run: bool = args.dry_run

    if strategy_key not in STRATEGY_MAP:
        raise SystemExit(f"Unknown strategy-key '{strategy_key}'. Available: {list(STRATEGY_MAP.keys())}")

    strategy_class = STRATEGY_MAP[strategy_key]

    strategy_params = None
    if preset_name:
        try:
            from quant_strategies.strategy_params import get_preset
            strategy_params = get_preset(preset_name)
            log.info("Using preset: %s", preset_name)
        except Exception as e:
            log.warning("Failed to load preset '%s': %s. Using default parameters.", preset_name, e)

    log.info(
        "Starting daily screening | strategy=%s preset=%s days_back=%d initial_cash=%.2f mode=v2",
        strategy_key, preset, days_back, initial_cash,
    )

    start_date, end_date = _get_date_range(days_back)
    log.info("Backtest window: %s -> %s", start_date, end_date)

    loader = StockPriceDataAccess(minute=False)
    data_db = get_data_db()
    symbols = _load_universe_symbols(
        loader, data_db, limit=limit_symbols, index_code=universe_index,
    )
    if not symbols:
        if universe_index:
            log.error("No symbols found in index_constituents for index_code=%s; aborting.", universe_index)
        else:
            log.error("No symbols found in stock_info; aborting.")
        return

    universe_label = f"index={universe_index}" if universe_index else "all stocks"
    log.info(
        "Universe size: %d symbols | %s%s",
        len(symbols), universe_label,
        " (limited)" if limit_symbols and limit_symbols > 0 else "",
    )

    runner = SimpleBacktestRunner()
    results_db = _get_results_db()
    _ensure_indexes(results_db)
    pool_coll = results_db[POOL_COLLECTION_V2]
    trade_history_coll = results_db["strategy_trade_history"]

    total = 0
    candidates = 0
    qualified_candidates = 0
    tracked_updates = 0
    skipped_no_data = 0
    errors = 0

    for sym in symbols:
        total += 1
        try:
            log.debug("Running backtest for %s", sym)
            params_used = dict(strategy_params) if isinstance(strategy_params, dict) else {}
            results = runner.run_backtest(
                symbol=sym,
                strategy_class=strategy_class,
                strategy_params=strategy_params,
                start_date=start_date,
                end_date=end_date,
                initial_cash=initial_cash,
            )
        except ValueError as e:
            msg = str(e)
            if "No data found" in msg:
                skipped_no_data += 1
                log.debug("Skip %s: %s", sym, msg)
                continue
            log.warning("ValueError for %s: %s", sym, msg)
            errors += 1
            continue
        except Exception as e:  # noqa: BLE001
            log.warning("Backtest failed for %s: %s", sym, e, exc_info=True)
            errors += 1
            continue

        # Save the main-run price frame before any prior-window backtest
        # overwrites runner._last_price_frame.
        price_frame = getattr(runner, "_last_price_frame", None)

        trades = results.get("trades", []) or []
        pending_orders = results.get("pending_orders", []) or []
        pending_buys = [o for o in pending_orders if str(o.get("action") or "").lower() == "buy"]
        if not trades and not pending_buys:
            continue

        name_map = loader.fetch_names([sym])
        stock_name = name_map.get(sym, "")

        signal_stats = compute_signal_returns(
            trades,
            last_close=results.get("last_close"),
            last_date=results.get("last_date") or end_date,
            by_quantity=True,
        )

        # 1) Trade history for chart/backtest modal (no hist_* overwrite).
        if not dry_run:
            for tr in trades:
                dt_str = tr.get("datetime")
                action = (tr.get("action") or "").lower()
                if not dt_str or not isinstance(dt_str, str):
                    continue
                date_part = dt_str.split(" ", 1)[0].replace("-", "")
                if len(date_part) != 8 or not date_part.isdigit():
                    continue
                trade_doc = _trade_doc(
                    date_part=date_part,
                    strategy_key=strategy_key,
                    preset=preset,
                    sym=sym,
                    stock_name=stock_name,
                    params_used=params_used,
                    action=action,
                    trade=tr,
                    dt_str=dt_str,
                )
                trade_history_coll.update_one(
                    {"date": date_part, "strategy": strategy_key, "preset": preset,
                     "symbol": sym, "datetime": dt_str},
                    {"$set": trade_doc},
                    upsert=True,
                )

        # 2) New pending BUY intents on the final bar -> frozen v2 snapshot.
        for order in pending_buys:
            signal_date = yyyymmdd(order.get("signal_date")) or yyyymmdd(results.get("last_date")) or end_date
            entry_date = next_trading_day(signal_date)
            prior, prior_start, prior_end = _run_prior_backtest(
                runner,
                symbol=sym,
                strategy_class=strategy_class,
                strategy_params=strategy_params,
                signal_date=signal_date,
                days_back=days_back,
                initial_cash=initial_cash,
                log=log,
            )
            reasons = _qualification_reasons(args, prior)
            qualified = not reasons
            doc = _snapshot_doc(
                signal_date=signal_date,
                entry_date=entry_date,
                strategy_key=strategy_key,
                preset=preset,
                symbol=sym,
                stock_name=stock_name,
                params_used=params_used,
                signal_close=order.get("signal_price"),
                prior=prior,
                prior_start=prior_start,
                prior_end=prior_end,
                qualified=qualified,
            )
            if signal_date == end_date:
                candidates += 1
                if qualified:
                    qualified_candidates += 1
                log.info("[CANDIDATE] %s pending BUY on signal_date=%s entry_date=%s", sym, signal_date, entry_date)
            if not dry_run:
                pool_coll.update_one(
                    {"date": signal_date, "strategy": strategy_key, "preset": preset, "symbol": sym},
                    {"$setOnInsert": doc},
                    upsert=True,
                )
            if qualified:
                log.info("[QUALIFIED] %s: win_rate=%.1f%%, trades=%d, return=%.2f%%",
                         sym, prior["prior_win_rate"] * 100, prior["prior_total_trades"], prior["prior_return"] * 100)
            else:
                log.info("[NOT_QUALIFIED] %s prior_window: %s", sym, "; ".join(reasons))

        # 3) Outcome tracking for existing v2 docs of this symbol.
        if not dry_run:
            docs = list(pool_coll.find({
                "strategy": strategy_key,
                "preset": preset,
                "symbol": sym,
                "snapshot_version": SNAPSHOT_VERSION,
            }))
            if docs:
                bars = bars_by_date_from_frame(price_frame)
                for doc in docs:
                    update = build_tracking_update(
                        doc,
                        trades=trades,
                        signal_stats=signal_stats,
                        bars_by_date=bars,
                        last_close=results.get("last_close"),
                        last_date=results.get("last_date") or end_date,
                    )
                    if update:
                        pool_coll.update_one(
                            {"date": doc.get("date"), "strategy": strategy_key, "preset": preset, "symbol": sym},
                            {"$set": update},
                        )
                        tracked_updates += 1

    log.info(
        "Screening done. symbols=%d candidates=%d qualified=%d not_qualified=%d "
        "tracked_updates=%d skipped_no_data=%d errors=%d",
        total, candidates, qualified_candidates, candidates - qualified_candidates,
        tracked_updates, skipped_no_data, errors,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
