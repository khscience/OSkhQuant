# coding: utf-8
"""分钟回测、复权回测的涨跌停检查（2026-12-26）。

BaoStock、Tushare、通达信下载的分钟线没有昨收。以前行情没有昨收就不检查涨跌停，一字涨停也能买进、一字跌停也能卖出。
现在分钟回测和复权回测一律取本地日线里上一交易日的收盘价，取不到日线才跳过；
不复权日线、逐笔回测仍用行情自带的昨收。

行情取自 000158.SZ：2026-11-27 起连续四天一字涨停，12-03 开盘封涨停、09:31 打开。
除最后一节用临时行情库跑整套回测外，都用内存数据。
"""
import csv
import datetime
import json
import os
from types import SimpleNamespace

import pandas as pd
import pytest

import khFrame
from khFrame import KhQuantFramework, PendingOrderManager
from khTrade import KhTradeManager

CODE = "000158.SZ"
ETF = "510300.SH"
DAILY = [("20261126", 13.88), ("20261127", 15.27), ("20261130", 16.80), ("20261201", 18.48), ("20261202", 20.33),
         ("20261203", 22.36)]
# 复权价 = 不复权价 × a + b：差值前复权假设以后分红 0.02 元，等比前复权假设系数 0.9
ADJUST = {"none": (1.0, 0.0), "front": (1.0, -0.02), "front_ratio": (0.9, 0.0)}
KINDS = sorted(ADJUST)


# ---------------- 夹具 ----------------
class _Daily:
    """本地日线替身：{代码: [(日期8位, 不复权收盘)]}，按请求的起止日期和复权方式返回收盘价。"""

    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def get_market_data(self, **kw):
        self.calls.append(kw)
        code = kw["stock_list"][0]
        a, b = ADJUST[kw["dividend_type"]]
        values = {day: close * a + b for day, close in self.rows.get(code, []) if kw["start_time"] <= day <= kw["end_time"]}
        return {"close": pd.DataFrame([values], index=[code]) if values else pd.DataFrame()}


def _fw(day="2026-11-27", dividend_type="none", period="1m", daily=None, hm="10:00"):
    fw = KhQuantFramework.__new__(KhQuantFramework)
    fw.price_decimals = 2
    fw._etf_total_return_enabled = False
    fw._match_config = {"price_limit": {"enabled": True}, "volume_limit": {"enabled": False}}
    fw.config = SimpleNamespace(config_dict={"data": {"dividend_type": dividend_type},
                                             "backtest": {"start_time": "20261127", "end_time": "20261203"}})
    fw._loaded_data_period = period
    fw.data_source_mgr = _Daily({CODE: DAILY} if daily is None else daily)
    cost = {"min_commission": 0.0, "commission_rate": 0.0, "stamp_tax_rate": 0.0, "flow_fee": 0.0,
            "slippage": {"type": "ratio", "ratio": 0.0, "tick_size": 0.01, "tick_count": 2}}
    tm = fw.trade_mgr = KhTradeManager(SimpleNamespace(config_dict={"backtest": {"trade_cost": cost}},
                                                       run_mode="backtest", account_id="t"))
    tm.assets = {"cash": 1e6, "total_asset": 1e6, "market_value": 0.0}
    tm.match_config = fw._match_config
    tm.pre_close_resolver = fw._adjusted_pre_close
    fw.pending_order_mgr = PendingOrderManager(fw._match_config)
    fw.pending_order_mgr.pre_close_resolver = fw._match_pre_close_for_limits
    fw.pending_order_mgr.bar_pre_close_used = fw._bar_pre_close_used
    _go(fw, day, hm)
    return fw


def _go(fw, day, hm="10:00"):
    fw._current_bar_dt = datetime.datetime.strptime(f"{day} {hm}", "%Y-%m-%d %H:%M")
    fw._day = fw.trade_mgr.current_backtest_date = day


def _bar(o, h, l, c, kind="none", **kw):
    """一根 K 线；价格按复权方式换算，不带昨收。"""
    a, b = ADJUST[kind]
    bar = dict(zip(("open", "high", "low", "close"), (x * a + b for x in (o, h, l, c))), volume=1e5)
    bar.update(kw)
    return bar


def _flat(price, kind="none", **kw):
    return _bar(price, price, price, price, kind, **kw)


