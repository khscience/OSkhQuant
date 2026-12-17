# coding: utf-8
"""3.5.0 显示类修复移植（结果窗口与个股分析窗口）。

1. 基准无数据时，结果窗口基准收益/年化/α/β 显示 "--"，不再显示 +0.00% / β=0。
2. 同一时间戳先买后卖：按时间排序必须稳定，否则卖出被排到买入前、整笔漏算。
3. 结果窗口胜率：平盈亏卖出不计入胜负。
4. 收益恒定时波动率只剩浮点噪声，夏普按 0 处理。
5. 个股分析：卖出量超过持仓时按持仓量分摊成本；胜率与结果窗口同一规则。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace

import pandas as pd
import pytest

from backtest_result_window import BacktestResultWindow, read_backtest_result_data
from stock_analysis_window import StockAnalysisWindow, _price_win_rate


def _daily(n=15, rets=None):
    rets = rets if rets is not None else [0.001 * ((-1) ** i) for i in range(n)]
    assets, v = [], 1_000_000.0
    for r in rets:
        v *= 1 + r
        assets.append(v)
    return pd.DataFrame({
        "date": pd.bdate_range("2025-03-03", periods=len(rets)).strftime("%Y-%m-%d"),
        "total_asset": assets, "daily_return": rets,
    })


# ---------- 1. 无基准显示 "--" ----------

def _write_result_dir(d):
    d.mkdir()
    daily = _daily().assign(cash=1_000_000.0, market_value=0.0)
    daily.to_csv(d / "daily_stats.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(columns=["datetime", "code", "action", "price", "volume", "amount", "commission"]).to_csv(
        d / "trades.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame([{"start_time": "20250303", "end_time": "20250321", "init_capital": 1e6,
                   "benchmark": "399999.SZ"}]).to_csv(d / "config.csv", index=False, encoding="utf-8-sig")
    return daily


def test_loader_flags_placeholder_benchmark(tmp_path):
    d = tmp_path / "r"
    daily = _write_result_dir(d)
    assert read_backtest_result_data(str(d))["benchmark_available"] is False
    # 空的 benchmark.csv 也算无基准
    pd.DataFrame(columns=["date", "close"]).to_csv(d / "benchmark.csv", index=False, encoding="utf-8-sig")
    assert read_backtest_result_data(str(d))["benchmark_available"] is False
    pd.DataFrame({"date": daily["date"], "close": [4000 + i for i in range(15)]}).to_csv(
        d / "benchmark.csv", index=False, encoding="utf-8-sig")
    assert read_backtest_result_data(str(d))["benchmark_available"] is True


class _Label:
    def __init__(self):
        self.text = ""
        self.tip = ""

    def setText(self, text):
        self.text = text

    def setStyleSheet(self, _style):
        pass

    def setToolTip(self, tip):
        self.tip = tip


class _Labels(dict):
    def __missing__(self, key):
        self[key] = _Label()
        return self[key]


_BORROWED = ("update_basic_info", "set_value_color", "calculate_alpha", "calculate_alpha_beta",
             "calculate_annualized_benchmark_return", "calculate_max_drawdown",
             "calculate_sharpe_ratio", "calculate_sortino_ratio", "calculate_volatility",
             "calculate_benchmark_return")


class _FakeWindow:
    def __init__(self, backtest_dir, benchmark_available):
        self.backtest_dir = str(backtest_dir)
        self.benchmark_available = benchmark_available
        self.benchmark_code = "399999.SZ"
        self.benchmark_base_price = 1.0
        self.benchmark_df = None
        self.font_scale = 1.0
        self.risk_free_rate = 0.03
        self._drawdown_init_capital = 1_000_000.0
        self.info_labels = _Labels()
        for key in ("基准收益率", "基准年化收益率", "阿尔法", "贝塔"):
            self.info_labels[key] = _Label()


for _name in _BORROWED:
    setattr(_FakeWindow, _name, getattr(BacktestResultWindow, _name))


def _run_basic_info(tmp_path, available):
    d = tmp_path / "r"
    daily = _write_result_dir(d)
    if available:
        pd.DataFrame({"date": daily["date"], "close": [4000 + i for i in range(15)]}).to_csv(
            d / "benchmark.csv", index=False, encoding="utf-8-sig")
    data = read_backtest_result_data(str(d))
    assert data["benchmark_available"] is available
    window = _FakeWindow(d, data["benchmark_available"])
    window.benchmark_base_price = data["benchmark_base_price"]
    window.update_basic_info(data["config_row"], data["daily_stats_df"], data["benchmark_df"])
    return window


def test_no_benchmark_shows_dashes(tmp_path):
    window = _run_basic_info(tmp_path, available=False)
    for key in ("基准收益率", "基准年化收益率", "阿尔法", "贝塔"):
        assert window.info_labels[key].text == "--", key
        assert "399999.SZ" in window.info_labels[key].tip


def test_benchmark_available_keeps_numbers(tmp_path):
    window = _run_basic_info(tmp_path, available=True)
    for key in ("基准收益率", "基准年化收益率", "阿尔法", "贝塔"):
        assert window.info_labels[key].text not in ("", "--"), key


# ---------- 2~4. 结果窗口胜率、排序、夏普 ----------

def _same_ts_trades():
    rows = []
    for i in range(30):
        dt = f"2025-03-{3 + i % 20:02d} 15:00:00"
        code = f"5130{50 + i % 3}.SH"
        sell_px = 1.010 if i % 2 else 0.990
        rows.append((dt, code, "buy", 1.000, 10000))
        rows.append((dt, code, "sell", sell_px, 10000))
    rows.sort(key=lambda r: r[0])
    return pd.DataFrame(rows, columns=["datetime", "code", "action", "price", "volume"])


def _gui_win_rate(trades):
    df = trades.rename(columns={"datetime": "time", "action": "direction"})
    return BacktestResultWindow.calculate_win_rate_and_profit_ratio(SimpleNamespace(), df)


def test_gui_same_timestamp_buy_then_sell_keeps_file_order():
    win_rate, profit_ratio = _gui_win_rate(_same_ts_trades())
    assert win_rate == pytest.approx(0.5)
    assert profit_ratio == pytest.approx(1.0)


def _flat_trades():
    return pd.DataFrame([
        ("2025-03-03 09:31:00", "600000.SH", "buy", 10.0, 1000),
        ("2025-03-04 09:31:00", "600000.SH", "sell", 10.0, 1000),
        ("2025-03-05 09:31:00", "600000.SH", "buy", 10.0, 1000),
        ("2025-03-06 09:31:00", "600000.SH", "sell", 11.0, 1000),
        ("2025-03-07 09:31:00", "600000.SH", "buy", 10.0, 1000),
        ("2025-03-10 09:31:00", "600000.SH", "sell", 9.0, 1000),
    ], columns=["datetime", "code", "action", "price", "volume"])


def test_gui_breakeven_sell_not_counted():
    win_rate, profit_ratio = _gui_win_rate(_flat_trades())
    assert win_rate == pytest.approx(0.5)
    assert profit_ratio == pytest.approx(1.0)


def test_sharpe_constant_returns_not_astronomical():
    daily = _daily(rets=[0.01] * 20)
    window = SimpleNamespace(risk_free_rate=0.03, backtest_dir="__no_such_dir__")
    window.calculate_volatility = lambda r: BacktestResultWindow.calculate_volatility(window, r)
    assert BacktestResultWindow.calculate_sharpe_ratio(window, daily["daily_return"]) == 0.0


# ---------- 5. 个股分析 ----------

def _row(dt, action, price, volume, fee=5.0):
    return {
        "datetime": dt, "code": "000001.SZ", "action": action, "price": price,
        "volume": volume, "amount": price * volume, "commission": fee,
        "stamp_tax": 0.0, "transfer_fee": 0.0, "flow_fee": 0.0,
    }


class _FakeLabel:
    def __init__(self):
        self.text = ""

    def setText(self, text):
        self.text = text


def _stats_window():
    window = StockAnalysisWindow.__new__(StockAnalysisWindow)
    window.stats_label = _FakeLabel()
    window.daily_stats_df = None
    window.daily_kline_df = None
    return window


def test_stock_win_rate_matches_result_window_rule():
    """不赚不亏的卖出、无持仓的卖出都不进分母；按成交价计算，不扣手续费。"""
    trades = pd.DataFrame([
        _row("2025-01-02", "buy", 10.0, 1000),
        _row("2025-01-03", "sell", 11.0, 1000),            # 盈利
        _row("2025-01-06", "sell", 11.0, 500),             # 无持仓的卖出
        _row("2025-01-07", "buy", 10.0, 1000),
        _row("2025-01-08", "sell", 10.0, 1000),            # 按成交价不赚不亏（扣费后为负，也不计入）
        _row("2025-01-09", "buy", 10.0, 1000),
        _row("2025-01-10", "sell", 9.0, 1000),             # 亏损
    ])
    window = _stats_window()
    trades, pos, cost = window._calculate_trade_pnl(trades)
    window._update_stats(trades, "000001.SZ", pos, cost)

    gui = _gui_win_rate(trades[["datetime", "code", "action", "price", "volume"]])[0]
    assert _price_win_rate(trades) == pytest.approx(0.5)
    assert gui == pytest.approx(0.5)
    assert "胜率: 50.0%" in window.stats_label.text


def test_stock_win_rate_same_as_result_window_on_same_timestamp_trades():
    trades = _same_ts_trades()
    trades = trades[trades["code"] == "513050.SH"].reset_index(drop=True)
    assert _price_win_rate(trades) == pytest.approx(_gui_win_rate(trades)[0])


def test_oversell_apportions_cost_by_held_position():
    trades = pd.DataFrame([
        _row("2025-01-02", "buy", 10.0, 1000),
        _row("2025-01-03", "sell", 11.0, 1500),  # 卖出量超过持仓
    ])
    window = _stats_window()
    trades, pos, cost = window._calculate_trade_pnl(trades)
    # 成本 10*1000+5；卖出按持仓 1000 股计 11000，再扣本笔费用 5
    assert trades.loc[1, "pnl"] == pytest.approx(11.0 * 1000 - (10.0 * 1000 + 5.0) - 5.0)
    assert pos == 0 and cost == 0


def test_daily_pnl_oversell_matches_trade_table():
    trades = pd.DataFrame([
        _row("2025-01-02 10:00:00", "buy", 10.0, 1000),
        _row("2025-01-03 10:00:00", "sell", 11.0, 1500),
    ])
    window = _stats_window()
    table, _, _ = window._calculate_trade_pnl(trades.copy())
    kline = pd.DataFrame({"time": ["2025-01-02", "2025-01-03"], "close": [10.0, 11.0]})
    daily = window._calculate_daily_total_pnl(trades, kline)
    assert list(daily.values())[-1] == pytest.approx(table.loc[1, "cum_pnl"])
