# coding: utf-8
"""数据管理器里的 tdx 导入入口：工具栏按钮、写库前释放连接、结束后恢复只读浏览、运行中阻止关闭。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QAction, QApplication

APP = QApplication.instance() or QApplication([])


def _viewer(tmp_path):
    from duckdb_storage.viewer import DuckDBViewer

    return DuckDBViewer(str(tmp_path), read_only=True)


def test_toolbar_has_tdx_entry_after_tushare(tmp_path):
    viewer = _viewer(tmp_path)
    try:
        texts = [a.text() for a in viewer.findChildren(QAction) if a.text()]
        assert "tdx数据导入" in texts
        assert texts.index("Tushare导入") < texts.index("tdx数据导入")
        assert viewer.tdx_import_dialog is None
    finally:
        viewer.close()


def test_prepare_releases_connection_and_finish_restores_read_only(tmp_path, monkeypatch):
    viewer = _viewer(tmp_path)
    try:
        closed = []
        monkeypatch.setattr(viewer, "_close_current_manager", lambda skip_checkpoint=False: closed.append(True))
        opened = []
        monkeypatch.setattr(viewer, "_open_manager", lambda path, read_only: opened.append(read_only))
        monkeypatch.setattr(viewer, "refresh_stock_list", lambda *a, **k: None)
        assert viewer._prepare_tdx_import(str(tmp_path)) is True
        assert closed and not viewer.centralWidget().isEnabled()
        viewer._finish_tdx_import(str(tmp_path))
        assert viewer.centralWidget().isEnabled() and opened == [True]
    finally:
        viewer.close()


def test_other_import_blocks_tdx_start(tmp_path, monkeypatch):
    from PyQt5.QtWidgets import QMessageBox

    viewer = _viewer(tmp_path)
    try:
        warned = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
        viewer.baostock_import_dialog = object()
        assert viewer._prepare_tdx_import(str(tmp_path)) is False
        assert warned and "BaoStock" in warned[0]
        viewer.baostock_import_dialog = None
    finally:
        viewer.close()
