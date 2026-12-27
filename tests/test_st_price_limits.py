# -*- coding: utf-8 -*-
"""主板 ST 股票按日线 isST 判断涨跌幅：2026-07-06 前 5%，此后 10%。"""
import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

import khFrame
from khTrade import KhTradeManager, limit_rate_for

CODE = "600212.SH"


def _bar(price, pre_close=10.0):
    return {"open": price, "high": price, "low": price, "close": price, "preClose": pre_close, "volume": 1000}


@pytest.mark.parametrize("code,date,is_st,rate", [
    (CODE, "2020-04-28", True, 0.05),
    (CODE, "2026-07-03", True, 0.05),
    (CODE, "2026-07-06", True, 0.10),
    (CODE, "2020-04-28", False, 0.10),
    ("000001.SZ", "2020-04-28", None, 0.10),
    ("688981.SH", "2020-04-28", True, 0.20),
    ("300750.SZ", "2021-04-28", True, 0.20),
    ("513050.SH", "2020-04-28", True, 0.10),
])
def test_limit_rate(code, date, is_st, rate):
    assert limit_rate_for(code, None, date, is_st=is_st) == pytest.approx(rate)


def test_bar_flag_goes_before_stock_name():
    date = "2020-04-28"
    assert limit_rate_for(CODE, {"isST": 1.0}, date) == pytest.approx(0.05)
    assert limit_rate_for(CODE, {"isST": float("nan"), "stockName": "ST国芯"}, date) == pytest.approx(0.05)
    assert limit_rate_for(CODE, {"isST": 0.0, "stockName": "ST国芯"}, date) == pytest.approx(0.10)


def test_trade_manager_uses_resolver():
    tm = KhTradeManager.__new__(KhTradeManager)
    tm.current_backtest_date = "2020-04-28"
    assert tm._get_limit_rate(CODE, {}) == pytest.approx(0.10)
    tm.st_resolver = lambda code: True
    assert tm._get_limit_rate(CODE, {"isST": 0}) == pytest.approx(0.05)
    assert tm.get_price_limits(CODE, _bar(10.5)) == (10.5, 9.5)

    def broken(code):
        raise RuntimeError("db")

    tm.st_resolver = broken
    assert tm._get_limit_rate(CODE, {"isST": 1}) == pytest.approx(0.05)


@pytest.mark.parametrize("is_st,can_trade", [(True, False), (False, True)])
def test_pending_order_at_five_percent_board(is_st, can_trade):
    mgr = khFrame.PendingOrderManager({"price_limit": {"enabled": True, "reject_on_limit": True}})
    mgr._limit_trade_date = "2020-04-28"
    mgr.st_resolver = lambda code: is_st
    order = {"code": CODE, "action": "buy", "price": 10.5, "order_type": "limit"}
    assert mgr._check_price_limit_for_pending(order, _bar(10.5)) is can_trade


def _framework(frame):
    calls = []

    class _Source:
        def get_market_data(self, **kwargs):
            calls.append(kwargs)
            return {"isST": frame} if frame is not None else {}

    fw = khFrame.KhQuantFramework.__new__(khFrame.KhQuantFramework)
    fw.config = SimpleNamespace(config_dict={"backtest": {"start_time": "20200420", "end_time": "20200430"}})
    fw.data_source_mgr = _Source()
    return fw, calls


def test_framework_reads_daily_flag_once():
    fw, calls = _framework(pd.DataFrame({"20200424": {CODE: 0.0}, "20200428": {CODE: 1.0}}))
    for day, expected in ((28, True), (24, False), (29, None)):
        fw._current_bar_dt = datetime.datetime(2020, 4, day, 10, 0)
        assert fw._is_st_on_bar(CODE) is expected
    assert len(calls) == 1 and calls[0]["field_list"] == ["isST"]
    assert (calls[0]["start_time"], calls[0]["end_time"]) == ("20200420", "20200430")
    assert fw._is_st_on_bar("688981.SH") is None and fw._is_st_on_bar("513050.SH") is None
    assert len(calls) == 1


def test_framework_warns_once_without_flag(capsys):
    fw, calls = _framework(None)
    fw._current_bar_dt = datetime.datetime(2020, 4, 28)
    assert [fw._is_st_on_bar(c) for c in (CODE, CODE, "600000.SH")] == [None, None, None]
    assert len(calls) == 2
    assert capsys.readouterr().out.count("不带 isST") == 1
