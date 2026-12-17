# coding: utf-8
"""khFrame / khTrade 回测内核修复回归测试（由 V3 3.5.0 移植）。

覆盖：省内存档回测时钟、非正价拒单、持仓估值不用非正价、价格取整、
涨跌停价精度与创业板日期、市价单一字板拒单、切段清 khHistory 框架缓存。
"""
import datetime
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import khFrame
from khFrame import KhQuantFramework, PendingOrderManager, _LazyCurrentData, _remember_callback_clock
from khTrade import KhTradeManager, calc_price_limits, limit_rate_for
from khTz import cn_timestamp


def _cn_ts(text):
    return int(cn_timestamp(datetime.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")))


# ---------------------------------------------------------------- 省内存档回测时钟
def _lazy_data(current_time=100):
    df = pd.DataFrame({"time": [100], "close": [10.0]})
    return _LazyCurrentData(
        ["000001.SZ"], {"000001.SZ"}, {"000001.SZ": df},
        {"000001.SZ": {100: 0}}, current_time, False, True,
        {"000001.SZ": {"time": 0, "close": 1}},
    )


def test_lazy_current_data_updates_callback_clock():
    fw = SimpleNamespace(_kh_callback_clock=datetime.datetime(2024, 1, 2))
    data = _lazy_data()
    data["__current_time__"] = {"datetime": "2024-01-22 09:30:00"}
    _remember_callback_clock(fw, data)
    assert fw._kh_callback_clock == datetime.datetime(2024, 1, 22, 9, 30)

    forked = data.fork()
    forked["__current_time__"] = {"_dt": datetime.datetime(2024, 1, 23, 8, 30)}
    _remember_callback_clock(fw, forked)
    assert fw._kh_callback_clock == datetime.datetime(2024, 1, 23, 8, 30)


def test_plain_dict_still_supported_and_garbage_ignored():
    fw = SimpleNamespace(_kh_callback_clock=None)
    _remember_callback_clock(fw, {"__current_time__": {"datetime": "2024-02-01 15:00:00"}})
    assert fw._kh_callback_clock == datetime.datetime(2024, 2, 1, 15, 0)
    _remember_callback_clock(fw, None)
    _remember_callback_clock(fw, [1, 2])
    assert fw._kh_callback_clock == datetime.datetime(2024, 2, 1, 15, 0)


# ---------------------------------------------------------------- 非正价拒单
def _trade_mgr(cash=1_000_000.0, slippage=None):
    config = SimpleNamespace(
        config_dict={"backtest": {"trade_cost": {
            "min_commission": 0.0, "commission_rate": 0.0, "stamp_tax_rate": 0.0,
            "flow_fee": 0.0, "transfer_fee_enabled": False,
            "slippage": slippage or {"type": "tick", "tick_size": 0.01, "tick_count": 0},
        }}},
        run_mode="backtest",
        account_id="test",
    )
    tm = KhTradeManager(config)
    tm.assets = {"cash": cash, "total_asset": cash, "market_value": 0.0}
    return tm


@pytest.mark.parametrize("price", [-1.0, 0.0, float("nan"), None])
def test_nonpositive_price_buy_rejected(price):
    tm = _trade_mgr()
    signal = {"code": "000333.SZ", "action": "buy", "price": price, "volume": 100, "remark": ""}
    assert tm._place_order_backtest(signal) is False
    assert tm.assets["cash"] == 1_000_000.0
    assert "000333.SZ" not in tm.positions
    assert tm.nonpositive_price_reject_count == 1
    assert "不大于0" in signal["_reject_reason"]


def test_sell_slippage_pushing_price_below_zero_rejected():
    tm = _trade_mgr(slippage={"type": "tick", "tick_size": 0.01, "tick_count": 2})
    tm.positions = {"000333.SZ": {"volume": 100, "can_use_volume": 100, "avg_price": 1.0}}
    signal = {"code": "000333.SZ", "action": "sell", "price": 0.01, "volume": 100, "remark": ""}
    assert tm._place_order_backtest(signal) is False
    assert tm.positions["000333.SZ"]["volume"] == 100
    assert tm.assets["cash"] == 1_000_000.0
    assert tm.nonpositive_price_reject_count == 1


def test_positive_price_rounding_to_zero_rejected_through_framework():
    fw = KhQuantFramework.__new__(KhQuantFramework)
    fw.price_decimals = 2
    fw._etf_total_return_enabled = False
    fw.trade_mgr = _trade_mgr(slippage={"type": "tick", "tick_size": 0.01, "tick_count": 2})
    signal = {"code": "000333.SZ", "action": "buy", "price": 0.004, "volume": 100, "remark": ""}
    fw._prepare_signal_price(signal, 0, {})
    assert signal["price"] == 0.0
    fw.trade_mgr.process_signals([signal])
    assert fw.trade_mgr.assets["cash"] == 1_000_000.0
    assert fw.trade_mgr.nonpositive_price_reject_count == 1


def test_normal_price_still_trades():
    tm = _trade_mgr()
    signal = {"code": "000333.SZ", "action": "buy", "price": 10.0, "volume": 100, "remark": ""}
    assert tm._place_order_backtest(signal) is not False
    assert tm.positions["000333.SZ"]["volume"] == 100
    assert tm.nonpositive_price_reject_count == 0


# ---------------------------------------------------------------- 估值不用非正价
def test_valid_mark_price_rejects_nonpositive():
    fw = KhQuantFramework.__new__(KhQuantFramework)
    assert fw._valid_mark_price(1.23) is True
    assert fw._valid_mark_price(-0.5, "000333.SZ") is False
    assert fw._valid_mark_price(0.0) is False
    assert fw._valid_mark_price(float("nan")) is False
    assert fw._valid_mark_price(None) is False


# ---------------------------------------------------------------- 价格取整
def test_slippage_rounding_stable_against_ulp_noise():
    tm = _trade_mgr(slippage={"type": "tick", "tick_size": 0.01, "tick_count": 0})
    assert tm.calculate_slippage(18.325, "buy", "600000.SH") == 18.33
    assert tm.calculate_slippage(18.325000000000003, "buy", "600000.SH") == 18.33
    assert tm.calculate_slippage(18.324999999999996, "buy", "600000.SH") == 18.33
    assert tm.calculate_slippage(10.014, "buy", "600000.SH") == 10.01
    assert tm.calculate_slippage(10.016, "sell", "600000.SH") == 10.02


def test_framework_signal_price_rounding_stable():
    fw = KhQuantFramework.__new__(KhQuantFramework)
    fw.price_decimals = 2
    fw._etf_total_return_enabled = False
    a = {"code": "600000.SH", "price": 18.325, "stop_price": 18.325000000000003}
    b = {"code": "600000.SH", "price": 18.325000000000003}
    fw._prepare_signal_price(a, 0, {})
    fw._prepare_signal_price(b, 0, {})
    assert a["price"] == b["price"] == a["stop_price"] == 18.33


# ---------------------------------------------------------------- 涨跌停价
def test_price_limit_half_cent_rounds_up():
    # 1.15 * 1.1 = 1.265（浮点为 1.26499...），交易所四舍五入为 1.27
    assert calc_price_limits(1.15, 0.1)[0] == 1.27
    assert calc_price_limits(10.0, 0.1) == (11.0, 9.0)
    assert calc_price_limits(12.35, 0.10) == (13.59, 11.12)


def test_fund_limit_price_three_decimals():
    assert calc_price_limits(1.402, 0.10, decimals=3) == (1.542, 1.262)
    tm = _trade_mgr()
    bar = {"preClose": 1.402, "open": 1.50, "high": 1.542, "low": 1.49, "close": 1.542}
    assert tm.get_price_limits("513050.SH", bar) == (1.542, 1.262)


@pytest.mark.parametrize("code,date,rate", [
    ("600000.SH", "2025-03-03", 0.10),
    ("000001.SZ", "2025-03-03", 0.10),
    ("688981.SH", "2025-03-03", 0.20),
    ("300750.SZ", "2025-03-03", 0.20),
    ("300750.SZ", "2020-08-24", 0.20),   # 创业板注册制首日起 20%
    ("300750.SZ", "2020-08-21", 0.10),   # 之前 10%
    ("300059.SZ", "2015-06-01", 0.10),
    ("430047.BJ", "2025-03-03", 0.30),
])
def test_limit_rate_by_board_and_date(code, date, rate):
    assert limit_rate_for(code, None, date) == pytest.approx(rate)
    tm = _trade_mgr()
    tm.current_backtest_date = date
    assert tm._get_limit_rate(code) == pytest.approx(rate)
    pm = PendingOrderManager({})
    pm._limit_trade_date = date
    assert pm._get_limit_rate(code) == pytest.approx(rate)


def test_st_name_still_five_percent():
    assert limit_rate_for("600001.SH", {"stockName": "*ST测试"}, "2025-03-03") == pytest.approx(0.05)


# ---------------------------------------------------------------- 市价单一字板
def _bar(o, h, l, c, pre=10.0):
    return {"open": o, "high": h, "low": l, "close": c, "preClose": pre, "volume": 1e6}


@pytest.mark.parametrize("action,bar,ok", [
    ("buy", _bar(11.0, 11.0, 11.0, 11.0), False),    # 一字涨停买不进
    ("sell", _bar(11.0, 11.0, 11.0, 11.0), True),    # 一字涨停可以卖
    ("sell", _bar(9.0, 9.0, 9.0, 9.0), False),       # 一字跌停卖不出
    ("buy", _bar(9.0, 9.0, 9.0, 9.0), True),         # 一字跌停可以买
    ("buy", _bar(10.5, 11.0, 10.4, 11.0), True),     # 盘中打开过的涨停：市价单仍可成交
    ("sell", _bar(9.5, 9.6, 9.0, 9.0), True),        # 收盘跌停但非一字：市价单仍可成交
])
def test_market_order_blocked_only_on_one_line_board(action, bar, ok):
    tm = _trade_mgr()
    tm.match_config = {"price_limit": {"enabled": True}}
    can, reason = tm.check_one_line_board({"code": "600000.SH", "action": action}, bar)
    assert can is ok
    if not ok:
        assert "一字" in reason


def test_one_line_check_skipped_without_pre_close():
    tm = _trade_mgr()
    tm.match_config = {"price_limit": {"enabled": True}}
    bar = {"open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0}
    assert tm.check_one_line_board({"code": "600000.SH", "action": "buy"}, bar) == (True, "")


def _match_fw():
    fw = KhQuantFramework.__new__(KhQuantFramework)
    fw.price_decimals = 2
    fw._etf_total_return_enabled = False
    fw._match_config = {"price_limit": {"enabled": True}, "volume_limit": {"enabled": False}}
    fw.pending_order_mgr = PendingOrderManager(fw._match_config)
    fw.trade_mgr = _trade_mgr()
    fw.trade_mgr.match_config = fw._match_config
    fw.config = SimpleNamespace(config_dict={"data": {"dividend_type": "none"}})
    return fw


def test_framework_market_order_rejected_on_one_line_limit_up():
    fw = _match_fw()
    sig = {"code": "600000.SH", "action": "buy", "price": 11.0, "volume": 100}
    fw._process_signals_with_match_engine([sig], {"600000.SH": _bar(11.0, 11.0, 11.0, 11.0)},
                                          {"date": "2025-03-04", "timestamp": 0})
    assert "600000.SH" not in fw.trade_mgr.positions
    assert "一字涨停" in sig.get("_reject_reason", "")


def test_framework_market_order_fills_when_limit_opened():
    fw = _match_fw()
    sig = {"code": "600000.SH", "action": "buy", "price": 11.0, "volume": 100}
    fw._process_signals_with_match_engine([sig], {"600000.SH": _bar(10.5, 11.0, 10.4, 11.0)},
                                          {"date": "2025-03-04", "timestamp": 0})
    assert fw.trade_mgr.positions["600000.SH"]["volume"] == 100


# ---------------------------------------------------------------- 切段清缓存
def test_rebuild_data_cache_clears_khhistory_framework_cache_only():
    import khQTTools

    fw = KhQuantFramework.__new__(KhQuantFramework)
    fw.config = SimpleNamespace(config_dict={"data": {"kline_period": "1d"}, "performance": {}})
    fw._dynamic_data_period = "1d"
    sentinel_key = ("stale", 1)
    khQTTools._KHIST_FRAMEWORK_CACHE[sentinel_key] = object()
    khQTTools._KHIST_FRAMEWORK_FIRST_TIME_CACHE[sentinel_key] = object()
    old_observed = khQTTools._KHIST_OBSERVED_TRADING_DAYS
    khQTTools._KHIST_OBSERVED_TRADING_DAYS = 37
    try:
        df = pd.DataFrame({"time": [_cn_ts("2024-01-02 09:30:00")], "close": [1.0]})
        fw._rebuild_data_cache({"000001.SZ": df})
        assert sentinel_key not in khQTTools._KHIST_FRAMEWORK_CACHE
        assert sentinel_key not in khQTTools._KHIST_FRAMEWORK_FIRST_TIME_CACHE
        # 回看观测值（动态加载自适应预读依赖）不能被清
        assert khQTTools._KHIST_OBSERVED_TRADING_DAYS == 37
        assert "000001.SZ" in fw.historical_data_ref
    finally:
        khQTTools._KHIST_FRAMEWORK_CACHE.pop(sentinel_key, None)
        khQTTools._KHIST_FRAMEWORK_FIRST_TIME_CACHE.pop(sentinel_key, None)
        khQTTools._KHIST_OBSERVED_TRADING_DAYS = old_observed
