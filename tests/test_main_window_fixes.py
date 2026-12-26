"""系统日志面板、行情字段勾选、运行收尾、设置保存（用真实控件，不启动整个主窗口）。"""
import os
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONHASHSEED", "0")

import pytest
from PyQt5.QtCore import QSettings
from PyQt5.QtWidgets import QApplication, QCheckBox, QGridLayout, QMessageBox, QTextEdit, QWidget

from GUIkhQuant import KhQuantGUI

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "TRADE")


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


class LogPanel:
    """只带日志相关成员的主窗口替身；方法都是主窗口的原方法。"""
    for _name in ("_log_message", "_log_level_shown", "_remember_delayed_log", "_insert_log_lines", "_queue_log_display",
                  "_flush_pending_log_display", "refresh_log_display", "display_delayed_logs"):
        if hasattr(KhQuantGUI, _name):
            locals()[_name] = getattr(KhQuantGUI, _name)
    del _name

    def log_message(self, message, level="INFO"):
        self._log_message(message, level)

    def __init__(self, limit=1000):
        self.log_text = QTextEdit()
        self.log_text.resize(400, 200)
        self.log_text.show()
        self.log_filters = {}
        for level in LEVELS:
            self.log_filters[level] = QCheckBox(level)
            self.log_filters[level].setChecked(True)
        self.max_log_lines, self.log_entries, self.delayed_logs = limit, [], []
        self._pending_log_lines, self._delayed_level_counts = [], {}
        self._log_flush_scheduled, self._log_display_interval_ms = False, 1
        self.delay_log_display = self.strategy_is_running = False
        self.progress = []
        self.update_progress_bar = self.progress.append

    def log_error(self, title, error=None, **_):
        raise AssertionError(f"{title}: {error}")

    def text(self):
        self._flush_pending_log_display()
        return self.log_text.toPlainText()


def test_line_limit_is_enforced_and_thousands_of_lines_stay_fast(app):
    panel = LogPanel(limit=300)
    started = time.perf_counter()
    for index in range(5000):
        panel.log_message(f"第{index}行", "INFO")
        if index % 100 == 0:
            panel._flush_pending_log_display()
    text = panel.text()
    assert time.perf_counter() - started < 10  # 以前全拼在一段里，5000 行要卡 25 秒以上
    assert panel.log_text.document().blockCount() == 300
    assert "第4999行" in text and "第4699行" not in text


def test_message_is_shown_literally(app):
    panel = LogPanel()
    panel.log_message("MA5<MA10，卖出 & <b>x</b>\n第二行", "INFO")
    assert "MA5<MA10，卖出 & <b>x</b>\n第二行" in panel.text()
    assert panel.log_text.document().blockCount() == 1


def test_errors_and_strategy_messages_are_not_swallowed(app):
    panel = LogPanel()
    panel.log_message("连接服务器失败", "ERROR")
    panel.strategy_is_running = True
    panel.log_message("策略版本 v2", "INFO")
    panel.log_message("建仓进度 50%", "INFO")
    panel.log_message("回测进度: 30.00%", "INFO")
    panel.log_message("findfont: Font family not found", "INFO")
    text = panel.text()
    assert "连接服务器失败" in text and "策略版本 v2" in text and "建仓进度 50%" in text
    assert "回测进度" not in text and "findfont" not in text
    assert panel.progress == [30]


def test_level_filter_rebuilds_the_panel(app):
    panel = LogPanel()
    panel.log_message("普通", "INFO")
    panel.log_message("注意", "WARNING")
    panel.text()
    panel.log_filters["INFO"].setChecked(False)
    panel.refresh_log_display()
    assert "普通" not in panel.text() and "注意" in panel.text()
    panel.log_filters["INFO"].setChecked(True)
    panel.refresh_log_display()
    assert "普通" in panel.text()


def test_reading_older_lines_is_not_interrupted(app):
    panel = LogPanel()
    for index in range(200):
        panel.log_message(f"第{index}行", "INFO")
    panel.text()
    bar = panel.log_text.verticalScrollBar()
    assert bar.value() == bar.maximum()
    bar.setValue(10)
    panel.log_message("新的一行", "INFO")
    panel.text()
    assert bar.value() == 10


