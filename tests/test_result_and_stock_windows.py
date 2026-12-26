# coding: utf-8
"""2026-12-25 回测结果窗口与个股分析：用真实窗口打开临时结果目录，核对数字、曲线起点和悬停提示。"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pandas as pd
import pytest
from PyQt5.QtWidgets import QApplication, QMessageBox

APP = QApplication.instance() or QApplication([])

import khQTTools
import stock_analysis_window as sw

DAYS = ["2025-01-02", "2025-01-03", "2025-01-06"]
CLOSES = {"000001.SZ": [10.0, 10.5, 11.0], "000002.SZ": [7.0, 7.1, 6.64]}


def _history(symbol_list, fields=None, fre_step="1d", current_time=None, **_kwargs):
    if fre_step == "1d":
        close = CLOSES[symbol_list]
        frame = pd.DataFrame({"time": DAYS, "open": close, "high": close, "low": close, "close": close, "volume": 100})
    elif fre_step == "5m":
        frame = pd.DataFrame({"time": ["2025-01-02 15:00:00", "2025-01-03 09:35:00", "2025-01-03 09:40:00"],
                              "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1})
    else:
        frame = pd.DataFrame()
    return {symbol_list: frame}


@pytest.fixture
def result_dir(tmp_path):
    folder = tmp_path / "result"
    folder.mkdir()

    def save(name, frame):
        frame.to_csv(folder / name, index=False, encoding="utf-8-sig")

    save("config.csv", pd.DataFrame([{
        "start_time": "20250102", "end_time": "20250106", "init_capital": 1000000.0, "benchmark": "000300.SH",
        "strategy_file": "x.py", "stock_pool": "000001.SZ,000002.SZ", "min_volume": 100, "kline_period": "1d", "dividend_type": "front",
    }]))
    save("daily_stats.csv", pd.DataFrame({
        "date": DAYS, "total_asset": [990000.0, 1000000.0, 1010000.0], "cash": 800000.0, "market_value": 190000.0, "daily_return": 0.0,
        "benchmark_close": 3800.0, "benchmark_nav": 1.0,
    }))
    save("benchmark.csv", pd.DataFrame({"date": DAYS, "close": 3800.0}))
    save("trades.csv", pd.DataFrame([
        {"datetime": "2025-01-02 10:15:00", "code": "000001.SZ", "action": "buy", "price": 10.0, "volume": 10000, "amount": 100000.0, "commission": 5.0},
        {"datetime": "2025-01-03 14:05:00", "code": "000002.SZ", "action": "buy", "price": 7.2, "volume": 10000, "amount": 72000.0, "commission": 5.0},
    ]))
    return folder


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(khQTTools, "khHistory", _history)
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: pytest.fail(str(a[2])))


@pytest.fixture
def result_window(result_dir, quiet):
    import backtest_result_window as rw

    window = rw.BacktestResultWindow(str(result_dir))
    end = time.time() + 30
    while "%" not in window.info_labels["总收益率"].text() and time.time() < end:  # 后台读完文件后才填
        APP.processEvents()
        time.sleep(0.01)
    while window.trades_table.rowCount() != 2 and time.time() < end:
        APP.processEvents()
    yield window
    window.close()
    window.deleteLater()
    APP.processEvents()


# ---------------------------------------------------------------- 回测结果窗口
def test_strategy_curve_starts_from_initial_capital(result_window):
    rows = result_window._hover_rows
    assert rows["strategy"].round(4).tolist() == [0.99, 1.0, 1.01]  # 以前拿首日资产当 1，最后是 1.0202，与总收益率 +1% 对不上
    assert rows["pnl"].tolist() == [-10000.0, 10000.0, 10000.0]  # 首日亏的 1 万以前显示为 0
    assert result_window.info_labels["总收益率"].text() == "+1.00%"
    assert rows["buy"].tolist()[:2] == [10000, 10000] and np.isnan(rows["sell"]).all()


def test_hover_repaints_only_the_hover_layer(result_window):
    result_window.show()
    APP.processEvents()
    canvas = result_window.ax.figure.canvas
    canvas.draw()
    drawn = []
    canvas.mpl_connect("draw_event", drawn.append)
    x, y = result_window.ax.transData.transform((result_window._hover_x[1], 1.0))
    from matplotlib.backend_bases import MouseEvent

    canvas.callbacks.process("motion_notify_event", MouseEvent("motion_notify_event", canvas, x, y))
    APP.processEvents()
    assert "2025-01-03" in result_window._hover_box.get_text()
    assert drawn == []  # 以前每动一下鼠标重画整张图，十年的结果一次要两秒


# ---------------------------------------------------------------- 个股分析
def _open(result_dir, positions=None):
    trades = pd.read_csv(result_dir / "trades.csv", encoding="utf-8-sig")
    daily = pd.read_csv(result_dir / "daily_stats.csv", encoding="utf-8-sig")
    if positions is not None:
        daily["positions"] = positions
    window = sw.StockAnalysisWindow(str(result_dir), trades, daily)
    APP.processEvents()
    return window


def test_floating_pnl_never_uses_the_previous_stock_price(result_dir, quiet):
    window = _open(result_dir)
    assert "总盈亏: +9,995.00" in window.stats_label.text()
    window.stock_combo.setCurrentIndex(1)
    # 10000 股 × 6.64 - 72005；以前沿用上一只的收盘价 11.00，显示 +37,995
    assert "总盈亏: -5,605.00" in window.stats_label.text()
    window.deleteLater()


def test_total_and_curve_use_account_market_value(result_dir, quiet):
    row = "{{'000001.SZ': {{'volume': 10000, 'market_value': np.float64({})}}}}".format
    window = _open(result_dir, [row(100000.0), row(104000.0), row(109000.0)])
    assert "总盈亏: +8,995.00" in window.stats_label.text()  # 账户市值 109000，不是日线复权价 × 持仓 110000
    trades, _position, _cost = window._calculate_trade_pnl(window.trades_df[window.trades_df["code"] == "000001.SZ"].copy())
    curve = window._calculate_daily_total_pnl(trades, _history("000001.SZ")["000001.SZ"])
    assert [round(v, 2) for v in curve.values()] == [-5.0, 3995.0, 8995.0]
    window.deleteLater()


def test_missing_price_is_said_instead_of_zero(result_dir, quiet, monkeypatch):
    monkeypatch.setattr(khQTTools, "khHistory", lambda symbol_list, **k: {symbol_list: pd.DataFrame()})
    window = _open(result_dir)
    text = window.stats_label.text()
    assert "算不出浮动盈亏" in text and "+0.00" not in text and "span" not in text
    window.deleteLater()


def test_trade_table_keeps_time_of_minute_trades(result_dir, quiet):
    window = _open(result_dir)
    assert window.trades_table.item(0, 0).text() == "2025-01-02 10:15:00"
    window.deleteLater()


def test_intraday_chart_falls_back_to_5m(monkeypatch):
    monkeypatch.setattr(khQTTools, "khHistory", _history)
    window = SimpleNamespace(kline_cache={}, dividend_type="front")
    frame, period = sw.StockAnalysisWindow._load_intraday_kline(window, "000001.SZ", "20250103")
    assert period == "5m" and len(frame) == 2


def test_held_market_values_reads_positions_text():
    daily = pd.DataFrame({"date": DAYS, "positions": [
        "{'000001.SZ': {'volume': 100, 'market_value': np.float64(1050.5)}, '000002.SZ': {'market_value': 7.0}}",
        "{'000001.SZ': {'volume': 100, 'market_value': 1.2e+06}}", "{}"]})
    assert sw.held_market_values(daily, "000001.SZ") == {"20250102": 1050.5, "20250103": 1.2e6}
    assert sw.held_market_values(daily.drop(columns="positions"), "000001.SZ") == {}


def test_bars_are_one_artist_and_keep_height():
    from matplotlib.figure import Figure

    ax = Figure().add_subplot()
    bars = sw.add_bars(ax, [0, 1, 2], [3.0, -2.0, 1.0], color="r")
    tops = [(path.vertices[:, 1].min(), path.vertices[:, 1].max()) for path in bars.get_paths()]
    assert tops == [(0.0, 3.0), (-2.0, 0.0), (0.0, 1.0)] and len(ax.patches) == 0


def test_chart_queries_do_not_warn_about_missing_history(caplog):
    args = ("000001.SZ", "1d", ["close"], "front", "只取到 3 根")
    khQTTools._KHIST_MISSING_WARNED.clear()
    with khQTTools.kh_history_quiet():
        khQTTools._warn_kh_history_missing_once(*args)
    assert not caplog.records
    khQTTools._warn_kh_history_missing_once(*args)
    assert caplog.records  # 策略里查历史时照常提示


def test_every_chart_window_uses_the_same_font_order():
    """字体是全局设置：以前先打开数据管理，结果窗口的图就从雅黑变成黑体。"""
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    lists = set()
    for name in ("backtest_result_window.py", "stock_analysis_window.py", os.path.join("duckdb_storage", "viewer.py")):
        with open(os.path.join(root, name), encoding="utf-8") as source:
            lists.add(re.search(r"rcParams\['font\.sans-serif'\] = (\[.*?\])", source.read()).group(1))
    assert len(lists) == 1
