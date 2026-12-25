"""Simple backtest runner using quant-strategies directly.

This runner:
- Uses data-access-lib to fetch data
- Uses quant-strategies for strategy execution
- Does NOT depend on stock-execution-system or UnifiedWorker
"""

import logging
import re
import backtrader as bt
from typing import Dict, Any, Optional, Set

_PARAM_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

# Batch/task metadata keys that must never be passed to Backtrader strategies.
_RESERVED_NON_STRATEGY_KEYS = frozenset({
    "universe_value",
    "universe_type",
    "symbols_count",
    "limit_symbols",
    "symbols_preview",
    "batch_id",
    "batch_name",
    "batch_index",
    "parent_batch_id",
    "loop_id",
    "asset_type",
    "strategy_key",
    "preset",
    "name",
    "symbols",
    "start_date",
    "end_date",
    "initial_cash",
    "symbol",
    "task_id",
    "user_id",
    "index_symbol",
    "stock_name",
    "status",
    "worker_id",
    "created_at",
    "started_at",
    "completed_at",
    "error_message",
})

DEFAULT_ETF_TARGET_POSITION_PCT = 0.95
DEFAULT_INDEX_SYMBOL = "000300.SH"
_INDEX_STRATEGY_PREFIX = "IndexEnhanced"

from quant_strategies.min_bars import estimate_required_bars
from stock_data_access import StockPriceDataAccess
from stock_data_access.prices import AdjustedPriceDataAccess

from worker.ashare_broker import AShareBroker, make_ashare_feed
from worker.china_costs import AShareCommission
from worker.regime_filter import load_regime_filter, wrap_strategy_with_regime

log = logging.getLogger(__name__)

# Fail backtests when adjustment factors are missing or gap-filled.
MIN_ADJ_COVERAGE = 1.0