def test_delayed_logs_are_counted_in_full_but_capped(app):
    panel = LogPanel(limit=100)
    panel.delay_log_display = panel.strategy_is_running = True
    for index in range(3000):
        panel.log_message(f"第{index}行", "INFO")
    assert len(panel.delayed_logs) <= 1100 and panel.text() == ""
    panel.strategy_is_running = False
    panel.display_delayed_logs()
    text = panel.text()
    assert "第2999行" in text and panel.delayed_logs == [] and panel._delayed_level_counts == {}
    assert panel.log_text.document().blockCount() <= 102


# ───────────── 行情字段勾选 ─────────────

@pytest.fixture
def fields(app):
    holder = QWidget()
    return SimpleNamespace(fields_checkboxes={}, fields_grid=QGridLayout(holder), _holder=holder, config={"data": {"fields": ["open", "close", "volume"]}},
                           tick_fields={"lastPrice": "最新价", "open": "开盘价", "volume": "成交总量", "askPrice": "委卖价"},
                           kline_fields={"open": "开盘价", "close": "收盘价", "volume": "成交量"})


def _checked(window):
    return [name for name, box in window.fields_checkboxes.items() if box.isChecked()]


def test_switching_to_tick_checks_tick_fields(fields):
    KhQuantGUI.update_fields_list(fields, "1d")
    KhQuantGUI.update_fields_list(fields, "tick")
    assert _checked(fields) == ["lastPrice", "open", "volume", "askPrice"]


def test_unchecked_field_survives_period_changes(fields):
    KhQuantGUI.update_fields_list(fields, "1d")
    fields.fields_checkboxes["close"].setChecked(False)
    for period in ("5m", "tick", "1m"):
        KhQuantGUI.update_fields_list(fields, period)
    assert _checked(fields) == ["open", "volume"]


# ───────────── 上一次运行的收尾 ─────────────

def test_pending_cleanup_runs_before_the_next_start():
    done = []
    KhQuantGUI._finish_previous_run(SimpleNamespace(_pending_run_finalize=lambda: done.append(1)))
    KhQuantGUI._finish_previous_run(SimpleNamespace(_pending_run_finalize=None))
    assert done == [1]


# ───────────── 设置保存 ─────────────

@pytest.fixture
def dialog(app, tmp_path, monkeypatch):
    """注册表换成临时 ini，settings.json 换到临时目录，不碰本机设置。"""
    import SettingsDialog as module
    import qt_settings_bridge
    import kh_settings as settings

    def fake_qsettings(*names, **_):
        name = "_".join(str(n) for n in names if isinstance(n, str)) or "default"
        return QSettings(str(tmp_path / f"{name}.ini"), QSettings.IniFormat)

    folder = tmp_path / ".khquant"
    for name, value in (("SETTINGS_DIR", folder), ("SETTINGS_FILE", folder / "settings.json")):
        monkeypatch.setattr(settings, name, str(value))
    monkeypatch.setattr(qt_settings_bridge, "QSettings", fake_qsettings)
    monkeypatch.setattr("PyQt5.QtCore.QSettings", fake_qsettings)
    shown = []
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: shown.append(a[2]) or QMessageBox.Ok)
    settings.save({"duckdb_data_path": str(tmp_path)})
    window = module.SettingsDialog()
    window.shown = shown
    return window


@pytest.mark.parametrize("edit,value,words", [
    ("participation_rate_edit", "300", "市场参与率"), ("risk_free_rate_edit", "nan", "无风险收益率"),
    ("perf_workers_edit", "x", "并行读取线程数"), ("max_log_lines_edit", "", "最大日志显示行数"),
    ("duckdb_path_edit", "", "DuckDB 数据路径"),
])
def test_one_bad_value_saves_nothing(dialog, edit, value, words):
    dialog.max_log_lines_edit.setText("5000")
    getattr(dialog, edit).setText(value)
    dialog.save_settings()
    assert len(dialog.shown) == 1 and words in dialog.shown[0]
    assert str(dialog.settings.value("max_log_lines", 1000)) == "1000"


def test_good_values_are_saved(dialog):
    dialog.max_log_lines_edit.setText("5000")
    dialog.participation_rate_edit.setText("25")
    dialog.perf_batch_size_edit.setText("200")
    dialog.save_settings()
    assert int(dialog.settings.value("max_log_lines")) == 5000
    assert float(dialog.settings.value("participation_rate")) == 0.25
    assert str(dialog.settings.value("performance_duckdb_load_batch_size")) == "200"