def _hold(fw, code=CODE):
    fw.trade_mgr.positions[code] = {"volume": 1000, "can_use_volume": 1000, "avg_price": 10.0, "current_price": 10.0}


def _send(fw, bar, action="buy", order_type="market", code=CODE, **kw):
    """按当根即时撮合下一张单，返回 (是否成交, 拒绝原因)。"""
    signal = {"code": code, "action": action, "price": bar["close"], "volume": 100, "order_type": order_type}
    signal.update(kw)
    before = fw.trade_mgr.positions.get(code, {}).get("volume", 0)
    fw._process_signals_with_match_engine([signal], {code: bar}, {"date": fw._day, "timestamp": 0})
    return fw.trade_mgr.positions.get(code, {}).get("volume", 0) != before, signal.get("_reject_reason", "")


def _pending(fw, bar, code=CODE):
    return fw.pending_order_mgr.check_pending_orders({code: bar}, 0, fw._day, fw._match_config)


# ---------------- 昨收从哪里来 ----------------
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("pre", [{}, {"preClose": float("nan")}, {"preClose": 0.0}, {"preClose": 15.27}])
def test_pre_close_is_previous_daily_close(kind, pre):
    # 行情没有昨收、昨收为空，或者是上一分钟的收盘价（分钟线原来的 preClose），结果都一样
    fw = _fw(dividend_type=kind)
    a, b = ADJUST[kind]
    bar = _flat(15.27, kind, **pre)
    assert fw.trade_mgr.resolve_pre_close(CODE, bar) == pytest.approx(13.88 * a + b)
    assert fw.pending_order_mgr.pre_close_resolver(CODE, bar) == pytest.approx(13.88 * a + b)


@pytest.mark.parametrize("kind", KINDS)
def test_daily_is_read_once_and_today_is_not_used(kind):
    # 整段日线一次读好；当天和以后的收盘价虽然也读到了，但每天只用上一交易日的
    fw = _fw(dividend_type=kind)
    a, b = ADJUST[kind]
    for i in range(1, len(DAILY)):
        _go(fw, f"{DAILY[i][0][:4]}-{DAILY[i][0][4:6]}-{DAILY[i][0][6:]}")
        for _ in range(2):
            assert fw.trade_mgr.resolve_pre_close(CODE, {"close": 1.0}) == pytest.approx(DAILY[i - 1][1] * a + b)
    assert len(fw.data_source_mgr.calls) == 1
    call = fw.data_source_mgr.calls[0]
    assert (call["period"], call["dividend_type"], call["start_time"], call["end_time"]) == (
        "1d", kind, "20261028", "20261203")
    # 回测区间以外的日期（没有写起止日期时也一样）按当天再读一次
    _go(fw, "2026-12-04")
    assert fw.trade_mgr.resolve_pre_close(CODE, {"close": 1.0}) == pytest.approx(22.36 * a + b)
    assert len(fw.data_source_mgr.calls) == 1


def test_dates_outside_the_configured_range_are_read_again():
    fw = _fw("2026-12-08", daily={CODE: DAILY + [("20261204", 24.19), ("20261207", 23.72)]})
    assert fw.trade_mgr.resolve_pre_close(CODE, {}) == 23.72
    _go(fw, "2026-12-09")
    assert fw.trade_mgr.resolve_pre_close(CODE, {}) == 23.72
    assert [c["end_time"] for c in fw.data_source_mgr.calls] == ["20261207", "20261208"]
    fw = _fw("2026-11-30")
    fw.config.config_dict.pop("backtest")
    assert fw.trade_mgr.resolve_pre_close(CODE, {}) == 15.27
    assert fw.data_source_mgr.calls[0]["end_time"] == "20261129"


@pytest.mark.parametrize("last,expected", [("20261028", 13.88), ("20261027", 0.0)])
def test_daily_older_than_30_days_counts_as_missing(last, expected):
    # 停牌等原因日线停在 30 天以前，不拿来算涨跌停
    fw = _fw(daily={CODE: [(last, 13.88)]})
    assert fw.trade_mgr.resolve_pre_close(CODE, {}) == expected


