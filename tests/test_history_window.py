"""回测历史窗口：先显示缓存、数字按大小排、筛选叠加、只删看得见的；本地数据查看器填表不串行。"""
import json
import os
import shutil
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt5")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QMessageBox, QTableWidget

import BacktestHistoryManager as history
from khUiScale import NumberItem


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _result(root, name, strategy, total_return, days_ago=0):
    path = root / name
    path.mkdir(parents=True)
    (path / "summary.csv").write_text(
        "init_capital,final_capital,total_return,annual_return,max_drawdown\n"
        f"1000000,{1000000 * (1 + total_return / 100)},{total_return},{total_return},1\n", encoding="utf-8")
    (path / "config.csv").write_text(
        "strategy_file,start_time,end_time,init_capital\n" f"{strategy}.py,20250101,20250601,1000000\n", encoding="utf-8")
    stamp = time.time() - days_ago * 86400 - 5
    for item in (*path.iterdir(), path):
        os.utime(item, (stamp, stamp))
    return path


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    root = tmp_path / "results"
    root.mkdir()
    monkeypatch.setattr(history, "get_backtest_results_dirs", lambda *a, **k: [str(root)])
    monkeypatch.setattr(history, "_history_cache_path", lambda: str(tmp_path / "cache.json"))
    shown = []
    for kind in ("information", "critical", "warning"):
        monkeypatch.setattr(QMessageBox, kind, lambda _p, title, text, *a, _k=kind, **k: shown.append((_k, text)) or QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda _p, title, text, *a, **k: shown.append(("question", text)) or QMessageBox.Yes)
    windows = []

    def open_window():
        win = history.BacktestHistoryManager()
        windows.append(win)
        win.root, win.shown = root, shown
        settle(app, win)
        return win

    yield root, open_window
    for win in windows:
        win.close()
    app.processEvents()


def settle(app, win):
    """等载入线程和分批填表都做完。"""
    end = time.monotonic() + 15
    while time.monotonic() < end:
        app.processEvents()
        if win._scan_thread is None and win.results_table.rowCount() == len(win.results_data) and all(
                win.results_table.item(row, 9) for row in range(win.results_table.rowCount())):
            app.processEvents()
            return
        time.sleep(0.005)
    raise AssertionError("历史窗口没有载入完")


def rows(win, col=1, visible=True):
    table = win.results_table
    return [table.item(r, col).text() for r in range(table.rowCount()) if not (visible and table.isRowHidden(r))]


def check(win, *names):
    for row in range(win.results_table.rowCount()):
        if win.results_table.item(row, 1).text() in names:
            win.results_table.item(row, 0).setCheckState(Qt.Checked)


def test_numbers_sort_by_size(app, window):
    root, open_window = window
    for i, value in enumerate((9, 120, -3.2, 10.5, 2)):
        _result(root, f"r{i}", f"策略{i}", value)
    win = open_window()
    win.results_table.sortItems(6, Qt.DescendingOrder)
    assert rows(win, 6) == ["120.00%", "10.50%", "9.00%", "2.00%", "-3.20%"]
    win.results_table.sortItems(5, Qt.AscendingOrder)
    assert rows(win, 5) == ["968,000", "1,020,000", "1,090,000", "1,105,000", "2,200,000"]


def test_missing_number_sorts_lowest(app):
    table = QTableWidget(3, 1)
    for row, (text, value) in enumerate((("5", 5), ("--", None), ("-9", -9))):
        table.setItem(row, 0, NumberItem(text, value))
    table.sortItems(0, Qt.AscendingOrder)
    assert [table.item(row, 0).text() for row in range(3)] == ["--", "-9", "5"]