def test_failed_settings_file_write_is_reported(dialog, monkeypatch):
    import kh_settings as settings

    def fail(*_args, **_kwargs):
        raise OSError("磁盘已满")

    monkeypatch.setattr(settings, "set_value", fail)
    dialog.save_settings()
    assert len(dialog.shown) == 1 and "磁盘已满" in dialog.shown[0]


# ───────────── 股票池勾选、导入，配置打不开时回退 ─────────────

@pytest.fixture
def stock_window(app, tmp_path, monkeypatch):
    from types import MethodType
    from PyQt5.QtWidgets import QTableWidget
    pool_file = tmp_path / "hs300.csv"
    pool_file.write_text("000001.SZ,平安银行\n000002.SZ,万科Ａ\n600000.SH,浦发银行\n", encoding="utf-8")
    box = QCheckBox("沪深300")
    window = SimpleNamespace(stock_list=QTableWidget(0, 2), pool_checkboxes={"hs300": box}, deleted_stocks=set(), status=[],
                             _get_pool_file=lambda code: "hs300.csv", get_data_path=lambda name: str(tmp_path / name),
                             _load_all_stock_entries=lambda: [("000001.SZ", "平安银行"), ("830799.BJ", "艾融软件")])
    window.update_status = window.status.append
    for name in ("_read_stock_rows_from_file", "_get_stock_table_codes", "_append_stock_list_rows", "_set_stock_list_rows",
                 "_is_csv_header_row", "on_pool_changed", "clear_stock_list", "import_stocks", "_resolve_stock_input"):
        member = KhQuantGUI.__dict__.get(name)
        if member is not None:
            setattr(window, name, getattr(KhQuantGUI, name) if isinstance(member, (staticmethod, classmethod)) else MethodType(member, window))
    for name in dir(KhQuantGUI):  # 读 CSV 用到的表头常量
        if name.startswith("CSV_"):
            setattr(window, name, getattr(KhQuantGUI, name))
    box.stateChanged.connect(lambda state: window.on_pool_changed("hs300", state))
    window.pool = box
    window.codes = lambda: [window.stock_list.item(row, 0).text() for row in range(window.stock_list.rowCount())]
    return window


def test_unchecking_a_pool_keeps_own_stocks(stock_window):
    stock_window._append_stock_list_rows([("830799.BJ", "艾融软件"), ("000001.SZ", "平安银行")])
    stock_window.pool.setChecked(True)
    assert len(stock_window.codes()) == 4
    stock_window.pool.setChecked(False)
    assert stock_window.codes() == ["830799.BJ", "000001.SZ"]


def test_clearing_the_list_forgets_deleted_stocks(stock_window):
    stock_window.deleted_stocks = {"000002.SZ"}
    stock_window.clear_stock_list()
    stock_window.pool.setChecked(True)
    assert "000002.SZ" in stock_window.codes()


def test_import_reads_gbk_files_with_mixed_codes(stock_window, tmp_path, monkeypatch):
    source = tmp_path / "gbk.csv"
    source.write_bytes("代码,名称\nsh.600000,浦发银行\n830799,艾融软件\n".encode("gbk"))
    monkeypatch.setattr("GUIkhQuant.QFileDialog.getOpenFileName", lambda *a, **k: (str(source), ""))
    monkeypatch.setattr("GUIkhQuant.get_stock_pool_write_dir", lambda create=True: str(tmp_path))
    stock_window.import_stocks()
    assert stock_window.codes() == ["600000.SH", "830799.BJ"]


@pytest.mark.parametrize("content", ["{坏的", "[1, 2]", '{"data": {"stock_list": ["x"]}}'])
def test_unreadable_config_leaves_window_and_file_unchanged(tmp_path, content):
    path = tmp_path / "bad.kh"
    path.write_text(content, encoding="utf-8")
    old = {"data": {"stock_list": ["000001.SZ"]}}
    window = SimpleNamespace(config=old, current_config_file="old.kh", drawn=[])

    def draw():
        if window.config is not old:
            raise RuntimeError("填界面时出错")
        window.drawn.append(window.config)

    window.update_ui_from_config = draw
    with pytest.raises((ValueError, RuntimeError)):
        KhQuantGUI._apply_config_file(window, str(path))
    assert window.config is old and window.current_config_file == "old.kh"
