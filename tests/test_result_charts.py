"""回测结果图表与完整性检查：热力图以 0 为中间色、图能画满、按天计数。"""
import os
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("PyQt5")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

import backtest_result_window as result_window
import duckdb_storage.viewer as viewer
from khUiScale import exact_chart


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _heatmap(app, returns):
    figure = result_window.Figure(figsize=(5, 2), layout=result_window.TightLayoutEngine(pad=0.4))
    holder = SimpleNamespace(monthly_returns_figure=figure, monthly_returns_canvas=result_window.FigureCanvas(figure))
    result_window.BacktestResultWindow.update_monthly_returns_heatmap(holder, pd.DataFrame(returns, columns=["date", "daily_return"]))
    return figure.axes[0]


def test_heatmap_small_gain_is_not_coloured_as_loss(app):
    ax = _heatmap(app, [("2025-01-10", 0.005), ("2025-02-10", -0.03), ("2025-03-10", 0.058), ("2025-04-10", -0.001)])
    image = ax.images[0]
    red, green = (lambda rgba: (rgba[0], rgba[1]))(image.cmap(image.norm(0.5)))
    assert image.norm(0) == pytest.approx(0.5) and red > green  # 0 在正中；涨 0.5% 偏红
    assert [text.get_text() for text in ax.texts] == ["+0.5", "-3.0", "+5.8", "-0.1"]


def test_heatmap_of_flat_months_draws(app):
    assert [text.get_text() for text in _heatmap(app, [("2025-01-10", 0.0), ("2025-02-10", 0.0)]).texts] == ["+0.0", "+0.0"]


def test_chart_buffer_covers_the_whole_widget(app):
    figure = result_window.Figure()
    canvas = exact_chart(result_window.FigureCanvas(figure))
    canvas.show()
    for width in range(420, 460):
        canvas.resize(width, 200)
        app.processEvents()
        canvas.draw()
        assert np.asarray(canvas.buffer_rgba()).shape[:2] == (200, width)


def _integrity(period, frame, days, monkeypatch):
    monkeypatch.setattr(viewer, "khQTTools", SimpleNamespace(_get_trade_days_list=lambda start, end: days))
    shown = {}
    dialog = SimpleNamespace(
        manager=SimpleNamespace(get_kline_data=lambda *args: frame), stock_code="000001.SZ", period=period,
        start_date="2025-01-02", end_date="2025-01-06", stats_label=SimpleNamespace(setText=lambda text: shown.update(text=text)),
        plot_integrity_matrix=lambda trade_days, status: shown.update(status=status))
    viewer.DataIntegrityDialog.check_integrity(dialog)
    return shown


def test_integrity_counts_each_day(app, monkeypatch):
    days = [pd.Timestamp(day).to_pydatetime() for day in ("2025-01-02", "2025-01-03", "2025-01-06")]
    times = list(pd.date_range("2025-01-02 09:31", periods=240, freq="min")) + list(pd.date_range("2025-01-03 09:31", periods=100, freq="min"))
    frame = pd.DataFrame({"time": times, "close": np.ones(len(times))})
    shown = _integrity("1m", frame, days, monkeypatch)
    assert shown["status"] == {"2025-01-02": "complete", "2025-01-03": "partial", "2025-01-06": "none"}
    assert "完整 1 天" in shown["text"] and "部分 1 天" in shown["text"] and "缺失 1 天" in shown["text"]


def test_integrity_without_data_says_so_instead_of_still_checking(app, monkeypatch):
    days = [pd.Timestamp("2025-01-02").to_pydatetime()]
    assert _integrity("5m", pd.DataFrame(), days, monkeypatch) == {"text": "这段时间里没有 5m 数据"}
    assert _integrity("5m", pd.DataFrame(), [], monkeypatch) == {"text": "这段时间里没有交易日"}