def test_search_and_date_work_together_and_survive_refresh(app, window):
    root, open_window = window
    _result(root, "a", "网格新", 1)
    old = time.strftime("%Y%m%d_%H%M%S", time.localtime(time.time() - 40 * 86400))  # 创建时间取自目录名
    _result(root, f"b_20250101_20250601_{old}", "网格旧", 2)
    _result(root, "c", "均线新", 3)
    win = open_window()
    assert [win.filter_combo.itemText(i) for i in range(win.filter_combo.count())] == ["全部", "最近7天", "最近30天", "最近90天"]
    win.search_edit.setText("网格")
    assert sorted(rows(win)) == ["网格新", "网格旧"]
    win.filter_combo.setCurrentIndex(1)
    assert rows(win) == ["网格新"]
    _result(root, "d", "均线又一个", 4)
    win.load_results()
    settle(app, win)
    assert rows(win) == ["网格新"] and win.results_table.rowCount() == 4
    win.search_edit.clear()
    win.filter_combo.setCurrentIndex(0)
    assert len(rows(win)) == 4


def test_delete_leaves_hidden_checked_rows(app, window):
    root, open_window = window
    _result(root, "a", "网格", 1)
    _result(root, "b", "均线", 2)
    win = open_window()
    check(win, "网格", "均线")
    win.search_edit.setText("网格")
    win.delete_selected_results()
    settle(app, win)
    assert sorted(os.listdir(root)) == ["b"]
    assert "选中的 1 个" in win.shown[0][1] and "另有 1 个勾选的被当前搜索或筛选隐藏" in win.shown[0][1]
    win.search_edit.setText("没有这个")
    win.shown.clear()
    win.delete_selected_results()
    assert win.shown == [("information", "另有 1 个勾选的被当前搜索或筛选隐藏，不会删除。")] and os.listdir(root) == ["b"]


def test_failed_delete_is_named_and_kept(app, window, monkeypatch):
    root, open_window = window
    for name in "abc":
        _result(root, name, f"策略{name}", 1)
    win = open_window()
    real = shutil.rmtree

    def rmtree(path, *a, **k):
        if str(path).endswith("b"):
            raise PermissionError(13, "文件正被占用")
        return real(path, *a, **k)

    monkeypatch.setattr(history.shutil, "rmtree", rmtree)
    check(win, "策略a", "策略b", "策略c")
    win.delete_selected_results()
    settle(app, win)
    assert rows(win) == ["策略b"]
    assert win.shown[-1] == ("critical", "有 1 个没有删掉:\n策略b：文件正被占用")


def test_deleted_result_does_not_come_back_from_a_running_scan(app, window):
    root, open_window = window
    _result(root, "a", "甲", 1)
    _result(root, "b", "乙", 1)
    win = open_window()
    before = list(win._all_results_data)
    win._delete([item for item in before if item["strategy_name"] == "甲"])
    win._on_scan_partial(before)  # 删除之前就读好的一批，删除之后才送到
    settle(app, win)
    assert rows(win) == ["乙"]


def test_second_open_shows_cached_results_without_reading_files(app, window, monkeypatch):
    root, open_window = window
    for i in range(3):
        _result(root, f"r{i}", f"策略{i}", i)
    open_window().close()
    calls = []
    fingerprint = history.BacktestHistoryManager.result_fingerprint
    monkeypatch.setattr(history.BacktestHistoryManager, "result_fingerprint",
                        staticmethod(lambda path: calls.append(os.path.basename(path)) or fingerprint(path)))
    win = open_window()
    assert len(rows(win)) == 3 and not calls
    _result(root, "new", "新的", 9)
    win.load_results()
    settle(app, win)
    assert calls == ["new"] and len(rows(win)) == 4


def test_changed_result_is_read_again(app, window):
    root, open_window = window
    path = _result(root, "r", "策略", 1)
    open_window().close()
    shutil.rmtree(path)
    _result(root, "r", "策略", 7, days_ago=1)
    assert rows(open_window(), 6) == ["7.00%"]


def test_checks_survive_a_refill(app, window):
    root, open_window = window
    for i in range(3):
        _result(root, f"r{i}", f"策略{i}", i)
    win = open_window()
    check(win, "策略1")
    win._on_scan_partial(list(win._all_results_data))
    settle(app, win)
    table = win.results_table
    assert [table.item(r, 1).text() for r in range(3) if table.item(r, 0).checkState() == Qt.Checked] == ["策略1"]


