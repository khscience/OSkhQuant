# -*- coding: utf-8 -*-
"""khQTTools 回测内核修复回归测试（由 V3 3.5.0 移植）。

覆盖：khHistory 框架缓存身份校验、单只股票读失败不影响整批、khDuckDB 等比复权回退列、
khKline 日线盘中不含当天、09:30 并入 09:31 高低、khDuckWrite 拒绝非正价、
自定义定时裁剪数据不当 khHistory 数据源、价格取整、全部卖出含零股、北京时间换算。
"""
import gc
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import khQTTools as K  # noqa: E402


# ─────────────── khHistory 框架缓存：id 复用不命中旧窗口 ───────────────

class _Cfg:
    config_dict = {"data": {"dividend_type": "none", "kline_period": "1d"}}


def _fw_with(frames):
    fw = SimpleNamespace()
    fw.config = _Cfg()
    fw.time_field_cache = {c: "time" for c in frames}
    fw._khhistory_raw_data_ref = {}
    fw.historical_data_ref = frames
    return fw


def _frame(start, base, n=30):
    t = pd.bdate_range(start, periods=n)
    return pd.DataFrame({"time": t, "close": base + np.arange(n, dtype=float)})


def _entry_key(fw, code, source_df):
    raw = (fw._khhistory_raw_data_ref or {}).get(code)
    return (id(fw), id(source_df), id(raw), code, "1d", ("close", "time"), "none", False)


def test_framework_entry_rejects_stale_entry_after_id_reuse():
    K.clear_khHistory_cache()
    old_df = _frame("2020-01-01", 0.0)
    fw = _fw_with({"S1": old_df})
    stale = K._khist_framework_entry(fw, "S1", "1d", ["time", "close"], ("close", "time"), "none", False)
    assert float(stale["df"]["close"].iloc[0]) == 0.0

    new_df = _frame("2021-01-01", 1000.0)
    fw.historical_data_ref = {"S1": new_df}
    # 等价于 id(new_df) == id(old_df)：旧条目被放到了新对象的缓存键上
    K._KHIST_FRAMEWORK_CACHE[_entry_key(fw, "S1", new_df)] = stale
    fresh = K._khist_framework_entry(fw, "S1", "1d", ["time", "close"], ("close", "time"), "none", False)
    assert float(fresh["df"]["close"].iloc[0]) == 1000.0
    K.clear_khHistory_cache()


def test_first_time_cache_rejects_stale_entry_after_id_reuse():
    K.clear_khHistory_cache()
    old_df = _frame("2020-01-01", 0.0)
    fw = _fw_with({"S1": old_df})
    first_old = K._khist_framework_first_time_np(fw, "S1")
    assert pd.Timestamp(first_old) == pd.Timestamp("2020-01-01")
    stale_value = next(iter(K._KHIST_FRAMEWORK_FIRST_TIME_CACHE.values()))

    new_df = _frame("2021-01-01", 1000.0)
    fw.historical_data_ref = {"S1": new_df}
    K._KHIST_FRAMEWORK_FIRST_TIME_CACHE[(id(fw), id(new_df), "S1")] = stale_value
    first_new = K._khist_framework_first_time_np(fw, "S1")
    assert pd.Timestamp(first_new) == pd.Timestamp("2021-01-01")
    K.clear_khHistory_cache()


def test_segment_swaps_never_return_stale_window():
    K.clear_khHistory_cache()
    codes = [f"S{i:02d}" for i in range(30)]

    def chunk(start, base):
        return {c: _frame(start, base, n=60) for c in codes}

    fw = _fw_with(chunk("2020-01-01", 0.0))
    stale = 0
    base = 0.0
    for seg in range(1, 16):
        for c in codes:
            K._khist_framework_entry(fw, c, "1d", ["time", "close"], ("close", "time"), "none", False)
        base += 1000.0
        fw.historical_data_ref = {}
        gc.collect()
        fw.historical_data_ref = chunk(f"{2020 + seg}-01-01", base)
        for c in codes:
            entry = K._khist_framework_entry(fw, c, "1d", ["time", "close"], ("close", "time"), "none", False)
            if float(entry["df"]["close"].iloc[0]) != base:
                stale += 1
    assert stale == 0
    K.clear_khHistory_cache()


