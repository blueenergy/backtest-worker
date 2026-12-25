"""Per-signal return metrics for strategy stock pool rows.

``hist_return`` (the pool's "路径收益") is a symbol-level backtest account
result.  This module computes the signal-level price return of each BUY:
fill price to the paired SELL fill, or to the latest close while the lot is
still open.  Fees are not included.

Two allocation modes are supported:

* quantity (default for Backtrader strategies): FIFO lot allocation using
  trade ``quantity`` so pyramided buys / partial sells map to the right BUY.
* event (``by_quantity=False``): strictly alternating BUY -> SELL pairs,
  used by k_regime schedule trades whose quantity is 0.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any, Deque, Dict, List, Mapping, Optional, Sequence


def _as_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _positive_int(value: Any) -> int:
    number = _as_float(value)
    if number is None or number <= 0:
        return 0
    return int(number)


def _action(trade: Mapping[str, Any]) -> str:
    return str(trade.get("action") or "").strip().lower()


def _trade_date(trade: Mapping[str, Any]) -> str:
    raw = trade.get("date") or trade.get("datetime") or ""
    digits = str(raw).strip().replace("-", "").replace("/", "").replace(" ", "")[:8]
    return digits if len(digits) == 8 and digits.isdigit() else ""


def _closed_result(exit_price: float, buy_price: float, exit_date: str) -> Dict[str, Any]:
    return {
        "signal_return": (exit_price / buy_price - 1.0) if buy_price > 0 else None,
        "signal_status": "closed",
        "signal_exit_date": exit_date or None,
        "signal_exit_price": exit_price,
    }


def _open_result(
    *,
    buy_price: float,
    total_qty: int,
    closed_qty: int,
    closed_value: float,
    last_close: Optional[float],
    last_date: Optional[str],
) -> Dict[str, Any]:
    """Mark an open lot to the latest close, blending any realized portion."""
    exit_date = last_date or None
    if buy_price <= 0:
        return {
            "signal_return": None,
            "signal_status": "open",
            "signal_exit_date": exit_date,
            "signal_exit_price": None,
        }
    if last_close is None or total_qty <= 0:
        # Partial realization without a latest close: still report the
        # realized portion so the row is not silently blank when possible.
        if closed_qty > 0 and closed_qty >= total_qty:
            return _closed_result(closed_value / closed_qty, buy_price, exit_date or "")
        return {
            "signal_return": None,
            "signal_status": "open",
            "signal_exit_date": exit_date,
            "signal_exit_price": None,
        }
    open_qty = max(total_qty - closed_qty, 0)
    total_value = closed_value + open_qty * last_close
    avg_exit = total_value / total_qty
    return {
        "signal_return": avg_exit / buy_price - 1.0,
        "signal_status": "open",
        "signal_exit_date": exit_date,
        "signal_exit_price": avg_exit,
    }


def _fifo_quantity_returns(
    trades: Sequence[Mapping[str, Any]],
    *,
    last_close: Optional[float],
    last_date: Optional[str],
) -> List[Optional[Dict[str, Any]]]:
    results: List[Optional[Dict[str, Any]]] = [None] * len(trades)
    lots: Deque[Dict[str, Any]] = deque()

    for index, trade in enumerate(trades):
        action = _action(trade)
        price = _as_float(trade.get("price"))
        if action == "buy":
            qty = _positive_int(trade.get("quantity"))
            if price is None or price <= 0 or qty <= 0:
                continue
            lots.append(
                {
                    "index": index,
                    "buy_price": price,
                    "qty": qty,
                    "closed_qty": 0,
                    "closed_value": 0.0,
                    "exit_date": "",
                }
            )
        elif action == "sell":
            qty = _positive_int(trade.get("quantity"))
            if price is None or price <= 0 or qty <= 0:
                continue
            date = _trade_date(trade)
            remaining = qty
            while remaining > 0 and lots:
                lot = lots[0]
                open_qty = lot["qty"] - lot["closed_qty"]
                if open_qty <= 0:
                    lots.popleft()
                    continue
                take = min(remaining, open_qty)
                lot["closed_qty"] += take
                lot["closed_value"] += take * price
                lot["exit_date"] = date or lot["exit_date"]
                remaining -= take
                if lot["closed_qty"] >= lot["qty"]:
                    lots.popleft()
                    results[lot["index"]] = _closed_result(
                        lot["closed_value"] / lot["closed_qty"],
                        lot["buy_price"],
                        lot["exit_date"],
                    )

    while lots:
        lot = lots.popleft()
        results[lot["index"]] = _open_result(
            buy_price=lot["buy_price"],
            total_qty=lot["qty"],
            closed_qty=lot["closed_qty"],
            closed_value=lot["closed_value"],
            last_close=last_close,
            last_date=last_date,
        )
    return results


def _event_returns(
    trades: Sequence[Mapping[str, Any]],
    *,
    last_close: Optional[float],
    last_date: Optional[str],
) -> List[Optional[Dict[str, Any]]]:
    results: List[Optional[Dict[str, Any]]] = [None] * len(trades)
    pending: Deque[int] = deque()

    for index, trade in enumerate(trades):
        action = _action(trade)
        price = _as_float(trade.get("price"))
        date = _trade_date(trade)
        if action == "buy":
            pending.append(index)
        elif action == "sell" and price is not None and price > 0:
            if not pending:
                continue
            buy_index = pending.popleft()
            buy_price = _as_float(trades[buy_index].get("price"))
            if buy_price is None or buy_price <= 0:
                continue
            results[buy_index] = _closed_result(price, buy_price, date)

    for buy_index in pending:
        buy_price = _as_float(trades[buy_index].get("price"))
        if buy_price is None or buy_price <= 0:
            continue
        if last_close is None or last_close <= 0:
            results[buy_index] = {
                "signal_return": None,
                "signal_status": "open",
                "signal_exit_date": last_date or None,
            }
            continue
        results[buy_index] = {
            "signal_return": last_close / buy_price - 1.0,
            "signal_status": "open",
            "signal_exit_date": last_date or None,
            "signal_exit_price": last_close,
        }
    return results


def compute_signal_returns(
    trades: Sequence[Mapping[str, Any]] | None,
    *,
    last_close: Any = None,
    last_date: Optional[str] = None,
    by_quantity: bool = True,
) -> List[Optional[Dict[str, Any]]]:
    """Compute per-BUY signal returns aligned with ``trades`` by index.

    Non-BUY positions in the returned list are ``None``.  Buys that cannot be
    priced get an entry with ``signal_return=None`` so the row still exposes
    its status.
    """
    items = list(trades or [])
    close = _as_float(last_close)
    stamp = str(last_date or "").strip().replace("-", "")[:8]
    last_stamp = stamp if len(stamp) == 8 and stamp.isdigit() else None

    if by_quantity:
        has_quantities = any(
            _action(trade) == "buy" and _positive_int(trade.get("quantity")) > 0
            for trade in items
        )
        if has_quantities:
            return _fifo_quantity_returns(items, last_close=close, last_date=last_stamp)
    return _event_returns(items, last_close=close, last_date=last_stamp)