def test_closing_early_keeps_what_was_read(app, window, monkeypatch):
    root, open_window = window
    for i in range(6):
        _result(root, f"r{i}", f"策略{i}", i)
    thread = history._HistoryScanThread
    monkeypatch.setattr(thread, "CHUNK", 2)
    win = open_window()
    os.remove(history._history_cache_path())
    dirs = [(e.name, e.path, e.stat().st_mtime_ns) for e in os.scandir(root)]
    scan = thread(win, dirs)
    stops = iter((False, False, True))
    monkeypatch.setattr(scan, "isInterruptionRequested", lambda: next(stops))
    scan.run()  # 直接在本线程里跑，读完两批后要求停止
    saved = json.load(open(history._history_cache_path(), encoding="utf-8"))["entries"]
    assert len(saved) == 4


def test_local_viewer_refill_after_sort_keeps_rows_together(app):
    viewer = pytest.importorskip("GUIDataViewer")
    win = viewer.GUIDataViewer.__new__(viewer.GUIDataViewer)
    table = QTableWidget()
    table.setSortingEnabled(True)
    holder = type("Holder", (), {"table_widget": table})()

    def fill(data):
        win.__class__._start_table(holder, len(data), ["时间", "收盘"])
        for i, (day, close) in enumerate(data):
            table.setItem(i, 0, viewer.QTableWidgetItem(day))
            table.setItem(i, 1, NumberItem(str(close), close))
        table.setSortingEnabled(True)
        return [(table.item(i, 0).text(), float(table.item(i, 1).text())) for i in range(len(data))]

    first = [("20240102", 9.0), ("20240103", 100.0), ("20240104", 25.0)]
    assert fill(first) == first
    table.sortByColumn(1, Qt.AscendingOrder)
    assert [table.item(i, 1).text() for i in range(3)] == ["9.0", "25.0", "100.0"]
    second = [("20240201", 30.0), ("20240202", 4.0), ("20240203", 200.0), ("20240204", 5.0)]
    assert fill(second) == second


def test_name_column_keeps_room_in_a_narrow_window(app, window, monkeypatch):
    root, open_window = window
    screen = SimpleNamespace(availableGeometry=lambda: SimpleNamespace(width=lambda: 1920))
    monkeypatch.setattr(history, "QApplication", SimpleNamespace(primaryScreen=lambda: screen))  # 离屏平台只有 800 宽
    _result(root, "a", "【1-MA策略案例】双均线多股票_使用khMA函数", 1)
    win = open_window()
    win.show()
    win.resize(400, 400)
    app.processEvents()
    table = win.results_table
    assert table.columnWidth(1) >= 200
    header = table.horizontalHeader()
    assert all(table.columnWidth(col) >= header.sectionSizeHint(col) for col in range(2, 10))


def test_closed_window_ignores_late_results_and_can_be_reopened(app, window):
    root, open_window = window
    _result(root, "a", "甲", 1)
    win = open_window()
    late = list(win._all_results_data)
    win.close()
    win._on_scan_partial(late)
    assert win.results_table.rowCount() == 0
    win.show()  # 主程序会重用关掉的窗口
    win.load_results()
    settle(app, win)
    assert rows(win) == ["甲"]


def test_reopened_while_the_old_scan_is_stopping(app, window, monkeypatch):
    root, open_window = window
    _result(root, "a", "甲", 1)
    win = open_window()
    check = history._HistoryScanThread._check
    monkeypatch.setattr(history._HistoryScanThread, "_check", lambda self, item: time.sleep(0.4) or check(self, item))
    monkeypatch.setattr(history._HistoryScanThread, "wait", lambda self, ms=0: False)  # 磁盘卡住，三秒内停不下来
    _result(root, "b", "乙", 1)
    win.load_results()
    win.close()
    assert not win.isVisible() and win._closing_after_scan
    win.show()
    win.load_results()
    time.sleep(0.6)
    settle(app, win)
    for _ in range(20):
        app.processEvents()
        time.sleep(0.02)
    settle(app, win)
    assert win.isVisible() and sorted(rows(win)) == ["乙", "甲"]
