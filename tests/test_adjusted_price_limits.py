# coding: utf-8
"""2026-12-09：复权回测的涨跌停按复权昨收计算。

库里 preClose 是不复权价。前复权回测 000858.SZ 2024-03-07 限价 124.63 的卖单，
按不复权昨收 139.06 算跌停 125.15 被误拒；复权昨收 126.07 对应跌停 113.46，应放行。
"""
import datetime
from types import SimpleNamespace

import pandas as pd

from khFrame import KhQuantFramework, PendingOrderManager
from khTrade import KhTradeManager

CODE = "000858.SZ"
# 2024-03-07 前复权行情（数值取自实例；preClose 为库里不复权昨收）
BAR = {"open": 125.8, "high": 126.3, "low": 124.5, "close": 125.0, "volume": 1000, "preClose": 139.06}


class _Source:
    def __init__(self, closes):
        self.closes = closes
        self.calls = []

    def get_market_data(self, **kwargs):
        self.calls.append(kwargs)
        if not self.closes:
            return {}
        cols = [d for d, _ in self.closes]
        return {"close": pd.DataFrame([[v for _, v in self.closes]], index=[kwargs["stock_list"][0]], columns=cols)}


def _framework(dividend_type="front", closes=(("20240305", 125.5), ("20240306", 126.07)), period="1d"):
    fw = KhQuantFramework.__new__(KhQuantFramework)
    fw.price_decimals = 2
    fw._match_config = {"price_limit": {"enabled": True}, "volume_limit": {"enabled": False}}
    fw.config = SimpleNamespace(config_dict={"data": {"dividend_type": dividend_type}})
    fw._loaded_data_period = period
    fw._current_bar_dt = datetime.datetime(2024, 3, 7, 9, 31)
    fw.data_source_mgr = _Source(list(closes))
    config = SimpleNamespace(
        config_dict={"backtest": {"trade_cost": {
            "min_commission": 0.0, "commission_rate": 0.0, "stamp_tax_rate": 0.0,
            "flow_fee": 0.0, "transfer_fee_enabled": False,
            "slippage": {"type": "tick", "tick_size": 0.01, "tick_count": 0},
        }}},
        run_mode="backtest", account_id="test",
    )
    fw.trade_mgr = KhTradeManager(config, fw)
    fw.trade_mgr.assets = {"cash": 1e6, "total_asset": 1e6, "market_value": 0.0}
    fw.trade_mgr.pre_close_resolver = fw._adjusted_pre_close
    fw.pending_order_mgr = PendingOrderManager(fw._match_config)
    fw.pending_order_mgr.pre_close_resolver = fw._match_pre_close_for_limits
    return fw


SELL = {"code": CODE, "action": "sell", "price": 124.63, "volume": 100, "order_type": "limit"}


def test_front_adjusted_backtest_uses_previous_adjusted_close():
    fw = _framework()
    assert fw.trade_mgr.resolve_pre_close(CODE, BAR) == 126.07
    assert fw.trade_mgr.get_price_limits(CODE, BAR) == (138.68, 113.46)
    ok, reason = fw._check_order_price_within_limits(SELL, BAR)
    assert ok, reason
    call = fw.data_source_mgr.calls[0]
    assert call["dividend_type"] == "front" and call["period"] == "1d"
    assert call["end_time"] == "20240306"


def test_pending_path_uses_same_adjusted_pre_close():
    fw = _framework()
    assert fw.pending_order_mgr._check_price_limit_for_pending(dict(SELL), BAR) is True


def test_adjusted_pre_close_is_cached_per_day():
    fw = _framework()
    fw.trade_mgr.resolve_pre_close(CODE, BAR)
    fw.trade_mgr.resolve_pre_close(CODE, BAR)
    assert len(fw.data_source_mgr.calls) == 1


def test_no_adjustment_keeps_raw_pre_close():
    fw = _framework(dividend_type="none")
    raw_bar = dict(BAR, open=139.0, high=140.0, low=125.2, close=126.0)
    assert fw.trade_mgr.resolve_pre_close(CODE, raw_bar) == 139.06
    assert not fw.data_source_mgr.calls
    ok, _ = fw._check_order_price_within_limits(SELL, raw_bar)
    assert not ok  # 不复权口径下 124.63 确实低于跌停 125.15


def test_tick_keeps_last_close():
    fw = _framework(period="tick")
    assert fw.trade_mgr.resolve_pre_close(CODE, {"lastClose": 10.0, "lastPrice": 10.1}) == 10.0


def test_missing_daily_data_skips_check_instead_of_rejecting():
    fw = _framework(closes=())
    assert fw.trade_mgr.get_price_limits(CODE, BAR) is None
    ok, _ = fw._check_order_price_within_limits(SELL, BAR)
    assert ok


def test_without_pre_close_field_limits_are_the_same():
    """2026-12-26：没勾选前收价也照样检查（以前行情没有 preClose 就不检查）。"""
    fw = _framework()
    bar = {k: v for k, v in BAR.items() if k != "preClose"}
    assert fw.trade_mgr.get_price_limits(CODE, bar) == (138.68, 113.46)