# ---------------- 当根即时撮合 ----------------
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("day,price", [("2026-11-27", 15.27), ("2026-11-30", 16.80), ("2026-12-01", 18.48), ("2026-12-02", 20.33)])
def test_one_line_limit_up_cannot_be_bought(kind, day, price):
    bar = _flat(price, kind)
    for order in ({"order_type": "market"}, {"order_type": "limit"}, {"order_type": "stop", "stop_price": bar["close"] - 0.5}):
        fw = _fw(day, kind)
        done, reason = _send(fw, bar, **order)
        assert not done and not fw.pending_order_mgr._pending_orders, order
        assert reason.startswith("一字涨停") or order["order_type"] != "market"
    fw = _fw(day, kind)
    _hold(fw)
    assert _send(fw, bar, "sell") == (True, "")          # 涨停可以卖


@pytest.mark.parametrize("kind", KINDS)
def test_one_line_limit_down_cannot_be_sold(kind):
    bar = _flat(12.49, kind)                              # 13.88 × 0.9 = 12.492
    for order in ({"order_type": "market"}, {"order_type": "limit"}, {"order_type": "stop", "stop_price": bar["close"] + 0.5}):
        fw = _fw(dividend_type=kind)
        _hold(fw)
        done, reason = _send(fw, bar, "sell", **order)
        assert not done and not fw.pending_order_mgr._pending_orders, order
        assert reason.startswith("一字跌停") or order["order_type"] != "market"
    fw = _fw(dividend_type=kind)
    assert _send(fw, bar, "buy") == (True, "")            # 跌停可以买


@pytest.mark.parametrize("kind", KINDS)
def test_limit_price_outside_limits_is_rejected(kind):
    bar = _bar(13.90, 14.20, 13.50, 14.00, kind)
    a, b = ADJUST[kind]
    up, down = (round((13.88 * a + b) * r + 1e-9, 2) for r in (1.1, 0.9))
    for action, price, ok in (("buy", up, True), ("buy", up + 0.01, False), ("sell", down, True), ("sell", down - 0.01, False)):
        fw = _fw(dividend_type=kind)
        _hold(fw)
        assert _send(fw, bar, action, "limit", price=round(price, 2))[0] is ok, (action, price)
        assert not fw.pending_order_mgr._pending_orders


def test_opened_limit_up_can_be_bought_by_market_order():
    # 12-03 09:30 那一分钟封在涨停 22.36，买不进；09:31 打开过，市价单能买
    fw = _fw("2026-12-03", hm="09:30")
    assert not _send(fw, _flat(22.36))[0]
    assert _send(fw, _bar(22.36, 22.36, 21.81, 22.27)) == (True, "")


def test_fund_uses_three_decimals():
    daily = {ETF: [("20261126", 4.012)]}                 # × 1.1 = 4.4132
    assert not _send(_fw(daily=daily), _flat(4.413), code=ETF)[0]
    assert _send(_fw(daily=daily), _flat(4.400), code=ETF)[0]


# ---------------- 挂单 ----------------
@pytest.mark.parametrize("kind", KINDS)
def test_pending_orders_wait_while_sealed(kind):
    a, b = ADJUST[kind]
    sealed, opened = _flat(22.36, kind), _bar(22.36, 22.36, 21.81, 22.27, kind)
    fw = _fw("2026-12-03", kind)
    for order_type in ("limit", "market"):
        fw.pending_order_mgr.add_order({"code": CODE, "action": "buy", "price": 22.30 * a + b if order_type == "limit" else sealed["close"],
                                        "volume": 100, "order_type": order_type}, {"date": "2026-12-03"})
    assert _pending(fw, sealed) == []
    assert sorted(o["order_type"] for o in _pending(fw, opened)) == ["limit", "market"]

    fw = _fw(dividend_type=kind)                          # 跌停封死时卖单等着
    fw.pending_order_mgr.add_order({"code": CODE, "action": "sell", "price": 12.49 * a + b, "volume": 100, "order_type": "limit"},
                                   {"date": "2026-11-27"})
    assert _pending(fw, _flat(12.49, kind)) == []
    assert len(_pending(fw, _bar(12.49, 12.90, 12.49, 12.80, kind))) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_pending_order_priced_outside_limits_does_not_fill(kind):
    a, b = ADJUST[kind]
    fw = _fw(dividend_type=kind)
    fw.pending_order_mgr.add_order({"code": CODE, "action": "buy", "price": 15.40 * a + b, "volume": 100, "order_type": "limit"},
                                   {"date": "2026-11-27"})
    assert _pending(fw, _bar(13.90, 14.20, 13.50, 14.00, kind)) == []


