# coding: utf-8
"""数据管理：查询途中切换、SQL、CSV 导出、空列表提示的回归测试，全部使用临时目录。"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import duckdb
import numpy as np
import pandas as pd
import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QFileDialog, QMessageBox, QTreeWidgetItem

APP = QApplication.instance() or QApplication([])
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _bars(price, count=3):
    return pd.DataFrame({
        "time": pd.date_range("2025-01-02", periods=count),
        "open": price, "high": price, "low": price, "close": float(price), "volume": 100.0,
    })


class _StockDB:
    def __init__(self, conn):
        self.conn = conn

    def get_all_counts(self):
        return {"1d": 3, "1m": 3, "5m": 0, "tick": 0}


class _Manager:
    """查询要等 release 才返回，用来模拟大表查询。"""

    read_only = True

    def __init__(self, root):
        self.data_root = str(root)
        self.release = threading.Event()
        self.asked, self.running, self.overlapped = [], 0, False
        self.conn = duckdb.connect()

    def get_stock_db(self, code):
        return _StockDB(self.conn)

    def get_kline_data(self, code, period, start=None, end=None):
        self.asked.append((code, period))
        self.running += 1
        self.overlapped |= self.running > 1
        self.release.wait(10)
        self.running -= 1
        if code == "BAD.SZ":
            raise RuntimeError("读取失败")
        return _bars(int(code[:6]))

    def get_kline_data_range(self, code, period):
        return pd.Timestamp("2024-01-02"), pd.Timestamp("2024-12-31")

    def get_available_stocks(self, period=None, market=None):
        return []

    def close_all(self):
        assert self.running == 0, "查询还没结束就关闭连接"


def _pump(condition, seconds=10):
    end = time.time() + seconds
    while not condition() and time.time() < end:
        APP.processEvents()
        time.sleep(0.005)
    assert condition()


@pytest.fixture
def viewer(monkeypatch, tmp_path):
    from duckdb_storage.viewer import DuckDBViewer

    shown = []
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: shown.append(a[2]))
    for market in ("SH", "SZ", "BJ"):
        (tmp_path / market).mkdir()
    for code in ("000001", "000002", "000003"):
        (tmp_path / "SZ" / f"{code}.db").touch()
    v = DuckDBViewer(data_root=None, read_only=True)
    v.shown = shown
    v.manager = _Manager(tmp_path)
    yield v
    if v.manager is not None:
        v.manager.release.set()
    v._drop_queries()
    v.manager = None
    v.deleteLater()
    APP.processEvents()


def _click(viewer, code):
    item = QTreeWidgetItem([code, ""])
    item.setData(0, Qt.UserRole, code)
    viewer.on_stock_selected(item, 0)


# ---------------------------------------------------------------- 查询途中切换
def test_switching_stock_while_query_runs_shows_only_the_last_one(viewer):
    manager = viewer.manager
    _click(viewer, "000001.SZ")
    _pump(lambda: manager.asked)
    first = viewer.load_thread
    _click(viewer, "000002.SZ")
    viewer.on_period_changed("1m")
    _click(viewer, "000003.SZ")
    assert viewer.load_thread is first and first.isRunning()  # 旧线程仍被引用，不会带着整个进程退出
    manager.release.set()
    _pump(lambda: viewer.load_thread is None)

    assert [code for code, _period in manager.asked] == ["000001.SZ", "000003.SZ"]  # 中间那只不必再查
    assert not manager.overlapped
    assert viewer.data_model._df["close"].tolist() == [3.0] * 3
    assert viewer.data_info_label.text().startswith("共 3 条记录")
    assert not viewer.progress_bar.isVisible()


def test_result_of_previous_stock_is_dropped(viewer):
    """查询途中点到一只库文件已不存在的股票：上一只的结果回来后不能显示在它名下。"""
    _click(viewer, "000001.SZ")
    _pump(lambda: viewer.manager.asked)
    _click(viewer, "000099.SZ")
    viewer.manager.release.set()
    _pump(lambda: viewer.load_thread is None)
    assert len(viewer.data_model._df) == 0
    assert "库文件已不在" in viewer.data_info_label.text()


def test_failed_query_clears_previous_rows(viewer):
    viewer.manager.release.set()
    _click(viewer, "000001.SZ")
    _pump(lambda: viewer.load_thread is None)
    assert len(viewer.data_model._df) == 3
    viewer.current_stock = "BAD.SZ"
    viewer.query_data()
    _pump(lambda: viewer.load_thread is None)
    assert len(viewer.data_model._df) == 0 and viewer.data_info_label.text() == "查询失败"
    assert viewer.shown == ["读取失败"]


def test_closing_connection_waits_for_running_query(viewer):
    manager = viewer.manager
    _click(viewer, "000001.SZ")
    _pump(lambda: manager.asked)
    threading.Timer(0.2, manager.release.set).start()
    viewer._close_current_manager()  # _Manager.close_all 会检查查询是否已经结束
    assert viewer.manager is None and viewer.load_thread is None
    APP.processEvents()
    assert len(viewer.data_model._df) == 0


def test_empty_result_tells_local_range(viewer):
    viewer.current_stock = "000001.SZ"
    viewer.on_data_loaded(pd.DataFrame())
    assert viewer.data_info_label.text() == "所选日期内没有数据 | 本地 1d 数据范围: 2024-01-02 ~ 2024-12-31"
    viewer.manager.get_kline_data_range = lambda code, period: (None, None)
    viewer.on_data_loaded(pd.DataFrame())
    assert viewer.data_info_label.text() == "本地没有 1d 数据"


def test_empty_list_explains_missing_index(viewer, tmp_path):
    viewer.refresh_stock_list()
    assert "核验索引" in viewer.data_info_label.text()
    for file in (tmp_path / "SZ").iterdir():
        file.unlink()
    viewer.refresh_stock_list()
    assert "还没有行情数据" in viewer.data_info_label.text()


# ---------------------------------------------------------------- SQL
def test_long_sql_can_be_cancelled(viewer):
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QProgressDialog, QPushButton

    viewer.current_stock = "000001.SZ"
    viewer.sql_edit.setPlainText("SELECT sum(a.i * b.i) FROM range(1000000) a(i), range(1000000) b(i)")
    texts = []

    def cancel():
        dialog = viewer.findChild(QProgressDialog)
        if dialog is None:
            QTimer.singleShot(50, cancel)
            return
        texts.append(dialog.labelText())
        dialog.findChild(QPushButton).click()

    QTimer.singleShot(400, cancel)
    viewer.execute_sql()
    assert texts == ["正在执行 SQL…"]
    assert viewer.sql_info_label.text() == "已取消" and viewer.shown == []
    viewer.sql_edit.setPlainText("SELECT 1 AS x")
    viewer.execute_sql()  # 取消后连接仍可用
    assert viewer.sql_info_label.text() == "查询结果: 1 行, 1 列"
    viewer.sql_edit.setPlainText("-- 只有注释")
    viewer.execute_sql()
    assert viewer.sql_info_label.text() == "没有可执行的 SQL 语句"


# ---------------------------------------------------------------- 导出
def test_export_writes_whole_result_not_only_displayed_rows(viewer, monkeypatch, tmp_path):
    target = tmp_path / "out.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(target), "")))
    viewer.export_to_csv()
    assert viewer.shown.pop() == "没有数据可导出"

    viewer.current_stock = "000001.SZ"
    viewer.limit_spin.setValue(100)
    df = _bars(1, 250)
    viewer.on_data_loaded(df)
    assert viewer.data_model.rowCount() == 100
    viewer.export_to_csv()
    assert "250 条记录" in viewer.shown.pop()
    assert len(pd.read_csv(target)) == 250

    def denied(*_args):
        raise PermissionError(13, "Permission denied")

    before = target.read_bytes()
    monkeypatch.setattr("duckdb_storage.viewer.os.replace", denied)
    viewer.export_to_csv()
    assert "Excel" in viewer.shown.pop()
    assert target.read_bytes() == before and os.listdir(tmp_path).count("out.csv.part") == 0


def test_right_click_export_without_data_creates_no_file(viewer, monkeypatch, tmp_path):
    target = tmp_path / "none.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(target), "")))
    viewer.manager.get_kline_data = lambda code, period: pd.DataFrame()
    viewer.export_stock_data("000001.SZ")
    assert "没有 1d 数据" in viewer.shown.pop() and not target.exists()


@pytest.mark.parametrize("shift", [pd.Timedelta(0), pd.Timedelta("9h31min"), pd.to_timedelta(np.arange(7) * 500, unit="ms")])
def test_csv_matches_pandas_output(tmp_path, shift):
    from duckdb_storage.viewer import write_csv

    df = pd.DataFrame({
        "time": pd.date_range("2025-01-02", periods=7) + shift,
        "close": [1.0, 2.5, np.nan, 0.001, 1234567890.12, 1e-7, 3.0],
        "count": range(7),
        "optional": pd.array([1, None, 3, 4, 5, 6, 7], dtype="Int64"),
        "dividend_type": ["none", None, "a,b", 'c"d', "中文", "x", "y"],
    })
    path = tmp_path / "a'b.csv"
    write_csv(df, str(path), chunk=3)
    assert path.read_bytes() == b"\xef\xbb\xbf" + df.to_csv(index=False, lineterminator="\n").encode("utf-8")
    df["flag"] = [True, False] * 3 + [True]  # DuckDB 会写成小写 true，改由 pandas 写
    write_csv(df, str(path))
    assert path.read_bytes() == b"\xef\xbb\xbf" + df.to_csv(index=False, lineterminator="\n").encode("utf-8")
    assert os.listdir(tmp_path) == ["a'b.csv"]


# ---------------------------------------------------------------- 销毁窗口时后台线程还在跑
# ---------------------------------------------------------------- 数据完整性检查图
def test_integrity_chart_hover_names_the_day_under_the_mouse(viewer):
    from duckdb_storage.viewer import DataIntegrityDialog

    dialog = DataIntegrityDialog.__new__(DataIntegrityDialog)
    days = [day.strftime("%Y-%m-%d") for day in pd.bdate_range("2025-01-01", periods=23)]
    dialog._cells = (9, days, {day: "complete" for day in days[:3]})
    # 每格以整数坐标为中心；以前格子右半边和下半边报的是旁边那天
    for x, y, index in ((0.0, 0.0, 0), (0.45, 0.45, 0), (-0.45, -0.45, 0), (2.4, 1.4, 11), (4.4, 2.0, 22)):
        assert dialog._hover_text(x, y).startswith(days[index])
    assert dialog._hover_text(0.4, 0).endswith("完整数据") and dialog._hover_text(4, 0).endswith("无数据")
    assert dialog._hover_text(5.0, 2.0) is None


def test_integrity_chart_draws_long_history_quickly(viewer, monkeypatch):
    from duckdb_storage.viewer import DataIntegrityDialog

    monkeypatch.setattr(DataIntegrityDialog, "check_integrity", lambda self: None)
    dialog = DataIntegrityDialog(viewer.manager, "000001.SZ", "1d", "2000-01-01", "2025-01-01", viewer)
    days = [day.strftime("%Y-%m-%d") for day in pd.bdate_range("2000-01-01", periods=6500)]
    dialog.plot_integrity_matrix(days, {day: "complete" for day in days[:4000]})
    axes = dialog.figure.axes[0]
    assert len(axes.patches) < 10  # 以前每个交易日一个图形对象，打开和每次移动鼠标都要重画几千个
    shown = axes.collections[0].get_array().compressed()
    assert (shown == 0).sum() == 4000 and (shown == 2).sum() == 2500
    dialog.deleteLater()


# ---------------------------------------------------------------- 修复、导入之后
def test_browsing_reconnects_after_task_released_the_connection(viewer, tmp_path, monkeypatch):
    manager = viewer.manager
    manager.release.set()
    viewer.data_root = str(tmp_path)
    opened = []

    def reopen(path, read_only):
        opened.append(read_only)
        viewer.manager = manager

    monkeypatch.setattr(viewer, "_open_manager", reopen)
    _click(viewer, "000001.SZ")
    _pump(lambda: viewer.load_thread is None)
    viewer._close_current_manager()
    viewer.manager = None  # 修复或导入开始前
    assert viewer.manager is None

    monkeypatch.setattr("duckdb_storage.viewer.DuckDBViewer._local_database_release_blockers", lambda self: ["WAL 修复"])
    _click(viewer, "000002.SZ")
    assert viewer.shown == ["以下任务正在使用数据库，结束后才能查看行情数据：\nWAL 修复"]
    assert len(viewer.data_model._df) == 0  # 不把上一只的数据留在新股票名下

    monkeypatch.setattr("duckdb_storage.viewer.DuckDBViewer._local_database_release_blockers", lambda self: [])
    _click(viewer, "000002.SZ")
    _pump(lambda: viewer.load_thread is None)
    assert opened == [True] and viewer.data_model._df["close"].tolist() == [2.0] * 3
    assert len(viewer.shown) == 1


def test_dropped_query_does_not_leave_loading_text(viewer):
    manager = viewer.manager
    _click(viewer, "000001.SZ")
    _pump(lambda: manager.asked)
    threading.Timer(0.1, manager.release.set).start()
    viewer._close_current_manager()
    viewer.manager = None  # 查询途中开始导入或修复
    _pump(lambda: "已中断" in viewer.data_info_label.text(), 3)
    assert not viewer.progress_bar.isVisible()


def test_deleting_another_stock_reloads_the_current_one(viewer, monkeypatch):
    manager = viewer.manager
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    monkeypatch.setattr(viewer, "_request_writable_manager", lambda name: None)
    monkeypatch.setattr(viewer, "_ensure_read_only_manager", lambda: manager)
    _click(viewer, "000001.SZ")
    _pump(lambda: manager.asked)
    threading.Timer(0.1, manager.release.set).start()
    viewer.delete_stock_data("000002.SZ")
    _pump(lambda: viewer.load_thread is None)
    assert viewer.data_info_label.text().startswith("共 3 条记录")