class SimpleBacktestRunner:
    """Direct backtest runner without external framework dependencies."""
    
    def __init__(self):
        self.data_loader = StockPriceDataAccess(minute=False)
        self.adj_loader = AdjustedPriceDataAccess()
        self._last_price_frame = None

    @staticmethod
    def _strategy_needs_index_feed(strategy_class: type) -> bool:
        return strategy_class.__name__.startswith(_INDEX_STRATEGY_PREFIX)
    
    def run_backtest(
        self,
        symbol: str,
        strategy_class: type,
        strategy_params: Optional[Dict[str, Any]] = None,
        start_date: str = None,
        end_date: str = None,
        initial_cash: float = 1_000_000,
        preset_name: Optional[str] = None,
        asset_type: str = "stock",
        regime: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Run a backtest with given parameters.
        
        Args:
            symbol: Trading symbol (e.g., '000858.SZ' or '510300.SH')
            strategy_class: Strategy class (subclass of BacktestStrategy)
            strategy_params: Strategy parameters dict
            start_date: Start date (YYYYMMDD)
            end_date: End date (YYYYMMDD)
            initial_cash: Initial cash
            preset_name: Optional preset name (e.g., 'turtle_standard', 'grid_default')
            regime: Optional bull/bear gate config:
                ``{"regime_cash": bool, "regime_index": "000300.SH",
                "regime_rule": "k_slow_anchor"}``. When enabled, buys are
                blocked outside a bull label and a held position is closed.

        Returns:
            Dictionary with backtest results
        """
        asset_type = (asset_type or "stock").lower()
        log.info(f"Starting backtest: {symbol} ({asset_type}, {start_date} to {end_date})")
        log.info(f"Strategy: {strategy_class.__name__}")
        log.info(f"Strategy class type: {type(strategy_class)}")
        log.info(f"Strategy params attribute type: {type(getattr(strategy_class, 'params', None))}")
        log.info(f"Strategy params received: {strategy_params}")
        log.info(f"Preset name: {preset_name}")
        
        try:
            # 1. Load data using data-access-lib
            log.info(f"Loading price data for {symbol}...")
            df = self._fetch_price_frame(symbol, start_date, end_date, asset_type)
            
            if df is None or df.empty:
                raise ValueError(f"No data found for {symbol} ({start_date}-{end_date})")
            
            n_bars = len(df)
            log.info(f"Loaded {n_bars} bars")

            # Resolve strategy params before the bar-count pre-check so estimates
            # see the same values that will be passed into Backtrader.
            if strategy_params is not None and hasattr(strategy_params, 'to_dict'):
                safe_params = strategy_params.to_dict()
            else:
                safe_params = (strategy_params or {}).copy() if strategy_params else {}

            log.info(f"Strategy params received: {safe_params}")

            # If preset_name is provided, load preset parameters
            if preset_name:
                try:
                    from quant_strategies.strategy_params.factory import create_strategy_with_params
                    strategy_class, preset_params = create_strategy_with_params(preset_name)
                    # Override preset params with any explicit params
                    preset_params.update(safe_params)
                    safe_params = preset_params
                    log.info(f"Loaded preset '{preset_name}' with params: {safe_params}")
                except ImportError as e:
                    log.warning(f"Could not load preset '{preset_name}': {e}, using provided parameters")

            # Old ETF tasks and loop reruns may not carry this newer Strategy Lab
            # parameter. Add it before sanitizing; unsupported strategies drop it.
            if asset_type == "etf":
                safe_params.setdefault("target_position_pct", DEFAULT_ETF_TARGET_POSITION_PCT)

            # Coerce parameter types based on strategy defaults to avoid str vs int/float issues
            safe_params = self._coerce_params(strategy_class, safe_params)
            safe_params = self._sanitize_params(strategy_class, safe_params)

            index_symbol = (
                safe_params.pop("index_symbol", None)
                or DEFAULT_INDEX_SYMBOL
            )

            # Quick pre-check: estimate minimum required bars from strategy params/class
            min_required = self._estimate_required_bars(strategy_class, safe_params)
            if n_bars < min_required:
                raise ValueError(
                    f"Not enough data for strategy {strategy_class.__name__}: "
                    f"need at least {min_required} bars, got {n_bars}"
                )

            # 2. Setup Backtrader
            cerebro = bt.Cerebro()
            cerebro.broker = AShareBroker()
            cerebro.broker.setcash(initial_cash)

            cerebro.broker.addcommissioninfo(AShareCommission())
            cerebro.broker.set_slippage_perc(
                0.001,
                slip_open=True,
                slip_match=True,
                slip_out=False,
            )

            # Add worker_mode flag for backtest context
            safe_params['worker_mode'] = 'backtest'

            regime_config = dict(regime or {})
            strategy_for_cerebro = strategy_class
            if bool(regime_config.get("regime_cash")):
                regime_filter = load_regime_filter(
                    index_symbol=str(regime_config.get("regime_index") or ""),
                    start_date=start_date,
                    end_date=end_date,
                    rule=regime_config.get("regime_rule"),
                )
                log.info(
                    "Regime filter enabled: index=%s rule=%s bars=%s distribution=%s",
                    regime_filter.index_symbol,
                    regime_filter.rule,
                    len(regime_filter),
                    regime_filter.distribution,
                )
                strategy_for_cerebro = wrap_strategy_with_regime(
                    strategy_class, regime_filter
                )

            log.info(f"Final params passed to strategy: {safe_params}")
            cerebro.addstrategy(strategy_for_cerebro, **safe_params)
            
            # 4. Add analyzers to capture trade and performance data
            cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name="tradeanalyzer")
            cerebro.addanalyzer(bt.analyzers.Transactions, _name="transactions")
            cerebro.addanalyzer(bt.analyzers.DrawDown, _name="drawdown")
            cerebro.addanalyzer(bt.analyzers.Returns, _name="returns")
            cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name="sharpe", riskfreerate=0.0)
            cerebro.addanalyzer(bt.analyzers.SQN, _name="sqn")
            
            # 5. Create data feed from DataFrame
            stock_name = self._fetch_symbol_name(symbol, asset_type=asset_type)
            feed = self._create_data_feed(df, symbol, asset_type=asset_type, stock_name=stock_name)
            cerebro.adddata(feed)

            if self._strategy_needs_index_feed(strategy_class):
                index_df = self._fetch_index_frame(index_symbol, start_date, end_date)
                if index_df is not None and not index_df.empty:
                    index_feed = self._create_data_feed(
                        index_df, index_symbol, asset_type="index", stock_name=index_symbol
                    )
                    cerebro.adddata(index_feed)
                    log.info("Added index feed %s (%d bars) for %s", index_symbol, len(index_df), strategy_class.__name__)
                else:
                    log.warning(
                        "Index feed unavailable for %s; %s runs without index filter",
                        index_symbol,
                        strategy_class.__name__,
                    )
            
            # 6. Run backtest
            log.info("Running backtest...")
            strategies = cerebro.run()
            
            # Check if strategy ran
            if not strategies:
                raise ValueError("Strategy execution failed - no strategies returned")
            
            strategy = strategies[0]
            
            # 6. Collect results
            results = self._collect_results(
                cerebro, strategy, symbol, start_date, end_date, initial_cash,
                price_frame=df,
            )
            results["asset_type"] = asset_type
            
            # Log completion with metrics
            final_value = cerebro.broker.getvalue()
            log.info(f"Backtest completed. Final value: {final_value:,.2f}")
            return results
            
        except Exception as e:
            log.error(f"Backtest failed: {e}", exc_info=True)
            raise
    
    def _fetch_price_frame(self, symbol: str, start_date: str, end_date: str, asset_type: str):
        """Fetch OHLCV data for stocks or ETFs."""
        if asset_type == "etf":
            return self._fetch_etf_frame(symbol, start_date, end_date)

        df = self.adj_loader.load_adjusted_ohlc(symbol, start_date, end_date, adjust="hfq")
        if df.empty:
            return df

        degraded = bool(df.attrs.get("adj_degraded", False))
        coverage = float(df.attrs.get("adj_coverage", 0.0))
        bfilled = bool(df.attrs.get("adj_bfilled", False))
        if degraded or coverage < MIN_ADJ_COVERAGE or bfilled:
            raise ValueError(
                f"Adjusted price data unavailable for {symbol} "
                f"({start_date}-{end_date}): adj_degraded={degraded}, "
                f"adj_coverage={coverage:.4f}, adj_bfilled={bfilled}. "
                "Possible causes: missing stock_adj_factor rows for this symbol/date "
                "range, or symbol format mismatch between volume_price and "
                "stock_adj_factor."
            )

        self._last_price_frame = df
        return df[["open", "high", "low", "close", "pre_close", "volume", "adj_factor"]].copy()

    def _fetch_etf_frame(self, symbol: str, start_date: str, end_date: str):
        """Fetch ETF daily bars from quant_data.etf_daily."""
        import pandas as pd
        from stock_data_access.mongo_context import get_db

        db = get_db()
        cursor = db["etf_daily"].find(
            {
                "ts_code": symbol,
                "trade_date": {"$gte": start_date, "$lte": end_date},
            },
            {
                "_id": 0,
                "trade_date": 1,
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "vol": 1,
                "volume": 1,
            },
        ).sort("trade_date", 1)
        docs = list(cursor)
        if not docs:
            return pd.DataFrame()

        df = pd.DataFrame(docs)
        df["volume"] = df.get("volume", df.get("vol", 0))
        df["trade_date"] = pd.to_datetime(df["trade_date"], format="mixed")
        return df.set_index("trade_date").sort_index()[["open", "high", "low", "close", "volume"]]

    def _fetch_index_frame(self, symbol: str, start_date: str, end_date: str):
        """Fetch index OHLCV aligned for IndexEnhanced* strategies."""
        import pandas as pd
        from stock_data_access.mongo_context import get_db

        cursor = get_db()["index_prices"].find(
            {
                "ts_code": symbol,
                "trade_date": {"$gte": start_date, "$lte": end_date},
            },
            {
                "_id": 0,
                "trade_date": 1,
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "vol": 1,
                "volume": 1,
            },
        ).sort("trade_date", 1)
        docs = list(cursor)
        if not docs:
            return pd.DataFrame()

        df = pd.DataFrame(docs)
        df["volume"] = df.get("volume", df.get("vol", 0))
        df["trade_date"] = pd.to_datetime(df["trade_date"], format="mixed")
        for col in ("open", "high", "low", "close"):
            if col not in df.columns:
                df[col] = df["close"]
        return df.set_index("trade_date").sort_index()[["open", "high", "low", "close", "volume"]]

    def _create_data_feed(self, df, symbol, asset_type: str = "stock", stock_name: str = ""):
        """Create a Backtrader PandasData feed from DataFrame."""
        import pandas as pd

        if not isinstance(df.index, pd.DatetimeIndex):
            df = df.copy()
            df.index = pd.to_datetime(df.index, format='%Y%m%d')

        if asset_type in ("etf", "index"):
            class NamedPandasData(bt.feeds.PandasData):
                params = ()

            data_df = df.copy()
            dt_index = pd.to_datetime(data_df.index)
            data_df = data_df.set_index(dt_index).sort_index()
            data = NamedPandasData(dataname=data_df)
            data.symbol = symbol
            data._name = symbol
            data.stock_name = stock_name or symbol
            return data

        return make_ashare_feed(df, symbol, stock_name=stock_name or symbol)

    def _fetch_symbol_name(self, symbol: str, asset_type: str = "stock") -> str:
        if asset_type == "etf":
            from stock_data_access.mongo_context import get_db

            doc = get_db()["etf_basic"].find_one({"ts_code": symbol}, {"_id": 0, "name": 1})
            return (doc or {}).get("name") or symbol

        from stock_data_access import StockPriceDataAccess

        loader = StockPriceDataAccess(minute=False)
        name_map = loader.fetch_names([symbol])
        return name_map.get(symbol, symbol)

    def _estimate_required_bars(self, strategy_class: type, strategy_params: Optional[Dict[str, Any]] = None) -> int:
        """Minimum bars this strategy needs before its indicators are usable.

        Shared with the API, which runs the same estimate at submit time to
        reject date ranges that cannot possibly produce enough bars.
        """
        return estimate_required_bars(strategy_class, strategy_params)

    def _strategy_param_names(self, strategy_class: type) -> Set[str]:
        """Collect declared Backtrader param names from the strategy class MRO."""
        names: Set[str] = set()
        for klass in strategy_class.__mro__:
            raw_defaults = klass.__dict__.get("params")
            if raw_defaults is None:
                continue
            if isinstance(raw_defaults, (list, tuple)):
                for item in raw_defaults:
                    if isinstance(item, (list, tuple)) and len(item) >= 1:
                        names.add(str(item[0]))
                continue
            if isinstance(raw_defaults, dict):
                names.update(str(k) for k in raw_defaults.keys())
                continue
            getkeys = getattr(raw_defaults, "_getkeys", None)
            if callable(getkeys):
                try:
                    names.update(str(k) for k in getkeys())
                except Exception:
                    pass
        return names

    def _sanitize_params(self, strategy_class: type, params: Dict[str, Any]) -> Dict[str, Any]:
        """Drop invalid keys (e.g. AI combo labels, batch metadata) before passing kwargs."""
        allowed = self._strategy_param_names(strategy_class)
        sanitized: Dict[str, Any] = {}

        for key, value in (params or {}).items():
            if not isinstance(key, str):
                continue
            key = key.strip()
            if not key or key in _RESERVED_NON_STRATEGY_KEYS:
                log.warning(
                    "Ignoring reserved/non-strategy param %r for %s",
                    key,
                    strategy_class.__name__,
                )
                continue
            if allowed and key not in allowed:
                if _PARAM_NAME_RE.match(key):
                    log.warning(
                        "Ignoring unknown strategy param %r for %s",
                        key,
                        strategy_class.__name__,
                    )
                else:
                    log.warning(
                        "Ignoring invalid strategy param key %r for %s",
                        key,
                        strategy_class.__name__,
                    )
                continue
            if not allowed and not _PARAM_NAME_RE.match(key):
                log.warning(
                    "Ignoring invalid strategy param key %r for %s",
                    key,
                    strategy_class.__name__,
                )
                continue
            sanitized[key] = value
        return sanitized

    def _coerce_params(self, strategy_class: type, params: Dict[str, Any]) -> Dict[str, Any]:
        """Convert stringified numeric params to correct types using strategy_class.params defaults."""
        coerced = params.copy()

        raw_defaults = getattr(strategy_class, 'params', None)
        defaults = {}

        # Extract defaults from tuple/list of pairs or dict-like structures
        if isinstance(raw_defaults, (list, tuple)):
            for item in raw_defaults:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    name, default = item[0], item[1]
                    defaults[name] = default
        elif isinstance(raw_defaults, dict):
            defaults = dict(raw_defaults)
        else:
            # Unknown structure (e.g., a type), skip default-based coercion
            defaults = {}

        # First pass: use defaults to guide casting
        for key, default in defaults.items():
            if key not in coerced:
                continue
            val = coerced[key]

            # Skip None or already proper type
            if val is None:
                continue

            # If value is string, try to cast based on default's type
            if isinstance(val, str):
                target_type = type(default)
                try:
                    if target_type is bool:
                        coerced[key] = val.lower() in ('1', 'true', 'yes', 'y', 't')
                    elif target_type is int:
                        coerced[key] = int(float(val))
                    elif target_type is float:
                        coerced[key] = float(val)
                    else:
                        # Fallback: try float then int
                        coerced[key] = float(val)
                except Exception:
                    # leave as-is if conversion fails
                    pass
            else:
                # If default is int but value is float like 0.0, cast to int
                if isinstance(default, int) and isinstance(val, float):
                    coerced[key] = int(val)

        # Second pass: generic numeric coercion for any remaining string values
        for key, val in list(coerced.items()):
            if not isinstance(val, str):
                continue
            v = val.strip()
            if v == '':
                continue
            # Bool strings
            low = v.lower()
            if low in ('true', 'false'):
                coerced[key] = (low == 'true')
                continue
            # Numeric strings
            try:
                as_float = float(v)
                if as_float.is_integer():
                    coerced[key] = int(as_float)
                else:
                    coerced[key] = as_float
            except Exception:
                # non-numeric, leave as-is
                pass

        return coerced
    
    def _collect_results(
        self,
        cerebro,
        strategy,
        symbol,
        start_date,
        end_date,
        initial_cash,
        price_frame=None,
    ) -> Dict[str, Any]:
        """Collect backtest results from Backtrader in API-compatible format.
        
        Returns structure matching BacktestResultReport:
        {
            'metrics': BacktestResultMetrics,
            'trades': List[BacktestTrade],
            'equity_curve': List[BacktestEquityPoint]
        }
        """
        final_value = cerebro.broker.getvalue()
        profit = final_value - initial_cash
        profit_pct = (profit / initial_cash * 100) if initial_cash > 0 else 0
        
        # Extract performance metrics from analyzers
        metrics = self._extract_metrics(strategy, profit_pct, price_frame=price_frame)
        metrics.update(self._extract_invested_metrics(strategy, profit, initial_cash))
        
        # Extract and format trades for API
        trades = self._extract_api_trades(strategy)
        
        # Get equity curve from broker's value history
        equity_curve = self._extract_equity_curve(strategy)
        
        # Return in API-compatible format
        results = {
            'metrics': metrics,
            'trades': trades,
            'equity_curve': equity_curve,
        }
        last_bar = self._last_bar_summary(price_frame)
        if last_bar:
            results.update(last_bar)
        results['pending_orders'] = self._extract_pending_orders(cerebro, last_bar)

        return results

    @staticmethod
    def _extract_pending_orders(cerebro, last_bar: Optional[Dict[str, Any]]) -> list:
        """Orders submitted on the final bar and still unfilled at end of run.

        A strategy ``next()`` on the last bar can submit a market order that
        would fill at the next bar's open.  The screening job turns those
        pending BUY intents into next-day executable pool signals.
        """
        pending_statuses = {
            getattr(bt.Order, "Created", 0),
            getattr(bt.Order, "Submitted", 1),
            getattr(bt.Order, "Accepted", 2),
            getattr(bt.Order, "Partial", 3),
        }
        raw_orders = getattr(cerebro.broker, "orders", None)
        if isinstance(raw_orders, dict):
            broker_orders = list(raw_orders.values())
        elif isinstance(raw_orders, (list, tuple)):
            broker_orders = raw_orders
        else:
            try:
                broker_orders = list(raw_orders) if raw_orders is not None else []
            except TypeError:
                broker_orders = []
        out = []
        for order in broker_orders:
            status = getattr(order, "status", None)
            if status not in pending_statuses:
                continue
            size = getattr(order, "size", None)
            try:
                quantity = abs(int(size)) if size is not None else 0
            except (TypeError, ValueError):
                quantity = 0
            out.append({
                "action": "buy" if order.isbuy() else "sell",
                "quantity": quantity,
                "signal_date": (last_bar or {}).get("last_date"),
                "signal_price": (last_bar or {}).get("last_close"),
                "order_ref": getattr(order, "ref", None),
            })
        return out

    @staticmethod
    def _last_bar_summary(price_frame) -> Dict[str, Any]:
        """Latest bar close/date for marking open signal-level returns."""
        if price_frame is None or getattr(price_frame, 'empty', True):
            return {}
        try:
            closes = price_frame['close']
            last_close = float(closes.iloc[-1] if hasattr(closes, 'iloc') else closes[-1])
        except Exception:
            return {}
        summary: Dict[str, Any] = {'last_close': last_close}
        try:
            raw = price_frame.index[-1]
            if hasattr(raw, 'strftime'):
                stamp = raw.strftime('%Y%m%d')
            else:
                digits = str(raw).replace('-', '').replace('/', '').replace(' ', '')[:8]
                stamp = digits if len(digits) == 8 and digits.isdigit() else ''
            if stamp:
                summary['last_date'] = stamp
        except Exception:
            pass
        return summary

    def _extract_metrics(self, strategy, total_return_pct, price_frame=None) -> Dict[str, Any]:
        """Extract performance metrics matching BacktestResultMetrics schema.
        
        Note: Returns metrics in decimal format (0-1 range) for frontend display.
        Frontend will multiply by 100 to show percentages.
        """
        metrics = {
            'total_return': total_return_pct / 100,  # Convert to decimal
            'sharpe_ratio': None,
            'max_drawdown': None,
            'win_rate': None,
            'total_trades': None,
            'calmar_ratio': None,
            'sortino_ratio': None,
            'sqn': None,
            'ulcer_index': None,
            'max_drawdown_len': None,
            'benchmark_return': None,
            'excess_return': None,
        }
        
        if not hasattr(strategy, 'analyzers'):
            return metrics
        
        # Extract Returns (Backtrader returns decimal, keep as decimal for API)
        try:
            returns_analyzer = strategy.analyzers.getbyname('returns')
            returns_data = returns_analyzer.get_analysis()
            rtot = returns_data.get('rtot', 0)
            log.info(f"[DEBUG] Returns analyzer rtot: {rtot}")
            # Keep as decimal (e.g., 0.0147 for 1.47%)
            metrics['total_return'] = rtot
        except Exception as e:
            log.warning(f"[DEBUG] Failed to extract returns: {e}")
            pass
        
        # Extract Sharpe Ratio
        try:
            sharpe_analyzer = strategy.analyzers.getbyname('sharpe')
            sharpe_data = sharpe_analyzer.get_analysis()
            sharpe_ratio = sharpe_data.get('sharperatio', None)
            metrics['sharpe_ratio'] = sharpe_ratio if sharpe_ratio is not None else 0.0
        except Exception:
            metrics['sharpe_ratio'] = 0.0

        try:
            sqn_analyzer = strategy.analyzers.getbyname('sqn')
            sqn_data = sqn_analyzer.get_analysis()
            metrics['sqn'] = sqn_data.get('sqn', None)
        except Exception:
            metrics['sqn'] = None
        
        # Extract Max Drawdown (Backtrader returns percentage value like 3.69 for 3.69%)
        try:
            dd_analyzer = strategy.analyzers.getbyname('drawdown')
            dd_data = dd_analyzer.get_analysis()
            dd_value = dd_data.get('max', {}).get('drawdown', 0)
            dd_len = dd_data.get('max', {}).get('len', 0)
            log.info(f"[DEBUG] Drawdown analyzer value: {dd_value}")
            # Backtrader returns percentage (e.g., 3.69 for 3.69%), convert to decimal (0.0369)
            metrics['max_drawdown'] = dd_value / 100
            metrics['max_drawdown_len'] = dd_len
            annual_return = metrics.get('total_return', 0.0) or 0.0
            if metrics['max_drawdown'] and metrics['max_drawdown'] > 0:
                metrics['calmar_ratio'] = annual_return / metrics['max_drawdown']
        except Exception as e:
            log.warning(f"[DEBUG] Failed to extract drawdown: {e}")
            pass
        
        # Extract Trade Stats
        try:
            ta = strategy.analyzers.getbyname('tradeanalyzer')
            ta_data = ta.get_analysis()
            total_closed = ta_data.get('total', {}).get('closed', 0)
            won_total = ta_data.get('won', {}).get('total', 0)
            log.info(f"[DEBUG] Trade analyzer - total_closed: {total_closed}, won_total: {won_total}")
            
            metrics['total_trades'] = total_closed
            # Calculate win rate as decimal (e.g., 1.0 for 100%)
            metrics['win_rate'] = (won_total / total_closed) if total_closed > 0 else 0
            log.info(f"[DEBUG] Calculated win_rate: {metrics['win_rate']}")
        except Exception as e:
            log.warning(f"[DEBUG] Failed to extract trade stats: {e}")
            pass

        equity_history = getattr(strategy, 'equity_history', []) or []
        if equity_history:
            metrics.update(self._equity_derived_metrics(equity_history))

        if price_frame is not None:
            bench = self._benchmark_return(price_frame)
            metrics['benchmark_return'] = bench
            strategy_return = metrics.get('total_return')
            if bench is not None and strategy_return is not None:
                metrics['excess_return'] = strategy_return - bench
        
        return metrics

    def _equity_derived_metrics(self, equity_history) -> Dict[str, Any]:
        """Compute Sortino and Ulcer Index from equity history."""
        import math

        values = [float(v) for _, v in equity_history if v is not None]
        if len(values) < 2:
            return {'sortino_ratio': None, 'ulcer_index': None}

        returns = []
        for prev, curr in zip(values[:-1], values[1:]):
            if prev > 0:
                returns.append((curr / prev) - 1.0)

        if not returns:
            return {'sortino_ratio': None, 'ulcer_index': None}

        mean_ret = sum(returns) / len(returns)
        downside = [r for r in returns if r < 0]
        if downside:
            downside_dev = math.sqrt(sum(r * r for r in downside) / len(downside))
            sortino = (mean_ret / downside_dev) * math.sqrt(252) if downside_dev > 0 else None
        else:
            sortino = None

        peak = values[0]
        squared_drawdowns = []
        for value in values:
            peak = max(peak, value)
            if peak > 0:
                dd_pct = (peak - value) / peak * 100.0
                squared_drawdowns.append(dd_pct * dd_pct)
        ulcer = math.sqrt(sum(squared_drawdowns) / len(squared_drawdowns)) if squared_drawdowns else None

        return {'sortino_ratio': sortino, 'ulcer_index': ulcer}

    def _benchmark_return(self, price_frame) -> Optional[float]:
        """Buy-and-hold return over the loaded price window."""
        try:
            closes = price_frame["close"]
            if hasattr(closes, "iloc"):
                first = float(closes.iloc[0])
                last = float(closes.iloc[-1])
            else:
                first = float(closes[0])
                last = float(closes[-1])
            if first <= 0:
                return None
            return (last / first) - 1.0
        except Exception:
            return None

    def _extract_invested_metrics(self, strategy, total_profit: float, initial_cash: float) -> Dict[str, Any]:
        """Calculate capital deployment metrics from the strategy trade log."""
        trades_log = getattr(strategy, 'trades_log', []) or []
        max_invested_cash = 0.0
        gross_buy_value = 0.0

        for trade in trades_log:
            try:
                action = str(trade.get('action', '')).lower()
                price = float(trade.get('price', 0) or 0)
                size = abs(float(trade.get('size', 0) or 0))
                position_after = abs(float(trade.get('position_after', 0) or 0))
                avg_cost = float(trade.get('avg_cost', 0) or 0)
            except (TypeError, ValueError):
                continue

            if action == 'buy':
                gross_buy_value += price * size
            if position_after > 0 and avg_cost > 0:
                max_invested_cash = max(max_invested_cash, position_after * avg_cost)

        invested_cash = max(max_invested_cash, gross_buy_value if max_invested_cash <= 0 else 0.0)
        invested_return = (total_profit / invested_cash) if invested_cash > 0 else None
        capital_utilization = (invested_cash / initial_cash) if initial_cash > 0 and invested_cash > 0 else 0.0

        return {
            'invested_cash': invested_cash,
            'invested_return': invested_return,
            'capital_utilization': capital_utilization,
        }
    
    def _extract_api_trades(self, strategy) -> list:
        """Extract trades in API format matching BacktestTrade schema.
        
        BacktestTrade schema:
        - datetime: str
        - action: str (buy/sell)
        - price: float
        - quantity: int
        - commission: float
        - pnl: float
        - cumulative_pnl: float
        """
        trades = []
        
        # Try strategy's own trades_log first
        strategy_trades = getattr(strategy, 'trades_log', [])
        if strategy_trades:
            for trade in strategy_trades:
                # Normalize action to lowercase for API compatibility
                action = trade.get('action', 'unknown')
                if isinstance(action, str):
                    action = action.lower()  # Convert 'BUY'/'SELL' to 'buy'/'sell'
                
                api_trade = {
                    'datetime': trade.get('datetime').strftime('%Y-%m-%d %H:%M:%S') if hasattr(trade.get('datetime'), 'strftime') else str(trade.get('datetime', '')),
                    'action': action,
                    'price': float(trade.get('price', 0)),
                    'quantity': int(trade.get('size', 0)),  # Map 'size' to 'quantity'
                    'commission': 0.0,  # Strategy trades_log doesn't track commission
                    'pnl': float(trade.get('realized_pl', 0)),
                    'cumulative_pnl': float(trade.get('cum_pl', 0))
                }
                trades.append(api_trade)
        
        return trades
    
    def _extract_equity_curve(self, strategy) -> list:
        """Extract equity curve matching BacktestEquityPoint schema.
        
        BacktestEquityPoint schema:
        - date: str
        - value: float
        """
        equity_curve = []
        equity_history = getattr(strategy, 'equity_history', [])
        
        if equity_history:
            for date, value in equity_history:
                equity_curve.append({
                    'date': date.strftime('%Y-%m-%d') if hasattr(date, 'strftime') else str(date),
                    'value': float(value)
                })
        
        return equity_curve
    
    def _get_trade_analyzer_dict(self, analyzer):
        """Convert trade analyzer to dictionary."""
        try:
            return analyzer.get_analysis()
        except Exception:
            return {}
    
    def _format_trades_from_analyzer(self, ta_dict):
        """Format trade data from trade analyzer."""
        trades = []
        
        if not ta_dict:
            return trades
        
        # The trade analyzer provides summary stats, not individual trades
        # We can create a summary of trades based on the analyzer data
        total_closed = ta_dict.get('total', {}).get('closed', 0)
        
        # If there are closed trades, we can extract some stats
        if total_closed > 0:
            ta_dict.get('won', {}).get('total', 0)
            ta_dict.get('lost', {}).get('total', 0)
            
            # This is just summary info, actual trade details would need to be captured during execution
            for i in range(total_closed):
                trades.append({
                    'id': i,
                    'status': 'closed',
                    'pnl': 0,  # Placeholder - actual data would come from strategy
                    'size': 0, # Placeholder
                    'entry_price': 0, # Placeholder
                    'exit_price': 0, # Placeholder
                })
        
        return trades
    
    def _format_trades_from_transactions(self, transactions_data):
        """Format trade data from transactions analyzer."""
        trades = []
        
        # Transactions analyzer provides transaction data in the format:
        # {datetime: [(order_ref, size, price, comm, pnl, value), ...]}
        for dt, transactions_list in transactions_data.items():
            for trans in transactions_list:
                print("len(trans) is", len(trans))
                if len(trans) >= 6:                  
                    # Format: (order_ref, size, price, comm, pnl, value)
                    order_ref = trans[0]
                    size = trans[1]
                    price = trans[2]
                    comm = trans[3]
                    pnl = trans[4]
                    value = trans[5]
                    
                    trades.append({
                        'datetime': str(dt),
                        'order_ref': order_ref,
                        'size': size,
                        'price': price,
                        'commission': comm,
                        'pnl': pnl,
                        'value': value
                    })
                elif len(trans) >= 5:
                    # Format: (order_ref, size, price, comm, pnl)
                    print("**********")
                    print(trans)
                    order_ref = trans[0]
                    size = trans[1]
                    price = trans[2]
                    comm = trans[3]
                    pnl = trans[4]
                    
                    trades.append({
                        'datetime': str(dt),
                        'order_ref': order_ref,
                        'size': size,
                        'price': price,
                        'commission': comm,
                        'pnl': pnl,
                        'value': 0  # Default if not provided
                    })
                elif len(trans) >= 4:
                    # Some transactions might have fewer fields: (order_ref, size, price, comm)
                    order_ref = trans[0]
                    size = trans[1]
                    price = trans[2]
                    comm = trans[3]
                    
                    trades.append({
                        'datetime': str(dt),
                        'order_ref': order_ref,
                        'size': size,
                        'price': price,
                        'commission': comm,
                        'pnl': 0,  # Default if not provided
                        'value': 0  # Default if not provided
                    })
        
        return trades


__all__ = ["SimpleBacktestRunner"]