def test_cache_entry_evicted_when_source_frame_released():
    K.clear_khHistory_cache()
    df = _frame("2020-01-01", 0.0)
    fw = _fw_with({"S1": df})
    K._khist_framework_entry(fw, "S1", "1d", ["time", "close"], ("close", "time"), "none", False)
    assert len(K._KHIST_FRAMEWORK_CACHE) == 1
    fw.historical_data_ref = {}
    del df
    gc.collect()
    assert len(K._KHIST_FRAMEWORK_CACHE) == 0


def test_clear_framework_cache_keeps_query_cache_state():
    K.clear_khHistory_cache()
    df = _frame("2020-01-01", 0.0)
    fw = _fw_with({"S1": df})
    K._khist_framework_entry(fw, "S1", "1d", ["time", "close"], ("close", "time"), "none", False)
    K._khist_framework_first_time_np(fw, "S1")
    assert K._KHIST_FRAMEWORK_CACHE and K._KHIST_FRAMEWORK_FIRST_TIME_CACHE
    K.clear_khHistory_framework_cache()
    assert not K._KHIST_FRAMEWORK_CACHE and not K._KHIST_FRAMEWORK_FIRST_TIME_CACHE


# ─────────────── khHistory：一只股票读失败只跳过该股 ───────────────

def _ms(ts):
    # 毫秒时间戳（UTC），khHistory 会 +8 小时还原为北京时间
    return int((pd.Timestamp(ts) - pd.Timedelta(hours=8)).value // 1_000_000)


class _LockingManager:
    data_source = "duckdb"

    def __init__(self, locked_codes, error_text=None):
        self.locked = set(locked_codes)
        self.error_text = error_text or (
            'IO Error: Cannot open file "j:\\khdata\\sh\\688006.db": 另一个程序正在使用此文件，进程无法访问。'
        )
        self.calls = []

    def get_market_data_ex(self, field_list, stock_list, period, start_time, end_time,
                           count=-1, dividend_type="none", fill_data=True, **kwargs):
        self.calls.append(list(stock_list))
        if self.locked.intersection(stock_list):
            raise RuntimeError(self.error_text)
        days = pd.bdate_range("2024-01-01", "2024-03-29")
        out = {}
        for code in stock_list:
            out[code] = pd.DataFrame({
                "time": [_ms(d) for d in days],
                "close": np.arange(len(days), dtype=float) + 10.0,
            })
        return out


def _patch_history_source(monkeypatch, manager, framework):
    monkeypatch.setattr(K, "_resolve_data_source_manager_for_khqt", lambda: manager)
    monkeypatch.setattr(K, "_get_current_framework_for_history_warning", lambda: framework)
    monkeypatch.setattr(K, "_confirm_kh_history_missing_data", lambda **kw: None)


def test_locked_stock_only_skips_that_stock_and_counts_lock_once(monkeypatch):
    K.clear_khHistory_cache()
    fw = SimpleNamespace(_duckdb_lock_skipped=[])
    mgr = _LockingManager({"688006.SH"})
    _patch_history_source(monkeypatch, mgr, fw)
    codes = ["000001.SZ", "688006.SH", "600000.SH"]

    out = K.khHistory(codes, ["close"], 5, "1d", current_time="20240315", fq="none")
    assert set(out) == set(codes)
    assert len(out["000001.SZ"]) == 5 and len(out["600000.SH"]) == 5
    assert out["688006.SH"].empty
    assert len(fw._duckdb_lock_skipped) == 1
    assert fw._duckdb_lock_skipped[0]["stock"] == "688006.SH"

    # 下一根 bar：成功的股票照常返回，锁跳过不重复计数，退避期内不再读被占用的股票
    calls_before = len(mgr.calls)
    out2 = K.khHistory(codes, ["close"], 5, "1d", current_time="20240318", fq="none")
    assert len(out2["000001.SZ"]) == 5 and len(out2["600000.SH"]) == 5
    assert out2["688006.SH"].empty
    assert len(fw._duckdb_lock_skipped) == 1
    assert all("688006.SH" not in call for call in mgr.calls[calls_before:])
    K.clear_khHistory_cache()


def test_lock_backoff_expires(monkeypatch):
    fw = SimpleNamespace()
    store = K._khist_lock_backoff_store(fw)
    store[("688006.SH", "1d")] = K.time.monotonic() + 100
    assert K._khist_lock_backoff_active(fw, "688006.SH", "1d") is True
    store[("688006.SH", "1d")] = K.time.monotonic() - 1
    assert K._khist_lock_backoff_active(fw, "688006.SH", "1d") is False
    assert ("688006.SH", "1d") not in store


def test_user_stop_still_propagates(monkeypatch):
    K.clear_khHistory_cache()
    fw = SimpleNamespace(_duckdb_lock_skipped=[])
    mgr = _LockingManager({"688006.SH"}, error_text="用户停止回测：数据库文件持续被占用 688006.SH 1d")
    _patch_history_source(monkeypatch, mgr, fw)
    with pytest.raises(RuntimeError):
        K.khHistory(["000001.SZ", "688006.SH"], ["close"], 5, "1d", current_time="20240315", fq="none")
    K.clear_khHistory_cache()


# ─────────────── khKline 日线：盘中不含当天整根 ───────────────

def _patch_kline_source(monkeypatch, last_day):
    days = pd.bdate_range(last_day - timedelta(days=60), last_day)

    def fake_fetch(**kwargs):
        df = pd.DataFrame({
            "time": [d + pd.Timedelta(hours=9, minutes=30) for d in days],
            "open": np.arange(len(days), dtype=float) + 1,
            "high": np.arange(len(days), dtype=float) + 1,
            "low": np.arange(len(days), dtype=float) + 1,
            "close": np.arange(len(days), dtype=float) + 1,
            "volume": [100.0] * len(days),
        })
        return {code: df for code in kwargs["stock_list"]}

    monkeypatch.setattr(K, "_kline_get_market_data_ex", fake_fetch)
    monkeypatch.setattr(K, "_get_data_source_manager_for_kline", lambda: object())
    monkeypatch.setattr(K, "_kh_current_framework", lambda: None)
    monkeypatch.setattr(K, "_get_trade_days_list", lambda s, e: [d.to_pydatetime() for d in pd.bdate_range(s, e)])
    monkeypatch.setattr(
        K, "_get_year_first_trade_day",
        lambda y: pd.bdate_range(f"{y}-01-01", periods=1)[0].to_pydatetime(),
    )


def _last_date(out, code="000001.SZ"):
    return pd.Timestamp(out[code]["time"].iloc[-1]).date()


@pytest.mark.parametrize("end_time", ["20240305 0930", "20240305 0830", "2024-03-05 14:59", "20240305 1031"])
def test_khkline_1d_intraday_excludes_today(monkeypatch, end_time):
    _patch_kline_source(monkeypatch, pd.Timestamp("2024-03-08"))
    out = K.khKline("000001.SZ", "1d", 5, end_time=end_time, fq="none")
    assert _last_date(out) == datetime(2024, 3, 4).date()


@pytest.mark.parametrize("end_time", ["20240305", "20240305 1500", "2024-03-05 15:30:00"])
def test_khkline_1d_after_close_or_daily_bar_includes_today(monkeypatch, end_time):
    _patch_kline_source(monkeypatch, pd.Timestamp("2024-03-08"))
    out = K.khKline("000001.SZ", "1d", 5, end_time=end_time, fq="none")
    assert _last_date(out) == datetime(2024, 3, 5).date()


def test_khkline_multi_day_intraday_excludes_today(monkeypatch):
    _patch_kline_source(monkeypatch, pd.Timestamp("2024-03-08"))
    intraday = K.khKline("000001.SZ", "2d", 5, end_time="20240305 1000", fq="none")["000001.SZ"]
    closed = K.khKline("000001.SZ", "2d", 5, end_time="20240305 1500", fq="none")["000001.SZ"]
    days = list(pd.bdate_range(pd.Timestamp("2024-03-08") - timedelta(days=60), "2024-03-08"))
    close_0304 = days.index(pd.Timestamp("2024-03-04")) + 1
    close_0305 = days.index(pd.Timestamp("2024-03-05")) + 1
    assert float(intraday["close"].iloc[-1]) == close_0304
    assert float(closed["close"].iloc[-1]) == close_0305


def test_khkline_1d_live_keeps_today_snapshot(monkeypatch):
    today = pd.Timestamp(K._cn_now().date())
    _patch_kline_source(monkeypatch, today)
    monkeypatch.setattr(K, "_kh_backtest_clock_str", lambda period=None: None)
    out = K.khKline("000001.SZ", "1d", 5, fq="none")
    if today.dayofweek < 5:
        assert _last_date(out) == today.date()


def test_daily_cutoff_helper():
    f = K._kline_daily_cutoff_date
    d = datetime(2024, 3, 5)
    assert f(d.replace(hour=0, minute=0)) == d.date()
    assert f(d.replace(hour=9, minute=30)) == datetime(2024, 3, 4).date()
    assert f(d.replace(hour=15, minute=0)) == d.date()
    assert f(d.replace(hour=10), live_now=True) == d.date()


# ─────────────── khKline：09:30 并入 09:31 的最高/最低 ───────────────

def test_930_merge_updates_high_low():
    df = pd.DataFrame({
        "time": pd.to_datetime(["2026-06-10 09:30", "2026-06-10 09:31", "2026-06-10 09:32"]),
        "open": [11.07, 11.12, 11.15],
        "high": [11.07, 11.20, 11.18],
        "low": [11.07, 11.10, 11.12],
        "close": [11.07, 11.15, 11.16],
        "volume": [100.0, 200.0, 300.0],
    })
    out = K._process_930_data(df, ["open", "high", "low", "close", "volume"])
    row = out[out["time"] == pd.Timestamp("2026-06-10 09:31")].iloc[0]
    assert row["open"] == 11.07
    assert row["low"] == 11.07          # 原先仍为 11.10，出现 low > open
    assert row["high"] == 11.20
    assert row["low"] <= row["open"] <= row["high"]


# ─────────────── khDuckDB：等比复权传 fields 时带回退列 ───────────────

class _FakeDuckManager:
    instances = []

    def __init__(self, data_root=None, read_only=True, defer_metadata_init=True):
        self.data_root = data_root
        self.calls = []
        _FakeDuckManager.instances.append(self)

    def get_kline_data(self, stock_code, period, start_time=None, end_time=None, dividend_type=None, fields=None):
        self.calls.append(fields)
        n = 5
        df = pd.DataFrame({
            "time": pd.bdate_range("2024-01-01", periods=n) + pd.Timedelta(hours=9, minutes=30),
            "open": [10.0] * n, "high": [11.0] * n, "low": [9.0] * n, "close": [10.0] * n,
            "volume": [1.0] * n,
            "open_front": [5.0] * n, "high_front": [5.5] * n, "low_front": [4.5] * n, "close_front": [5.0] * n,
            # 等比列有缺行 → 整段回退到 *_front
            "open_front_ratio": [5.1, np.nan, 5.1, 5.1, 5.1],
            "high_front_ratio": [5.6] * n, "low_front_ratio": [4.6] * n,
            "close_front_ratio": [5.1, np.nan, 5.1, 5.1, 5.1],
        })
        if fields is not None:
            df = df[[c for c in dict.fromkeys(["time"] + list(fields)) if c in df.columns]]
        return df

    def close(self):
        pass


def test_khduckdb_ratio_with_fields_matches_fields_none(monkeypatch, tmp_path):
    import duckdb_storage.manager as manager_mod

    monkeypatch.setattr(manager_mod, "DuckDBManager", _FakeDuckManager)
    K.clear_khDuckDB_cache()
    a = K.khDuckDB(["000001.SZ"], "1d", fields=["open", "high", "low", "close"],
                   dividend_type="front_ratio", duckdb_path=str(tmp_path))["000001.SZ"]
    K.clear_khDuckDB_cache()
    b = K.khDuckDB(["000001.SZ"], "1d", fields=None,
                   dividend_type="front_ratio", duckdb_path=str(tmp_path))["000001.SZ"]
    K.clear_khDuckDB_cache()
    assert list(a.columns) == ["time", "open", "high", "low", "close"]
    # 不能静默退回不复权原价（10.0）
    assert 10.0 not in a["close"].tolist()
    assert a["close"].tolist() == b["close"].tolist()
    assert a["open"].tolist() == b["open"].tolist()


# ─────────────── khDuckWrite：拒绝写入非正价格 ───────────────

def test_khduck_write_price_check_rejects_nonpositive():
    from duckdb_storage.data_quality import MarketDataQualityError

    df = pd.DataFrame({
        "time": pd.to_datetime(["2024-01-02 09:30", "2024-01-03 09:30"]),
        "close": [10.0, 0.0],
        "MY_IND": [-1.0, -2.0],
    })
    with pytest.raises(MarketDataQualityError):
        K._check_khduck_write_prices(df, ["close", "MY_IND"], "000001.SZ", "1d")
    # 自定义指标列可以为负，NaN 价格放行
    K._check_khduck_write_prices(df, ["MY_IND"], "000001.SZ", "1d")
    ok = pd.DataFrame({"time": df["time"], "Close": [10.0, np.nan]})
    K._check_khduck_write_prices(ok, ["Close"], "000001.SZ", "1d")


# ─────────────── 自定义定时裁剪后的数据不能当 khHistory 内存快路径 ───────────────

def test_trigger_filtered_framework_is_not_khhistory_source():
    cfg = SimpleNamespace(config_dict={"data": {"kline_period": "1m", "dividend_type": "front"}})
    fw = SimpleNamespace(config=cfg, historical_data_ref={}, time_field_cache={})
    assert K._khist_framework_is_compatible(fw, "1m", "front", {}) is True
    fw._historical_data_trigger_filtered = True
    assert K._khist_framework_is_compatible(fw, "1m", "front", {}) is False


# ─────────────── 价格取整与全部卖出 ───────────────

def test_round_price_helper():
    from price_rounding import round_price
    assert round_price(18.325, 2) == 18.33
    assert round_price(18.325000000000003, 2) == 18.33
    assert round_price(18.324999999999999, 2) == 18.33
    assert round_price(2.675, 2) == 2.68
    assert round_price(1.0005, 3) == 1.001
    assert round_price(10.004, 2) == 10.0
    assert round_price(-1.005, 2) == -1.01
    assert math.isnan(round_price(float("nan"), 2))


def test_khqttools_rounding_points_are_stable():
    assert K.round_price(18.325, 2) == K.round_price(18.325000000000003, 2) == 18.33
    data = {"__positions__": {"000001.SZ": {"volume": 1000, "can_use_volume": 1000}},
            "__current_time__": {"timestamp": 1}}
    s1 = K.generate_signal(data, "000001.SZ", 18.325, 1.0, "sell")
    s2 = K.generate_signal(data, "000001.SZ", 18.325000000000003, 1.0, "sell")
    assert s1[0]["price"] == s2[0]["price"] == 18.33


def test_full_sell_includes_odd_lot_partial_sell_keeps_round_lots():
    data = {"__positions__": {"510300.SH": {"volume": 1234, "can_use_volume": 1234}},
            "__current_time__": {"timestamp": 1}}
    full = K.generate_signal(data, "510300.SH", 4.0, 1.0, "sell")
    assert full[0]["volume"] == 1234
    half = K.generate_signal(data, "510300.SH", 4.0, 0.5, "sell")
    assert half[0]["volume"] == 600


# ─────────────── 北京时间：与本机时区无关 ───────────────

def test_is_trade_time_uses_beijing_clock(monkeypatch):
    monkeypatch.setattr(K, "_cn_now", lambda: datetime(2026, 12, 14, 10, 0, 0))
    assert K.is_trade_time() is True
    monkeypatch.setattr(K, "_cn_now", lambda: datetime(2026, 12, 14, 22, 0, 0))
    assert K.is_trade_time() is False