# ---------------- 没有日线、提示文字 ----------------
@pytest.mark.parametrize("kind", KINDS)
def test_check_is_skipped_without_daily_data(kind, caplog):
    fw = _fw(dividend_type=kind, daily={})
    for bar in (_flat(15.27, kind), _flat(15.27, kind, preClose=15.27)):
        assert _send(fw, bar) == (True, "")
    assert _send(fw, _flat(15.27, kind), order_type="limit") == (True, "")
    fw.pending_order_mgr.add_order({"code": CODE, "action": "buy", "price": 15.27, "volume": 100, "order_type": "limit"},
                                   {"date": "2026-11-27"})
    assert len(_pending(fw, _flat(15.27, kind))) == 1
    messages = [r.getMessage() for r in caplog.records]
    assert sum("取不到" in m and "不检查涨跌停" in m for m in messages) == 1
    assert not any("昨收价缺失" in m for m in messages)


@pytest.mark.parametrize("kind,period", [(k, "1m") for k in KINDS] + [("front", "1d"), ("front_ratio", "1d"), ("none", "5m")])
def test_no_missing_field_warning_when_daily_is_used(kind, period, caplog):
    fw = _fw(dividend_type=kind, period=period)
    bar = _bar(13.90, 14.20, 13.50, 14.00, kind)
    _send(fw, bar, order_type="limit", price=bar["low"] - 0.5)   # 当根成交不了，转为挂单
    _pending(fw, bar)
    assert fw.pending_order_mgr._pending_orders
    assert not any("昨收价缺失" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("period,name", [("1d", "preClose"), ("tick", "lastClose")])
def test_daily_without_adjust_and_tick_keep_bar_pre_close(period, name, caplog):
    fw = _fw(period=period)
    bar = _flat(15.27, lastPrice=15.27)
    # 有昨收：用行情自带的，不读日线
    assert not _send(fw, dict(bar, **{name: 13.88}))[0]
    assert _send(fw, dict(bar, **{name: 15.27})) == (True, "")
    assert not any("昨收价缺失" in r.getMessage() for r in caplog.records)
    # 没有昨收：照旧跳过检查并提示
    assert _send(fw, bar, order_type="limit") == (True, "")
    fw.pending_order_mgr.add_order({"code": CODE, "action": "buy", "price": 15.27, "volume": 100, "order_type": "limit"},
                                   {"date": "2026-11-27"})
    assert len(_pending(fw, bar)) == 1
    assert sum("昨收价缺失" in r.getMessage() for r in caplog.records) == 2   # 即时撮合和挂单各提示一次
    assert fw.data_source_mgr.calls == []


def test_daily_adjusted_backtest_checks_without_pre_close_field():
    # 复权日线回测没勾选前收价，以前不检查
    fw = _fw(period="1d", dividend_type="front")
    assert not _send(fw, _flat(15.27, "front"))[0]


def test_read_failure_skips_the_check():
    fw = _fw()

    def broken(**_kw):
        raise OSError("读不出来")

    fw.data_source_mgr.get_market_data = broken
    assert _send(fw, _flat(15.27)) == (True, "")
    fw.trade_mgr.pre_close_resolver = lambda *_a: 1 / 0
    assert fw.trade_mgr.resolve_pre_close(CODE, {"preClose": 13.88}) == 0.0


# ---------------- 整套回测：临时行情库，分钟线没有昨收 ----------------
_DAYS = {"2026-11-27": [(15.27,) * 4] * 4, "2026-11-30": [(16.80,) * 4] * 4, "2026-12-01": [(18.48,) * 4] * 4,
         "2026-12-02": [(20.33,) * 4] * 4,
         "2026-12-03": [(22.36,) * 4, (22.36, 22.36, 21.81, 22.27), (22.00, 22.30, 21.90, 22.10), (22.10, 22.36, 22.10, 22.36)]}
_TIMES = ("09:30", "09:31", "10:00", "15:00")
_STRATEGY = """
from khQuantImport import *
def init(stocks=None, data=None):
    pass
def khHandlebar(data):
    now, code = data["__current_time__"], "000158.SZ"
    if now["time"][:5] not in ("09:30", "10:00"):
        return []
    price = khPrice(data, code, "close")
    return [{"code": code, "action": "buy", "price": price, "volume": 100, "order_type": kind, "reason": kind,
             "timestamp": now["timestamp"]} for kind in ("market", "limit")]
"""


@pytest.fixture(scope="module")
def data_root(tmp_path_factory):
    from duckdb_storage.manager import DuckDBManager

    def row(stamp, prices, volume):
        out = {"time": pd.Timestamp(stamp), "volume": volume, "amount": volume * 100 * prices[3]}
        for kind, (a, b) in ADJUST.items():
            for name, price in zip(("open", "high", "low", "close"), prices):
                out[name if kind == "none" else f"{name}_{kind}"] = round(price * a + b, 6)
        return out

    root = tmp_path_factory.mktemp("minute_limits") / "khData"
    root.mkdir()
    daily, minutes = [row("2026-11-26", (12.85, 13.88, 12.43, 13.88), 964509.0)], []
    for day, bars in _DAYS.items():
        minutes += [row(f"{day} {hm}", bar, 1000.0) for hm, bar in zip(_TIMES, bars)]
        daily.append(row(day, (bars[0][0], max(b[1] for b in bars), min(b[2] for b in bars), bars[-1][3]), 4000.0))
    manager = DuckDBManager(data_root=str(root), read_only=False)
    try:
        manager.save_kline_data(pd.DataFrame(daily), CODE, "1d")
        manager.save_kline_data(pd.DataFrame(minutes), CODE, "1m")
    finally:
        manager.close_all()
        DuckDBManager.reset_instance()
    return str(root)


@pytest.mark.parametrize("kind", KINDS)
def test_full_minute_backtest_cannot_buy_sealed_limit_up(tmp_path, monkeypatch, caplog, data_root, kind):
    from backtest_runtime_config import build_headless_settings

    strategy = tmp_path / "strategy.py"
    strategy.write_text(_STRATEGY, encoding="utf-8")
    config = {
        "run_mode": "backtest", "account": {"account_id": "88888888", "account_type": "STOCK"}, "strategy_file": str(strategy),
        "backtest": {
            "start_time": "20261127", "end_time": "20261203", "init_capital": 1000000.0, "min_volume": 100, "benchmark": CODE,
            "trade_cost": {"min_commission": 5.0, "commission_rate": 0.0001, "stamp_tax_rate": 0.001, "flow_fee": 0.0,
                           "slippage": {"type": "ratio", "tick_size": 0.01, "tick_count": 2, "ratio": 0.0}},
            "trigger": {"type": "1m"},
        },
        "data": {"kline_period": "1m", "dividend_type": kind, "stock_list": [CODE],
                 "fields": ["open", "high", "low", "close", "volume", "amount"]},
    }
    path = tmp_path / "limit.kh"
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    out_dir = tmp_path / "results"
    out_dir.mkdir()
    monkeypatch.setattr(khFrame.KhQuantFramework, "_get_writable_backtest_dir", lambda self: str(out_dir))
    settings = build_headless_settings(duckdb_data_path=data_root)
    settings["init_data_enabled"] = False
    framework = khFrame.KhQuantFramework(str(path), str(strategy), ui_settings=settings)
    assert callable(framework.pending_order_mgr.bar_pre_close_used)
    framework.run()
    rows = []
    for folder, _dirs, files in os.walk(out_dir):
        if "trades.csv" in files:
            with open(os.path.join(folder, "trades.csv"), encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
    # 前四天每天 8 张买单全部买不进，12-03 开盘封涨停的 09:30 也买不进，打开以后才有成交
    assert rows and all(r["datetime"] >= "2026-12-03 09:31" for r in rows), [(r["datetime"], r["price"]) for r in rows]
    messages = [r.getMessage() for r in caplog.records]
    assert not any("昨收价缺失" in m for m in messages)
    assert not any("取不到" in m and "不检查涨跌停" in m for m in messages)


def test_convertible_bond_is_not_checked_with_stock_rules():
    """可转债的涨跌幅规则和股票不同，分钟回测、复权回测里不拿股票的 10% 去拦。"""
    bond = "113050.SH"
    fw = _fw(daily={bond: [("20261126", 100.0)]})
    assert _send(fw, _flat(110.0), code=bond) == (True, "")
