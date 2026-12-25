"""P0/P1 strategy stock pool v2: snapshot + outcome tracking helpers.

Semantics
---------
``date`` / ``signal_date`` is the decision bar date T (signal generated after
T close).  Entry is the next trading day T+1 open.  Entry-time metrics
(``prior_*``) are computed from a backtest window ending at the trading day
before T, so they never contain the signal itself or any post-signal bar.

Snapshot fields are written once and must never be overwritten by daily runs.
Tracking fields are updated by the outcome updater from market bars and
strategy trades.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .ashare_broker import _limit_pct

SNAPSHOT_VERSION = 2
POOL_COLLECTION_V2 = "strategy_stock_pool_v2"

ENTRY_PENDING = "pending_entry"
ENTRY_FILLED = "filled"
ENTRY_UNBUYABLE_LIMIT_UP = "unbuyable_limit_up"
ENTRY_UNBUYABLE_SUSPENDED = "unbuyable_suspended"
ENTRY_NO_PRICE = "no_price"

SIGNAL_PENDING = "pending_entry"
SIGNAL_OPEN = "open"
SIGNAL_CLOSED = "closed"
SIGNAL_UNBUYABLE = "unbuyable"

FORWARD_HORIZONS: Tuple[int, ...] = (1, 3, 5, 10, 20)

# AShareCommission defaults (worker/china_costs.py).
COMMISSION_RATE = 0.0001
TRANSFER_FEE_RATE = 0.00001
STAMP_TAX_RATE = 0.0005
MIN_COMMISSION = 5.0

SNAPSHOT_FIELDS: Tuple[str, ...] = (
    "snapshot_version",
    "date",
    "signal_date",
    "strategy",
    "preset",
    "symbol",
    "name",
    "industry",
    "params_used",
    "action",
    "signal_close",
    "entry_date",
    "prior_return",
    "prior_win_rate",
    "prior_total_trades",
    "prior_sharpe_ratio",
    "prior_max_drawdown",
    "prior_calmar_ratio",
    "prior_window_start",
    "prior_window_end",
    "metrics_scope",
    "qualified",
)

TRACKING_FIELDS: Tuple[str, ...] = (
    "entry_status",
    "entry_price",
    "entry_quantity",
    "signal_status",
    "signal_exit_date",
    "signal_exit_price",
    "signal_return",
    "signal_return_net",
    "forward_returns",
    "tracked_at",
    "last_price_date",
    "tracking_complete",
)


def yyyymmdd(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    text = str(value or "").strip().replace("-", "").replace("/", "")[:8]
    return text if len(text) == 8 and text.isdigit() else ""


def initial_tracking_fields() -> Dict[str, Any]:
    """Initial tracking values for a freshly inserted snapshot doc."""
    return {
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
    }


@lru_cache(maxsize=2048)
def _trading_dates(start_date: str, end_date: str) -> List[str]:
    """Trading calendar wrapper (unit tests monkeypatch this)."""
    try:
        from stock_data_access import get_trading_dates

        return list(get_trading_dates(start_date, end_date))
    except Exception:
        return []


def _weekday_next(date_str: str, step: int) -> str:
    dt = datetime.strptime(date_str, "%Y%m%d")
    dt += timedelta(days=step)
    while dt.weekday() >= 5:
        dt += timedelta(days=step)
    return dt.strftime("%Y%m%d")


def prev_trading_day(date_str: str) -> str:
    stamp = yyyymmdd(date_str)
    if not stamp:
        return ""
    dt = datetime.strptime(stamp, "%Y%m%d")
    lo = (dt - timedelta(days=20)).strftime("%Y%m%d")
    hi = (dt - timedelta(days=1)).strftime("%Y%m%d")
    days = [d for d in _trading_dates(lo, hi) if d < stamp]
    if days:
        return max(days)
    return _weekday_next(stamp, -1)


def next_trading_day(date_str: str) -> str:
    stamp = yyyymmdd(date_str)
    if not stamp:
        return ""
    dt = datetime.strptime(stamp, "%Y%m%d")
    lo = (dt + timedelta(days=1)).strftime("%Y%m%d")
    hi = (dt + timedelta(days=20)).strftime("%Y%m%d")
    days = [d for d in _trading_dates(lo, hi) if d > stamp]
    if days:
        return min(days)
    return _weekday_next(stamp, 1)


def prior_window(signal_date: str, days_back: int) -> Tuple[str, str]:
    """(start_date, end_date) for the prior-only metrics window."""
    end = prev_trading_day(signal_date)
    if not end:
        return "", ""
    start = (
        datetime.strptime(end, "%Y%m%d") - timedelta(days=int(days_back))
    ).strftime("%Y%m%d")
    return start, end


def bars_by_date_from_frame(price_frame: Any) -> Dict[str, Dict[str, Optional[float]]]:
    """Convert a Backtrader price DataFrame into {YYYYMMDD: OHLC}."""
    if price_frame is None or getattr(price_frame, "empty", True):
        return {}
    out: Dict[str, Dict[str, Optional[float]]] = {}
    for raw, row in price_frame.iterrows():
        stamp = raw.strftime("%Y%m%d") if hasattr(raw, "strftime") else yyyymmdd(raw)
        if not stamp:
            continue

        def num(key: str) -> Optional[float]:
            try:
                value = float(row.get(key))
            except (TypeError, ValueError):
                return None
            return value if math.isfinite(value) else None

        out[stamp] = {
            "open": num("open"),
            "high": num("high"),
            "low": num("low"),
            "close": num("close"),
            "pre_close": num("pre_close"),
        }
    return out


def entry_fillability(
    bars_by_date: Mapping[str, Mapping[str, Optional[float]]],
    entry_date: str,
    symbol: str,
    stock_name: str = "",
) -> str:
    """Classify whether the T+1 open entry is fillable."""
    stamp = yyyymmdd(entry_date)
    if not stamp:
        return ENTRY_NO_PRICE
    if stamp not in bars_by_date:
        return ENTRY_UNBUYABLE_SUSPENDED
    bar = bars_by_date.get(stamp) or {}
    open_price = bar.get("open")
    if open_price is None or open_price <= 0:
        return ENTRY_NO_PRICE
    pre_close = bar.get("pre_close")
    if pre_close is None or pre_close <= 0:
        prior = [d for d in sorted(bars_by_date) if d < stamp]
        if prior:
            pre_close = (bars_by_date.get(prior[-1]) or {}).get("close")
    if pre_close is None or pre_close <= 0:
        return ENTRY_FILLED
    pct = _limit_pct(symbol, name=stock_name)
    limit_up_price = pre_close * (1.0 + pct)
    if open_price >= limit_up_price * 0.998:
        return ENTRY_UNBUYABLE_LIMIT_UP
    return ENTRY_FILLED


def forward_returns(
    bars_by_date: Mapping[str, Mapping[str, Optional[float]]],
    entry_date: str,
    entry_price: Optional[float],
    horizons: Sequence[int] = FORWARD_HORIZONS,
) -> Dict[str, Optional[float]]:
    """Fixed-horizon returns measured from entry_price to close(entry + h bars)."""
    stamp = yyyymmdd(entry_date)
    ordered = sorted(bars_by_date)
    out: Dict[str, Optional[float]] = {str(int(h)): None for h in horizons}
    if not stamp or entry_price is None or entry_price <= 0 or stamp not in bars_by_date:
        return out
    try:
        index = ordered.index(stamp)
    except ValueError:
        return out
    for horizon in horizons:
        j = index + int(horizon)
        if j >= len(ordered):
            continue
        close = (bars_by_date.get(ordered[j]) or {}).get("close")
        if close is None or close <= 0:
            continue
        out[str(int(horizon))] = close / float(entry_price) - 1.0
    return out


def net_return(
    entry_price: Optional[float],
    exit_price: Optional[float],
    quantity: Optional[int] = None,
) -> Optional[float]:
    """Net price return after A-share broker commission, transfer and stamp."""
    if entry_price is None or exit_price is None:
        return None
    try:
        entry = float(entry_price)
        exit_ = float(exit_price)
    except (TypeError, ValueError):
        return None
    if entry <= 0 or exit_ <= 0:
        return None
    buy_rate = COMMISSION_RATE + TRANSFER_FEE_RATE
    sell_rate = COMMISSION_RATE + TRANSFER_FEE_RATE + STAMP_TAX_RATE
    try:
        qty = int(quantity or 0)
    except (TypeError, ValueError):
        qty = 0
    if qty > 0:
        buy_value = qty * entry
        sell_value = qty * exit_
        buy_fee = max(buy_value * buy_rate, MIN_COMMISSION)
        sell_fee = max(sell_value * sell_rate, MIN_COMMISSION)
        return (sell_value - sell_fee) / (buy_value + buy_fee) - 1.0
    return (exit_ * (1.0 - sell_rate)) / (entry * (1.0 + buy_rate)) - 1.0


def _trade_date(trade: Mapping[str, Any]) -> str:
    raw = trade.get("date") or trade.get("datetime") or ""
    digits = str(raw).strip().replace("-", "").replace("/", "").replace(" ", "")[:8]
    return digits if len(digits) == 8 and digits.isdigit() else ""


def _first_buy_match(
    trades: Sequence[Mapping[str, Any]],
    signal_stats: Sequence[Optional[Mapping[str, Any]]],
    entry_date: str,
) -> Tuple[int, Optional[Mapping[str, Any]]]:
    for index, trade in enumerate(trades or []):
        action = str(trade.get("action") or "").strip().lower()
        if action == "buy" and _trade_date(trade) == entry_date:
            stat = signal_stats[index] if index < len(signal_stats or []) else None
            return index, stat
    return -1, None


def build_tracking_update(
    doc: Mapping[str, Any],
    *,
    trades: Sequence[Mapping[str, Any]],
    signal_stats: Sequence[Optional[Mapping[str, Any]]],
    bars_by_date: Mapping[str, Mapping[str, Optional[float]]],
    last_close: Optional[float],
    last_date: Optional[str],
    tracked_at: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Compute tracking-only updates for one v2 pool doc.

    Returns ``None`` when nothing changes or the doc is complete.  Never
    returns any snapshot field.
    """
    entry_date = yyyymmdd(doc.get("entry_date"))
    if not entry_date:
        return None
    last_stamp = yyyymmdd(last_date)
    if not last_stamp or entry_date > last_stamp:
        return None  # entry is still in the future
    if doc.get("tracking_complete"):
        return None
    if not bars_by_date:
        return None
    bar_dates = sorted(bars_by_date)
    if entry_date < bar_dates[0] or entry_date > bar_dates[-1]:
        return None  # outside the loaded price window; leave untouched

    symbol = str(doc.get("symbol") or "")
    name = str(doc.get("name") or "")
    fill_status = entry_fillability(bars_by_date, entry_date, symbol, name)
    tracked = tracked_at or datetime.utcnow().isoformat()

    if fill_status != ENTRY_FILLED:
        updates = {
            "entry_status": fill_status,
            "entry_price": None,
            "entry_quantity": 0,
            "signal_status": SIGNAL_UNBUYABLE,
            "signal_exit_date": None,
            "signal_exit_price": None,
            "signal_return": None,
            "signal_return_net": None,
            "forward_returns": forward_returns(bars_by_date, entry_date, None),
            "tracked_at": tracked,
            "last_price_date": last_stamp,
            "tracking_complete": True,
        }
        return _diff_updates(doc, updates)

    bar = bars_by_date.get(entry_date) or {}
    entry_price = bar.get("open")
    if entry_price is None or entry_price <= 0:
        updates = {
            "entry_status": ENTRY_NO_PRICE,
            "entry_price": None,
            "entry_quantity": 0,
            "signal_status": SIGNAL_UNBUYABLE,
            "signal_exit_date": None,
            "signal_exit_price": None,
            "signal_return": None,
            "signal_return_net": None,
            "forward_returns": forward_returns(bars_by_date, entry_date, None),
            "tracked_at": tracked,
            "last_price_date": last_stamp,
            "tracking_complete": True,
        }
        return _diff_updates(doc, updates)

    match_index, stat = _first_buy_match(trades, signal_stats, entry_date)
    quantity = 0
    if match_index >= 0:
        try:
            quantity = abs(int((trades[match_index] or {}).get("quantity") or 0))
        except (TypeError, ValueError):
            quantity = 0

    if stat and stat.get("signal_status") == SIGNAL_CLOSED:
        signal_status = SIGNAL_CLOSED
        exit_date = yyyymmdd(stat.get("signal_exit_date"))
        exit_bar = bars_by_date.get(exit_date) if exit_date else None
        exit_price = (exit_bar or {}).get("open")
        if exit_price is None:
            exit_price = stat.get("signal_exit_price")
        signal_return = (exit_price / entry_price - 1.0) if exit_price else None
    else:
        signal_status = SIGNAL_OPEN
        exit_date = last_stamp
        exit_price = last_close
        if exit_price is None and stat:
            exit_price = stat.get("signal_exit_price")
        signal_return = (exit_price / entry_price - 1.0) if exit_price else None

    fwd = forward_returns(bars_by_date, entry_date, entry_price)
    complete = bool(signal_status == SIGNAL_CLOSED and all(v is not None for v in fwd.values()))
    updates = {
        "entry_status": ENTRY_FILLED,
        "entry_price": float(entry_price),
        "entry_quantity": quantity,
        "signal_status": signal_status,
        "signal_exit_date": exit_date,
        "signal_exit_price": float(exit_price) if exit_price is not None else None,
        "signal_return": signal_return,
        "signal_return_net": net_return(entry_price, exit_price, quantity),
        "forward_returns": fwd,
        "tracked_at": tracked,
        "last_price_date": last_stamp,
        "tracking_complete": complete,
    }
    return _diff_updates(doc, updates)


def build_tracking_update_from_outcome(
    doc: Mapping[str, Any],
    *,
    exit_date: Optional[str] = None,
    exit_price: Optional[float] = None,
    closed: bool = False,
    quantity: int = 0,
    bars_by_date: Mapping[str, Mapping[str, Optional[float]]],
    last_close: Optional[float],
    last_date: Optional[str],
    tracked_at: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Tracking update for schedule-driven strategies (k_regime).

    Unlike ``build_tracking_update``, the exit is given explicitly from the
    decision schedule (decision at T close -> execution at T+1 open).
    """
    entry_date = yyyymmdd(doc.get("entry_date"))
    if not entry_date:
        return None
    last_stamp = yyyymmdd(last_date)
    if not last_stamp or entry_date > last_stamp:
        return None
    if doc.get("tracking_complete"):
        return None
    if not bars_by_date:
        return None
    bar_dates = sorted(bars_by_date)
    if entry_date < bar_dates[0] or entry_date > bar_dates[-1]:
        return None

    symbol = str(doc.get("symbol") or "")
    name = str(doc.get("name") or "")
    fill_status = entry_fillability(bars_by_date, entry_date, symbol, name)
    tracked = tracked_at or datetime.utcnow().isoformat()

    if fill_status != ENTRY_FILLED:
        updates = {
            "entry_status": fill_status,
            "entry_price": None,
            "entry_quantity": 0,
            "signal_status": SIGNAL_UNBUYABLE,
            "signal_exit_date": None,
            "signal_exit_price": None,
            "signal_return": None,
            "signal_return_net": None,
            "forward_returns": forward_returns(bars_by_date, entry_date, None),
            "tracked_at": tracked,
            "last_price_date": last_stamp,
            "tracking_complete": True,
        }
        return _diff_updates(doc, updates)

    bar = bars_by_date.get(entry_date) or {}
    entry_price = bar.get("open")
    if entry_price is None or entry_price <= 0:
        updates = {
            "entry_status": ENTRY_NO_PRICE,
            "entry_price": None,
            "entry_quantity": 0,
            "signal_status": SIGNAL_UNBUYABLE,
            "signal_exit_date": None,
            "signal_exit_price": None,
            "signal_return": None,
            "signal_return_net": None,
            "forward_returns": forward_returns(bars_by_date, entry_date, None),
            "tracked_at": tracked,
            "last_price_date": last_stamp,
            "tracking_complete": True,
        }
        return _diff_updates(doc, updates)

    if closed:
        signal_status = SIGNAL_CLOSED
        exit_stamp = yyyymmdd(exit_date)
        exit_value = exit_price
        if exit_value is None and exit_stamp:
            exit_value = (bars_by_date.get(exit_stamp) or {}).get("open")
        out_exit_date = exit_stamp or None
    else:
        signal_status = SIGNAL_OPEN
        out_exit_date = last_stamp
        exit_value = last_close if last_close is not None else exit_price

    signal_return = None
    if exit_value is not None and entry_price > 0:
        signal_return = float(exit_value) / float(entry_price) - 1.0
    fwd = forward_returns(bars_by_date, entry_date, entry_price)
    complete = bool(signal_status == SIGNAL_CLOSED and all(v is not None for v in fwd.values()))
    updates = {
        "entry_status": ENTRY_FILLED,
        "entry_price": float(entry_price),
        "entry_quantity": int(quantity or 0),
        "signal_status": signal_status,
        "signal_exit_date": out_exit_date,
        "signal_exit_price": float(exit_value) if exit_value is not None else None,
        "signal_return": signal_return,
        "signal_return_net": net_return(entry_price, exit_value, quantity),
        "forward_returns": fwd,
        "tracked_at": tracked,
        "last_price_date": last_stamp,
        "tracking_complete": complete,
    }
    return _diff_updates(doc, updates)


def _diff_updates(doc: Mapping[str, Any], updates: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    changed = {
        key: value
        for key, value in updates.items()
        if key in TRACKING_FIELDS and key != "tracked_at" and doc.get(key) != value
    }
    if not changed:
        return None
    if "tracked_at" in updates:
        changed["tracked_at"] = updates["tracked_at"]
    return changed


__all__ = [
    "ENTRY_FILLED",
    "ENTRY_NO_PRICE",
    "ENTRY_PENDING",
    "ENTRY_UNBUYABLE_LIMIT_UP",
    "ENTRY_UNBUYABLE_SUSPENDED",
    "FORWARD_HORIZONS",
    "POOL_COLLECTION_V2",
    "SIGNAL_CLOSED",
    "SIGNAL_OPEN",
    "SIGNAL_PENDING",
    "SIGNAL_UNBUYABLE",
    "SNAPSHOT_FIELDS",
    "SNAPSHOT_VERSION",
    "TRACKING_FIELDS",
    "bars_by_date_from_frame",
    "build_tracking_update",
    "build_tracking_update_from_outcome",
    "entry_fillability",
    "forward_returns",
    "net_return",
    "next_trading_day",
    "prev_trading_day",
    "prior_window",
    "yyyymmdd",
]
