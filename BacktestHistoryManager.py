# -*- coding: utf-8 -*-
"""
回测历史结果管理模块
功能：
1. 列出所有历史回测结果
2. 查看回测结果详情
3. 删除指定回测结果
4. 批量删除回测结果
5. 回测结果对比分析
6. 导出回测结果
"""

import os
import re
import sys
import shutil
import json
import copy
import pandas as pd
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple
from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QTableWidget,
    QTableWidgetItem, QPushButton, QLabel, QMessageBox, QHeaderView,
    QCheckBox, QLineEdit, QComboBox, QDateEdit, QGroupBox, QSplitter,
    QTextEdit, QProgressBar, QFileDialog, QTabWidget, QFrame, QDialog,
    QStyledItemDelegate, QApplication
)
from PyQt5.QtCore import Qt, QDate, pyqtSignal, QThread, pyqtSlot, QTimer, QRect, QEvent
from PyQt5.QtGui import QFont, QIcon, QColor, QPainter
import csv
import json
import logging
from khPathUtils import get_backtest_results_dir, get_backtest_results_dirs
from khUiScale import DARK_SCROLLBAR_QSS
from khUiScale import NumberItem


_HISTORY_CACHE_VERSION = 2  # 2: 策略名称改为取 config.csv 里的策略文件名
_HISTORY_CACHE_FILES = ("config.csv", "summary.csv", "daily_stats.csv", "trades.csv")


def _history_cache_path() -> str:
    """返回历史索引缓存路径，确保源码版和安装版都不会写入程序目录。"""
    from kh_app_identity import local_appdata_dir

    return os.path.join(local_appdata_dir("cache"), "backtest_history_index.json")


def find_run_config_kh_files(result_path: str, strategy_file: str = "") -> List[str]:
    """按优先级返回结果目录中可用于还原的 .kh 配置文件。

    khFrame 把本次运行的完整配置备份为 full_<运行配置文件名>（GUI 为
    full_temp_running_config.kh，自动重试/CLI 为 full__tmp_*.kh 等），
    因此优先 glob full_*.kh（多个取修改时间最新的）；再回退到旧的固定文件名
    和策略同名 .kh（策略目录副本，不一定是本次真实运行配置）。
    """
    import glob

    candidates: List[str] = []
    full_files = [
        path for path in glob.glob(os.path.join(result_path, "full_*.kh"))
        if os.path.isfile(path)
    ]
    full_files.sort(key=lambda path: (os.path.getmtime(path), path), reverse=True)
    candidates.extend(full_files)

    legacy_names = ["full_temp_running_config.kh"]
    if strategy_file:
        # 结果可能在另一个系统上生成，Windows/POSIX 两种分隔符都要认
        base_name = re.split(r'[\\/]', str(strategy_file))[-1]
        stem = os.path.splitext(base_name)[0]
        if stem:
            legacy_names.append(f"{stem}.kh")
    for name in legacy_names:
        path = os.path.join(result_path, name)
        if os.path.isfile(path) and path not in candidates:
            candidates.append(path)
    return candidates


class _ActionButtonDelegate(QStyledItemDelegate):
    """操作列的"报告/还原/删除"按钮直接由delegate绘制，不创建真实控件。

    之前用setCellWidget逐行创建按钮：QTableWidget每次几何更新都会遍历
    全部单元格控件（O(总行数)），数千行时加载、滚动、重绘全部严重卡顿。
    delegate只绘制可见行，开销与总行数无关。
    """
    action_clicked = pyqtSignal(int, str)  # (表格行号, 动作key)

    _BUTTONS = [
        ("报告", "report", "#0078d4"),
        ("还原", "restore", "#0078d4"),
        ("删除", "delete", "#d13438"),
    ]
    _BTN_W, _BTN_H, _GAP = 50, 25, 8

    def _button_rects(self, cell_rect):
        n = len(self._BUTTONS)
        total_w = n * self._BTN_W + (n - 1) * self._GAP
        x = cell_rect.x() + max((cell_rect.width() - total_w) // 2, 2)
        y = cell_rect.y() + max((cell_rect.height() - self._BTN_H) // 2, 0)
        return [QRect(x + i * (self._BTN_W + self._GAP), y, self._BTN_W, self._BTN_H)
                for i in range(n)]

    def paint(self, painter, option, index):
        super().paint(painter, option, index)  # 先画默认背景（选中高亮等）
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        for rect, (label, _key, color) in zip(self._button_rects(option.rect), self._BUTTONS):
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(rect, 3, 3)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(rect, Qt.AlignCenter, label)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            for rect, (_label, key, _color) in zip(self._button_rects(option.rect), self._BUTTONS):
                if rect.contains(event.pos()):
                    self.action_clicked.emit(index.row(), key)
                    return True
        return super().editorEvent(event, model, option, index)


class _HistoryScanThread(QThread):
    """后台扫描线程：解析所有回测结果目录。

    目录可能上万个，又常在机械硬盘上（没读过的每秒只能读几十个），所以：缓存里有的先交给界面显示；
    目录修改时间没变的不再逐个文件核对；其余从最新的开始读；中途关窗口也把读过的存进缓存。
    线程内只做文件IO和纯计算，不触碰任何Qt控件。
    """
    progress = pyqtSignal(int)        # 已处理的目录数
    partial = pyqtSignal(object)      # 还没扫完时先显示的结果
    finished_scan = pyqtSignal(object)  # 解析结果和统计
    error = pyqtSignal(str)
    WORKERS, CHUNK = 8, 64  # 机械硬盘上 8 线程约快一倍，再多没有用；每批之间检查是否要停
    SETTLED_SECONDS = 86400  # 不完整的结果可能还在写，放过一天的才不再核对

    def __init__(self, manager, result_dirs):
        super().__init__(manager)
        self._manager = manager
        self._result_dirs = result_dirs  # [(目录名, 路径, 目录修改时间 ns)]，新的在前

    @staticmethod
    def _sorted(results) -> List[Dict]:
        """按创建时间排序（最新的在前）"""
        return sorted(results.values(), key=lambda x: x.get('create_time', ''), reverse=True)

    def _check(self, item):
        """核对一个目录，返回（键, 缓存条目或 None, 是否沿用缓存）。"""
        key, dir_name, path, dir_mtime, old = item
        if not os.path.isdir(path):
            return key, None, False
        fingerprint = self._manager.result_fingerprint(path)
        hit = bool(old) and old.get("fingerprint") == fingerprint
        result = old["result"] if hit else self._manager.parse_result_directory(path, dir_name)
        entry = {"fingerprint": fingerprint, "dir_mtime": dir_mtime, "result": result} if result else None
        return key, entry, hit

    def run(self):
        try:
            cached = self._manager._load_history_cache()
            data, fresh, todo, hits = {}, {}, [], 0
            settled = (time.time() - self.SETTLED_SECONDS) * 1e9
            for dir_name, path, dir_mtime in self._result_dirs:
                key = os.path.normcase(os.path.abspath(path))
                old = cached.get(key)
                old = old if isinstance(old, dict) and isinstance(old.get("result"), dict) else None
                if old:
                    data[key] = old["result"]  # 先显示上次的，随后核对
                if old and old.get("dir_mtime") == dir_mtime and (old["result"].get("is_valid") or dir_mtime < settled):
                    fresh[key] = old
                    hits += 1
                else:
                    todo.append((key, dir_name, path, dir_mtime, old))
            if data and todo:
                self.partial.emit(self._sorted(data))
            done, shown_at, gap = hits, time.monotonic(), 1.0
            with ThreadPoolExecutor(self.WORKERS) as pool:
                for start in range(0, len(todo), self.CHUNK):
                    if self.isInterruptionRequested():
                        known = {key: old for key, _name, _path, _mtime, old in todo if old}
                        self._manager._save_history_cache({**known, **fresh})
                        return
                    self.progress.emit(done)
                    for key, entry, hit in pool.map(self._check, todo[start:start + self.CHUNK]):
                        data.pop(key, None)
                        if entry:
                            data[key], fresh[key] = entry["result"], entry
                        hits += hit
                        done += 1
                    if time.monotonic() - shown_at > gap:  # 间隔逐次拉长：重填表格会打断正在看的人
                        self.partial.emit(self._sorted(data))
                        shown_at, gap = time.monotonic(), gap * 5
            self.progress.emit(done)
            if todo or len(fresh) != len(cached):
                self._manager._save_history_cache(fresh)
            self.finished_scan.emit({"data": self._sorted(data), "cache_hits": hits, "scanned": len(self._result_dirs)})
        except Exception as e:
            logging.error(f"扫描回测结果目录线程出错: {e}", exc_info=True)
            self.error.emit(str(e))


class BacktestHistoryManager(QMainWindow):
    """回测历史结果管理器"""
    
    # 信号定义已移除，因为详情面板功能已被移除
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.parent = parent
        self.backtest_results_dir = get_backtest_results_dir(create=False)
        self.backtest_results_dirs = get_backtest_results_dirs(include_legacy=True, include_missing=False)
        self.results_data = []  # 存储回测结果数据
        self._all_results_data = []
        self._scan_thread = None  # 后台扫描线程
        self._closing_after_scan = False
        self._deleted_paths = set()  # 本次载入之后删掉的，扫描线程可能还会报上来

        self.init_ui()
        self.load_results()
        self.apply_dark_theme()

    def closeEvent(self, event):
        """关闭窗口前停止后台扫描线程，避免线程向已销毁的窗口发信号"""
        self._fill_generation = getattr(self, '_fill_generation', 0) + 1
        try:
            if self._scan_thread is not None and self._scan_thread.isRunning():
                self._scan_thread.requestInterruption()
                if not self._scan_thread.wait(3000):
                    # 文件系统偶发阻塞时不能销毁仍在运行的QThread。先隐藏窗口，
                    # 待线程自然退出后再完成关闭。
                    if not self._closing_after_scan:
                        self._closing_after_scan = True
                        self.hide()
                        self._scan_thread.finished.connect(self._close_after_scan)
                    event.ignore()
                    return
        except Exception as e:
            logging.warning(f"停止扫描线程时出错: {e}")
        self._closing_after_scan = True  # 线程停下前报的最后一批可能这时才送到，不再往关掉的窗口里填
        try:
            self.results_table.setRowCount(0)
            self.results_data.clear()
            self._all_results_data.clear()
        except Exception:
            pass
        event.accept()

    def _close_after_scan(self):
        if self._closing_after_scan:  # 等线程停下的这几秒里又被打开过就不关了
            self.close()

    def init_ui(self):
        """初始化用户界面"""
        # 设置窗口标题栏颜色（仅适用于Windows）
        try:
            from ctypes import windll, c_int, byref, sizeof, create_string_buffer, create_unicode_buffer, Structure, POINTER
            from ctypes.wintypes import DWORD, HWND, BOOL

            # 定义必要的Windows API常量和结构
            DWMWA_USE_IMMERSIVE_DARK_MODE = 20
            DWMWA_CAPTION_COLOR = 35  # 标题栏颜色

            # 启用深色模式
            windll.dwmapi.DwmSetWindowAttribute(
                int(self.winId()),
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                byref(c_int(2)),  # 2 means true
                sizeof(c_int)
            )

            # 设置标题栏颜色
            caption_color = DWORD(0x2b2b2b)  # 使用与主界面相同的颜色
            windll.dwmapi.DwmSetWindowAttribute(
                int(self.winId()),
                DWMWA_CAPTION_COLOR,
                byref(caption_color),
                sizeof(caption_color)
            )

        except Exception as e:
            logging.warning(f"设置标题栏深色模式失败: {str(e)}")
        
        self.setWindowTitle("回测历史结果管理器")
        # 根据表格列的实际宽度设置窗口宽度
        # 选择列80px + 操作列320px + 9个数据列(每列约120px) = 80+320+1080 = 1480px
        # 加上边距和滚动条等，设置为1620px
        self.setGeometry(100, 100, 1620, 800)
        
        # 设置窗口图标
        self.load_icon()
        
        # 创建中央窗口部件
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        
        # 创建主布局
        main_layout = QVBoxLayout(central_widget)
        
        # 创建工具栏
        self.create_toolbar(main_layout)
        
        # 创建结果列表
        self.create_results_panel(main_layout)
        
        # 创建状态栏
        self.create_status_bar()
        
    def load_icon(self):
        """加载窗口图标"""
        icon_paths = [
            os.path.join("icons", "stock_icon.ico"),
            os.path.join("icons", "stock_icon.png"),
            "stock_icon.ico",
            "stock_icon.png"
        ]
        
        for icon_path in icon_paths:
            if os.path.exists(icon_path):
                self.setWindowIcon(QIcon(icon_path))
                break
                
    def create_toolbar(self, parent_layout):
        """创建工具栏"""
        toolbar_frame = QFrame()
        toolbar_layout = QHBoxLayout(toolbar_frame)
        
        # 刷新按钮
        self.refresh_btn = QPushButton("刷新列表")
        self.refresh_btn.clicked.connect(self.load_results)
        toolbar_layout.addWidget(self.refresh_btn)
        
        # 删除选中按钮
        self.delete_selected_btn = QPushButton("删除选中")
        self.delete_selected_btn.clicked.connect(self.delete_selected_results)
        toolbar_layout.addWidget(self.delete_selected_btn)
        
        # 导出按钮和对比分析按钮已移除
        
        # 搜索框
        toolbar_layout.addWidget(QLabel("搜索:"))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("输入策略名称或日期范围...")
        self.search_edit.textChanged.connect(self._apply_filters)
        toolbar_layout.addWidget(self.search_edit)
        
        # 筛选下拉框
        toolbar_layout.addWidget(QLabel("筛选:"))
        self.filter_combo = QComboBox()
        for text, days in (("全部", 0), ("最近7天", 7), ("最近30天", 30), ("最近90天", 90)):
            self.filter_combo.addItem(text, days)
        self.filter_combo.currentIndexChanged.connect(self._apply_filters)
        toolbar_layout.addWidget(self.filter_combo)

        self.show_invalid_checkbox = QCheckBox("显示不完整结果")
        self.show_invalid_checkbox.setToolTip(
            "默认隐藏缺少配置或回测统计的中断/损坏结果；勾选后可查看并删除"
        )
        self.show_invalid_checkbox.toggled.connect(self._apply_result_visibility)
        toolbar_layout.addWidget(self.show_invalid_checkbox)
        
        toolbar_layout.addStretch()
        parent_layout.addWidget(toolbar_frame)
        
    def create_results_panel(self, parent):
        """创建结果列表面板"""
        results_widget = QWidget()
        results_layout = QVBoxLayout(results_widget)
        
        # 创建表格
        self.results_table = QTableWidget()
        self.setup_results_table()
        results_layout.addWidget(self.results_table)
        
        parent.addWidget(results_widget)
        
    def setup_results_table(self):
        """设置结果表格"""
        headers = [
            "选择", "策略名称", "开始日期", "结束日期", "初始资金", 
            "最终资产", "总收益率", "年化收益率", "最大回撤", 
            "创建时间", "操作"
        ]
        
        self.results_table.setColumnCount(len(headers))
        self.results_table.setHorizontalHeaderLabels(headers)

        # 操作列用delegate绘制按钮（见_ActionButtonDelegate注释）
        self._action_delegate = _ActionButtonDelegate(self.results_table)
        self._action_delegate.action_clicked.connect(self._on_action_clicked)
        self.results_table.setItemDelegateForColumn(10, self._action_delegate)
        
        # 设置表格属性
        self.results_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.results_table.setAlternatingRowColors(True)
        self.results_table.setWordWrap(False)  # 折行时长名字会整个掉到看不见的第二行，只剩省略号
        self.results_table.setSortingEnabled(True)
        
        # 设置列宽随窗口缩放
        header = self.results_table.horizontalHeader()
        
        header.setSectionResizeMode(0, QHeaderView.Fixed)  # 选择
        header.setSectionResizeMode(10, QHeaderView.Fixed)  # 操作
        self.results_table.setColumnWidth(0, 60)
        self.results_table.setColumnWidth(10, 190)
        # 策略名称占满剩余宽度，其余列填完后按内容调一次。不能用ResizeToContents——该模式下每次setItem都会
        # 触发全表列宽扫描，数千行时填充耗时从0.1秒级恶化到20秒级（O(N²)）
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setResizeContentsPrecision(200)

        # 移除详情面板相关的信号连接
    def create_status_bar(self):
        """创建状态栏"""
        self.status_label = QLabel("就绪")
        self.statusBar().addWidget(self.status_label)
        
        # 进度条
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.statusBar().addPermanentWidget(self.progress_bar)
        
    def load_results(self):
        """加载回测结果（目录解析放后台线程，避免冻结主界面和本窗口）"""
        # 正在加载时忽略重复请求（例如打开窗口后立刻点刷新）
        if self._scan_thread is not None and self._scan_thread.isRunning():
            if self._closing_after_scan:  # 上次关窗口时叫停的扫描还没停下，停下后重新载入
                self._closing_after_scan = False
                self._scan_thread.finished.connect(self.load_results)
            return

        self._closing_after_scan = False
        self.status_label.setText("正在加载回测结果...")
        self.refresh_btn.setEnabled(False)
        self.progress_bar.setVisible(True)

        try:
            self.backtest_results_dir = get_backtest_results_dir(create=False)
            self.backtest_results_dirs = get_backtest_results_dirs(include_legacy=True, include_missing=False)

            if not self.backtest_results_dirs:
                self.status_label.setText("回测结果目录不存在")
                self.progress_bar.setVisible(False)
                self.refresh_btn.setEnabled(True)
                return

            # 列出所有回测结果目录，新的在前（只列目录，开销小，留在主线程）
            result_dirs = []
            seen_paths = set()
            for base_dir in self.backtest_results_dirs:
                try:
                    with os.scandir(base_dir) as entries:
                        for entry in entries:
                            key = os.path.normcase(os.path.abspath(entry.path))
                            if key in seen_paths or not entry.is_dir():
                                continue
                            seen_paths.add(key)
                            result_dirs.append((entry.name, entry.path, entry.stat().st_mtime_ns))
                except OSError as e:
                    logging.warning(f"读取回测结果目录失败 {base_dir}: {e}")
            result_dirs.sort(key=lambda item: item[2], reverse=True)

            self.progress_bar.setMaximum(max(len(result_dirs), 1))
            self.progress_bar.setValue(0)
            self._deleted_paths = set()

            # 解析交给后台线程，完成后回调 _on_scan_finished 更新表格
            self._scan_thread = _HistoryScanThread(self, result_dirs)
            self._scan_thread.progress.connect(self._on_scan_progress)
            self._scan_thread.partial.connect(self._on_scan_partial)
            self._scan_thread.finished_scan.connect(self._on_scan_finished)
            self._scan_thread.error.connect(self._on_scan_error)
            self._scan_thread.finished.connect(self._on_scan_thread_finished)
            self._scan_thread.start()

        except Exception as e:
            self.status_label.setText(f"加载失败: {str(e)}")
            QMessageBox.critical(self, "错误", f"加载回测结果时出错:\n{str(e)}")
            self.progress_bar.setVisible(False)
            self.refresh_btn.setEnabled(True)

    def _on_scan_progress(self, done):
        self.progress_bar.setValue(done)

    def _set_results(self, data) -> List[Dict]:
        """换上新的一批结果；扫描期间删掉的不再放回来。"""
        self._all_results_data = [item for item in data if item.get("path") not in self._deleted_paths]
        self._apply_result_visibility()
        return self._all_results_data

    def _on_scan_partial(self, data):
        if self._closing_after_scan:
            return
        shown = self._set_results(data)
        self.status_label.setText(f"已显示 {sum(item.get('is_valid', True) for item in shown)} 个结果，其余正在读取…")

    def _on_scan_finished(self, payload):
        """后台扫描完成，在主线程更新表格"""
        if self._closing_after_scan:
            return
        data = self._set_results((payload or {}).get("data") or [])
        invalid_count = sum(not item.get("is_valid", True) for item in data)
        cache_hits = int((payload or {}).get("cache_hits", 0) or 0)
        dir_count = len(self.backtest_results_dirs)
        self.show_invalid_checkbox.setText(f"显示不完整结果（{invalid_count}）")
        self.status_label.setText(
            f"已加载 {len(data) - invalid_count} 个有效结果，隔离 {invalid_count} 个不完整结果"
            f"（缓存命中 {cache_hits}，扫描 {dir_count} 个目录）"
        )
        self.progress_bar.setVisible(False)
        self.refresh_btn.setEnabled(True)

    def _on_scan_thread_finished(self):
        thread = self.sender()
        if thread is self._scan_thread:
            self._scan_thread = None
        if thread is not None:
            thread.deleteLater()

    def _on_scan_error(self, msg):
        self.status_label.setText(f"加载失败: {msg}")
        QMessageBox.critical(self, "错误", f"加载回测结果时出错:\n{msg}")
        self.progress_bar.setVisible(False)
        self.refresh_btn.setEnabled(True)

    def _apply_result_visibility(self, *_args):
        """默认只展示完整结果；需要清理旧垃圾记录时可显式展开。勾选和滚动位置保持不变。"""
        checked = {self.results_data[i].get("path") for i in self._checked_data_indices() if i < len(self.results_data)}
        show_invalid = bool(getattr(self, 'show_invalid_checkbox', None) and
                            self.show_invalid_checkbox.isChecked())
        self.results_data = [
            item for item in self._all_results_data
            if show_invalid or item.get("is_valid", True)
        ]
        self.update_results_table(checked)

    @staticmethod
    def result_fingerprint(result_path: str):
        """用关键结果文件的大小和纳秒修改时间判断目录是否变化。"""
        fingerprint = []
        for filename in _HISTORY_CACHE_FILES:
            path = os.path.join(result_path, filename)
            try:
                stat = os.stat(path)
                fingerprint.append([filename, int(stat.st_size), int(stat.st_mtime_ns)])
            except OSError:
                fingerprint.append([filename, -1, -1])
        return fingerprint

    @staticmethod
    def _load_history_cache() -> Dict:
        path = _history_cache_path()
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if payload.get("version") == _HISTORY_CACHE_VERSION:
                entries = payload.get("entries")
                if isinstance(entries, dict):
                    return entries
        except (OSError, ValueError, TypeError):
            pass
        return {}

    @staticmethod
    def _save_history_cache(entries: Dict) -> None:
        path = _history_cache_path()
        temp_path = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": _HISTORY_CACHE_VERSION, "entries": entries},
                    handle,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            os.replace(temp_path, path)
        except OSError as exc:
            logging.warning(f"保存回测历史索引缓存失败: {exc}")
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
            
    @staticmethod
    def _read_first_csv_row(path: str) -> Optional[Dict]:
        """读取单行CSV（config.csv/summary.csv）的首行数据为dict。

        这类文件只有一行数据，用标准库csv比pandas.read_csv快一个数量级——
        上千个结果目录场景下这是加载耗时的主要来源。
        """
        try:
            with open(path, 'r', encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    return row
        except Exception as e:
            logging.warning(f"读取 {path} 失败: {e}")
        return None

    @staticmethod
    def _to_float(value, default=0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _to_float_optional(value):
        if value is None or str(value).strip() == "":
            return None
        try:
            number = float(value)
            return number if pd.notna(number) else None
        except (TypeError, ValueError):
            return None

    def parse_result_directory(self, result_path: str, dir_name: str) -> Optional[Dict]:
        """解析回测结果目录"""
        try:
            config_file = os.path.join(result_path, "config.csv")
            daily_stats_file = os.path.join(result_path, "daily_stats.csv")
            trades_file = os.path.join(result_path, "trades.csv")

            # 从文件夹名中提取回测时间戳
            backtest_time = self.extract_backtest_time(dir_name)

            result_info = {
                'dir_name': dir_name,
                'path': result_path,
                'create_time': backtest_time if backtest_time else datetime.fromtimestamp(os.path.getctime(result_path)).strftime('%Y-%m-%d %H:%M:%S')
            }
            invalid_reasons = []

            # 解析配置信息
            config = None
            if os.path.exists(config_file):
                config = self._read_first_csv_row(config_file)
                if config:
                    result_info.update({
                        'strategy_name': self.strategy_display_name(config, dir_name),
                        'start_date': config.get('start_time') or '',
                        'end_date': config.get('end_time') or '',
                        'init_capital': self._to_float(config.get('init_capital')),
                        'benchmark': config.get('benchmark') or '',
                        'runtime': config.get('total_runtime_formatted') or ''
                    })
            if not config:
                invalid_reasons.append("缺少有效 config.csv")
            elif not result_info.get('start_date') or not result_info.get('end_date'):
                invalid_reasons.append("缺少回测起止日期")

            # 尝试读取汇总数据
            summary_file = os.path.join(result_path, "summary.csv")
            summary_valid = False
            if os.path.exists(summary_file):
                summary = self._read_first_csv_row(summary_file)
                if summary:
                    final_asset = self._to_float_optional(summary.get('final_capital'))
                    summary_valid = final_asset is not None
                    if summary_valid:
                        result_info.update({
                        'final_asset': final_asset,
                        'total_return': self._to_float(summary.get('total_return')),
                        'annual_return': self._to_float(summary.get('annual_return')),
                        'max_drawdown': self._to_float(summary.get('max_drawdown'))
                        })
            
            # 如果没有从 summary.csv 中获取到数据，再尝试从 daily_stats.csv 中计算（兼容旧版本）
            daily_stats_valid = False
            if not summary_valid and os.path.exists(daily_stats_file):
                try:
                    daily_stats_df = pd.read_csv(
                        daily_stats_file,
                        encoding='utf-8-sig',
                        usecols=lambda name: name in {'date', 'total_asset'},
                    )
                    if len(daily_stats_df) > 0 and {'date', 'total_asset'}.issubset(daily_stats_df.columns):
                        daily_stats_valid = True
                        final_asset = daily_stats_df['total_asset'].iloc[-1]
                        init_capital = result_info.get('init_capital', 1000000)
                        
                        # 修正总收益率计算
                        total_return = (final_asset - init_capital) / init_capital * 100
                        
                        # 每日统计本身就是实际回测交易日序列，直接数唯一日期即可。
                        # 这里不能再逐结果调用交易日历工具，否则加载数千条历史时
                        # 会产生海量INFO日志并重复解析日历。
                        trading_days = int(daily_stats_df['date'].dropna().astype(str).nunique())
                        if trading_days > 0:
                            annual_return = ((final_asset / init_capital) ** (250 / trading_days) - 1) * 100
                        else:
                            annual_return = 0
                        
                        # 修正最大回撤计算
                        max_drawdown = self.calculate_max_drawdown(
                            daily_stats_df['total_asset'],
                            init_capital=result_info.get('init_capital'),
                        )
                        
                        result_info.update({
                            'final_asset': final_asset,
                            'total_return': total_return,
                            'annual_return': annual_return,
                            'max_drawdown': max_drawdown
                        })
                except Exception as e:
                    logging.warning(f"从 {daily_stats_file} 计算指标失败: {str(e)}")

            if not summary_valid and not daily_stats_valid:
                invalid_reasons.append("缺少有效 summary.csv 或 daily_stats.csv")

            result_info['is_valid'] = not invalid_reasons
            result_info['invalid_reason'] = "；".join(invalid_reasons)
            
            return result_info
            
        except Exception as e:
            logging.error(f"解析回测结果目录 {result_path} 时出错: {str(e)}")
            return None
            
    def strategy_display_name(self, config: Optional[Dict], dir_name: str) -> str:
        """列表里显示的策略名称：优先取 config.csv 记录的策略文件名。

        结果目录名里的策略名是 md5 摘要（strategy_xxxxxxxx，为了避开中文路径），
        直接显示看不出是哪个策略；旧结果没有 strategy_file 时再退回目录名。
        """
        strategy_file = str((config or {}).get('strategy_file') or '').strip()
        if strategy_file:
            # 结果可能在另一个系统上生成，Windows/POSIX 两种分隔符都要认
            base_name = re.split(r'[\\/]', strategy_file)[-1]
            stem = os.path.splitext(base_name)[0].strip()
            if stem:
                return stem
        return self.extract_strategy_name(dir_name)

    def extract_strategy_name(self, dir_name: str) -> str:
        """从目录名提取策略名称"""
        # 目录名格式: 策略名_开始日期_结束日期_时间戳
        parts = dir_name.split('_')
        if len(parts) >= 5:  # 新格式: 策略名_开始日期_结束日期_日期_时间
            return '_'.join(parts[:-4])  # 去掉最后四个部分（日期和时间戳）
        elif len(parts) >= 3:  # 旧格式: 策略名_开始日期_结束日期
            return '_'.join(parts[:-2])  # 去掉最后两个部分（日期）
        return dir_name
        
    def extract_backtest_time(self, dir_name: str) -> str:
        """从目录名中提取回测时间戳"""
        # 目录名格式: 策略名_开始日期_结束日期_时间戳(YYYYMMDD_HHMMSS)
        parts = dir_name.split('_')
        if len(parts) >= 5:  # 策略名_开始日期_结束日期_日期_时间
            date_part = parts[-2]  # YYYYMMDD
            time_part = parts[-1]  # HHMMSS
            try:
                # 将时间戳转换为可读格式
                timestamp_str = f"{date_part}_{time_part}"
                timestamp = datetime.strptime(timestamp_str, "%Y%m%d_%H%M%S")
                return timestamp.strftime('%Y-%m-%d %H:%M:%S')
            except ValueError:
                pass
        return None
        
    def calculate_max_drawdown(self, asset_series, init_capital=None) -> float:
        """计算最大回撤

        init_capital 有效（>0）时作为起始峰值，首日即亏损也计入回撤；
        取不到初始资金时保持原行为（以首日资产为起始峰值）。
        """
        try:
            asset_series = pd.to_numeric(pd.Series(asset_series), errors='coerce')
            peak = asset_series.expanding().max()
            init_peak = self._to_float_optional(init_capital)
            if init_peak is not None and init_peak > 0:
                peak = peak.clip(lower=init_peak)
            drawdown = (asset_series - peak) / peak * 100
            return abs(drawdown.min())
        except:
            return 0.0
            
    def calculate_sharpe_ratio(self, daily_stats_df) -> float:
        """计算夏普比率"""
        try:
            if len(daily_stats_df) < 2:
                return 0.0
                
            # 计算每日收益率
            total_assets = daily_stats_df['total_asset'].values
            daily_returns = []
            
            for i in range(1, len(total_assets)):
                if total_assets[i-1] != 0:
                    daily_return = (total_assets[i] - total_assets[i-1]) / total_assets[i-1]
                    daily_returns.append(daily_return)
            
            if len(daily_returns) < 2:
                return 0.0
                
            daily_returns = pd.Series(daily_returns)
            
            # 计算年化夏普比率
            # 假设无风险利率为3%年化，转换为日收益率
            risk_free_rate_daily = 0.03 / 252
            
            excess_returns = daily_returns - risk_free_rate_daily
            
            if daily_returns.std() == 0:
                return 0.0
                
            sharpe_ratio = (excess_returns.mean() / daily_returns.std()) * (252 ** 0.5)
            return sharpe_ratio
            
        except Exception as e:
            return 0.0
            
    # 每批填充的行数：分批并在批间让出事件循环，保持界面响应
    _TABLE_FILL_BATCH = 500

    def update_results_table(self, checked=()):
        """更新结果表格（分批填充；全部使用item而非单元格控件，
        setCellWidget在数千行时会让表格的每次几何更新都退化为O(总行数)）"""
        table = self.results_table
        # 代数标记：新一轮填充开始后，旧一轮未完成的批次直接作废
        self._fill_generation = getattr(self, '_fill_generation', 0) + 1

        # 填充期间禁用排序：排序开启时每次setItem都会触发重排
        # 上一轮还没填完就开始这一轮时，排序正关着，沿用上一轮记下的
        self._sorting_was_enabled = table.isSortingEnabled() or getattr(self, '_sorting_was_enabled', False)
        table.setSortingEnabled(False)
        table.setRowCount(len(self.results_data))

        self._fill_table_batch(0, self._fill_generation, checked)

    def _fill_table_batch(self, start_row, generation, checked=()):
        """填充[start_row, start_row+批大小)的行，剩余部分排队到下一个事件循环"""
        if generation != getattr(self, '_fill_generation', 0):
            return  # 已有新一轮填充，本轮作废

        table = self.results_table
        end_row = min(start_row + self._TABLE_FILL_BATCH, len(self.results_data))

        table.setUpdatesEnabled(False)
        try:
            for row in range(start_row, end_row):
                result = self.results_data[row]
                # 选择框：用可勾选item代替QCheckBox控件
                check_item = QTableWidgetItem()
                check_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                check_item.setCheckState(Qt.Checked if result.get('path') in checked else Qt.Unchecked)
                table.setItem(row, 0, check_item)

                # 填充数据
                is_valid = result.get('is_valid', True)
                strategy_name = result.get('strategy_name', '')
                if not is_valid:
                    strategy_name = f"⚠ 不完整 · {strategy_name or result.get('dir_name', '')}"
                items = [strategy_name, result.get('start_date', ''), result.get('end_date', '')]
                for key, form in (('init_capital', '{:,.0f}'), ('final_asset', '{:,.0f}'), ('total_return', '{:.2f}%'),
                                  ('annual_return', '{:.2f}%'), ('max_drawdown', '{:.2f}%')):
                    value = result.get(key, 0) if is_valid or key == 'init_capital' else None
                    items.append(NumberItem("--" if value is None else form.format(value), value))
                items.append(result.get('create_time', ''))

                for col, item in enumerate(items, 1):
                    cell = item if isinstance(item, QTableWidgetItem) else QTableWidgetItem(str(item))
                    if col == 1:
                        # 策略名称item携带results_data索引：排序后行号会变，
                        # 操作按钮/批量删除必须通过该索引找到正确的数据
                        cell.setData(Qt.UserRole, row)
                    if not is_valid:
                        cell.setToolTip(result.get('invalid_reason', '结果文件不完整'))
                        cell.setForeground(QColor('#ffb74d'))
                    table.setItem(row, col, cell)
        finally:
            table.setUpdatesEnabled(True)

        if end_row < len(self.results_data):
            QTimer.singleShot(0, lambda: self._fill_table_batch(end_row, generation, checked))
        else:
            self._apply_filters()
            table.setSortingEnabled(self._sorting_was_enabled)
            for col in range(2, 10):
                table.resizeColumnToContents(col)
            # 窗口再窄也给策略名称留 240 像素，否则一屏省略号
            others = sum(table.columnWidth(col) for col in range(11) if col != 1) + table.verticalHeader().width()
            screen = QApplication.primaryScreen().availableGeometry().width()
            self.setMinimumWidth(min(others + 300, screen - 40))

    def _data_index_for_row(self, row) -> int:
        """表格行号 -> results_data索引（排序后行号与数据顺序不再一致）"""
        item = self.results_table.item(row, 1)
        if item is not None:
            idx = item.data(Qt.UserRole)
            if idx is not None:
                return int(idx)
        return row

    def _on_action_clicked(self, row, action):
        """操作列按钮点击分发"""
        data_index = self._data_index_for_row(row)
        if action == "report":
            self.show_backtest_report(data_index)
        elif action == "restore":
            self.restore_to_main(data_index)
        elif action == "delete":
            self.delete_result(data_index)
            
    def _apply_filters(self, *_args):
        """按搜索文字和时间范围显示或隐藏行，两个条件同时起作用；重填表格后也要重做，隐藏是按行号记的。"""
        search_text = self.search_edit.text().strip().lower()
        days = self.filter_combo.currentData()
        cutoff = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S') if days else ""
        table = self.results_table
        table.setUpdatesEnabled(False)
        try:
            for row in range(table.rowCount()):
                cells = [table.item(row, col) for col in (1, 2, 3, 9)]
                if None in cells:
                    continue  # 还没填到这一行
                name, start, end, created = (cell.text() for cell in cells)
                show = (not search_text or any(search_text in text.lower() for text in (name, start, end))) and created >= cutoff
                if table.isRowHidden(row) == show:
                    table.setRowHidden(row, not show)
        finally:
            table.setUpdatesEnabled(True)

    def _delete(self, results) -> None:
        """删除结果目录并从列表里去掉；有删不掉的写明是哪个。"""
        failed = []
        for result in results:
            try:
                shutil.rmtree(result['path'])
            except FileNotFoundError:
                pass
            except OSError as e:
                failed.append(f"{result.get('strategy_name') or result['dir_name']}：{e.strerror or e}")
                continue
            self._deleted_paths.add(result['path'])
        self._set_results(self._all_results_data)
        if failed:
            QMessageBox.critical(self, "错误", f"有 {len(failed)} 个没有删掉:\n" + "\n".join(failed[:10]))
        else:
            QMessageBox.information(self, "成功", f"已删除 {len(results)} 个回测结果")

    def delete_result(self, row):
        """删除单个回测结果"""
        if row < len(self.results_data):
            result = self.results_data[row]
            
            reply = QMessageBox.question(
                self, "确认删除", 
                f"确定要删除回测结果 '{result.get('strategy_name') or result['dir_name']}' 吗？\n\n"
                f"回测期间: {result.get('start_date', 'N/A')} 至 {result.get('end_date', 'N/A')}\n"
                f"此操作不可撤销！",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No
            )
            
            if reply == QMessageBox.Yes:
                self._delete([result])
                    
    def _checked_data_indices(self, visible_only=False) -> List[int]:
        """返回所有勾选行对应的results_data索引（已处理排序后的行号错位）"""
        indices = []
        for row in range(self.results_table.rowCount()):
            if visible_only and self.results_table.isRowHidden(row):
                continue
            item = self.results_table.item(row, 0)
            if item is not None and item.checkState() == Qt.Checked:
                indices.append(self._data_index_for_row(row))
        return indices

    def delete_selected_results(self):
        """删除选中的回测结果"""
        # 只删看得见的：勾选之后又被搜索或时间筛掉的，不能不声不响地一起删
        selected = [self.results_data[i] for i in self._checked_data_indices(visible_only=True) if i < len(self.results_data)]
        hidden = len(self._checked_data_indices()) - len(selected)
        kept = f"另有 {hidden} 个勾选的被当前搜索或筛选隐藏，不会删除。\n\n" if hidden else ""

        if not selected:
            QMessageBox.information(self, "提示", kept.strip() or "请先选择要删除的回测结果")
            return

        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要删除选中的 {len(selected)} 个回测结果吗？\n\n"
            f"{kept}此操作不可撤销！",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if reply == QMessageBox.Yes:
            self._delete(selected)

    def export_results(self):
        """导出回测结果"""
        if not self.results_data:
            QMessageBox.information(self, "提示", "没有可导出的回测结果")
            return
            
        file_path, _ = QFileDialog.getSaveFileName(
            self, "导出回测结果", "backtest_results.csv", "CSV Files (*.csv)"
        )
        
        if file_path:
            try:
                # 准备导出数据
                export_data = []
                for result in self.results_data:
                    export_data.append({
                        '策略名称': result.get('strategy_name', ''),
                        '开始日期': result.get('start_date', ''),
                        '结束日期': result.get('end_date', ''),
                        '初始资金': result.get('init_capital', 0),
                        '最终资产': result.get('final_asset', 0),
                        '总收益率(%)': result.get('total_return', 0),
                        '年化收益率(%)': result.get('annual_return', 0),
                        '最大回撤(%)': result.get('max_drawdown', 0),
                        '夏普比率': result.get('sharpe_ratio', 0),
                        '基准指数': result.get('benchmark', ''),
                        '创建时间': result.get('create_time', ''),
                        '运行时长': result.get('runtime', ''),
                        '结果路径': result.get('path', '')
                    })
                    
                df = pd.DataFrame(export_data)
                df.to_csv(file_path, index=False, encoding='utf-8-sig')
                
                QMessageBox.information(self, "成功", f"回测结果已导出到:\n{file_path}")
                
            except Exception as e:
                QMessageBox.critical(self, "错误", f"导出失败:\n{str(e)}")
                
    def compare_results(self):
        """对比分析回测结果"""
        selected_rows = self._checked_data_indices()

        if len(selected_rows) < 2:
            QMessageBox.information(self, "提示", "请至少选择2个回测结果进行对比")
            return
            
        # 这里可以实现回测结果对比功能
        QMessageBox.information(self, "提示", "回测结果对比功能开发中...")
        
    def restore_to_main(self, row):
        """还原策略文件和配置到主界面"""
        if row < len(self.results_data):
            result = self.results_data[row]
            
            reply = QMessageBox.question(
                self, "确认还原", 
                f"确定要还原回测结果 '{result['strategy_name']}' 到主界面吗？\n\n"
                f"回测期间: {result.get('start_date', 'N/A')} 至 {result.get('end_date', 'N/A')}\n\n"
                f"⚠️ 重要提醒：\n"
                f"• 这将覆盖当前主界面的策略配置\n"
                f"• 策略文件会换回当时的版本；现在的如有改动，会先另存一份\n\n"
                f"是否继续还原？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No
            )
            
            if reply == QMessageBox.Yes:
                try:
                    success_msg = self.restore_strategy_config(result)
                    QMessageBox.information(self, "成功", success_msg)
                except Exception as e:
                    QMessageBox.critical(self, "错误", f"还原失败:\n{str(e)}")
                    logging.error(f"还原失败: {str(e)}")
                    
    @staticmethod
    def strategy_restore_target(config_dict):
        """该次回测的策略文件原来放在哪；说不准（相对路径、目录已不在、来自别的系统）时返回空。"""
        for key in ("strategy_path", "strategy_file"):
            path = config_dict.get(key)
            if not isinstance(path, str) or not os.path.isabs(path):
                continue
            if os.name == "nt" and not os.path.splitdrive(path)[0]:
                continue
            if os.path.isdir(os.path.dirname(path)):
                return os.path.normpath(path)
        return ""

    @staticmethod
    def file_differs(source, target):
        """target 存在且内容和 source 不同。"""
        if not os.path.exists(target):
            return False
        with open(source, "rb") as a, open(target, "rb") as b:
            return a.read() != b.read()

    def restore_strategy_config(self, result):
        """还原策略配置"""
        result_path = result['path']
        config_file = os.path.join(result_path, "config.csv")
        
        if not os.path.exists(config_file):
            raise Exception(f"配置文件不存在: {config_file}")
            
        # 读取配置文件
        try:
            config_df = pd.read_csv(config_file, encoding='utf-8-sig')
        except Exception as e:
            raise Exception(f"读取配置文件失败: {str(e)}")
            
        if len(config_df) == 0:
            raise Exception("配置文件为空")
            
        config = config_df.iloc[0]
        config_dict = config.to_dict()
        
        restored_files = []
        warnings = []
        
        # 还原策略文件
        original_strategy_file = config_dict.get('strategy_file', '')
        strategy_to_use = ""  # 还原后主界面应使用的策略文件
        if original_strategy_file:
            # 查找备份的策略文件
            strategy_filename = re.split(r'[\\/]', str(original_strategy_file))[-1]
            backup_strategy_path = os.path.join(result_path, strategy_filename)
            target_strategy_file = BacktestHistoryManager.strategy_restore_target(config_dict)
            
            if os.path.exists(backup_strategy_path) and not target_strategy_file:
                # 旧结果只记了相对路径，或结果来自另一台电脑：不去猜原来的位置，免得盖掉别的同名策略
                strategy_to_use = os.path.abspath(backup_strategy_path)
                restored_files.append(f"策略文件: {strategy_to_use}（没有找到原来的位置，直接使用结果目录里的这一份）")
            elif os.path.exists(backup_strategy_path):
                try:
                    original_strategy_file = target_strategy_file
                    if BacktestHistoryManager.file_differs(backup_strategy_path, target_strategy_file):
                        # 现在的策略和当时的不同：先另存一份再覆盖
                        kept = f"{target_strategy_file}.bak_{datetime.now():%Y%m%d_%H%M%S}"
                        shutil.copy2(target_strategy_file, kept)
                        restored_files.append(f"覆盖前的策略另存为: {kept}")
                    
                    # 还原.py文件
                    shutil.copy2(backup_strategy_path, original_strategy_file)
                    strategy_to_use = original_strategy_file
                    restored_files.append(f"策略文件: {original_strategy_file}")
                    logging.info(f"策略文件已还原: {original_strategy_file}")
                    
                    # 还原对应的.kh文件
                    kh_filename = os.path.splitext(strategy_filename)[0] + ".kh"
                    backup_kh_path = os.path.join(result_path, kh_filename)
                    original_kh_path = os.path.splitext(original_strategy_file)[0] + ".kh"
                    
                    if os.path.exists(backup_kh_path):
                        shutil.copy2(backup_kh_path, original_kh_path)
                        restored_files.append(f"配置文件: {original_kh_path}")
                        logging.info(f"策略配置文件已还原: {original_kh_path}")
                        
                except Exception as e:
                    # 原位置写不进去（只读、被占用等），仍按当时的代码运行
                    strategy_to_use = strategy_to_use or os.path.abspath(backup_strategy_path)
                    warnings.append(f"还原策略文件时出错: {str(e)}")
                    logging.warning(f"还原策略文件时出错: {str(e)}")
            else:
                warnings.append(f"未找到备份的策略文件: {backup_strategy_path}")
        
        # 尝试读取完整的配置文件（.kh文件）以获取触发器等完整信息
        full_config_dict = config_dict.copy()  # 先使用CSV中的基本配置
        
        # 查找并读取.kh配置文件：优先 full_*.kh（本次运行的完整配置），再回退旧文件名
        run_config = None
        run_config_path = None
        for kh_file_path in find_run_config_kh_files(result_path, original_strategy_file):
            if os.path.exists(kh_file_path):
                try:
                    with open(kh_file_path, 'r', encoding='utf-8') as f:
                        kh_config = json.load(f)
                    if not isinstance(kh_config, dict):
                        raise ValueError("配置内容不是JSON对象")

                    # 合并配置，优先使用.kh文件中的完整配置
                    merged_config = config_dict.copy()
                    merged_config.update(kh_config)

                    # 特别处理嵌套的配置结构
                    if isinstance(kh_config.get("data"), dict):
                        merged_config.update({
                            "kline_period": kh_config["data"].get("kline_period", merged_config.get("kline_period")),
                            "dividend_type": kh_config["data"].get("dividend_type", merged_config.get("dividend_type"))
                        })

                    full_config_dict = merged_config
                    run_config = copy.deepcopy(kh_config)
                    run_config_path = kh_file_path
                    logging.info(f"已读取完整配置文件: {kh_file_path}")
                    break
                except Exception as e:
                    logging.warning(f"读取.kh配置文件失败 {kh_file_path}: {str(e)}")
                    continue
        
        if run_config is None:
            warnings.append("这次回测没有留下完整配置，触发方式、股票池等请在主界面核对")
        if strategy_to_use:
            full_config_dict["strategy_file"] = strategy_to_use
            if run_config is not None:
                run_config["strategy_file"] = strategy_to_use

        # 尝试还原配置到界面
        config_restored = False
        if self.parent and hasattr(self.parent, 'restore_config_from_history'):
            try:
                # 把该次回测的完整运行配置一并交给主界面，作为后续运行的配置来源
                self.parent.restore_config_from_history(
                    full_config_dict,
                    run_config=run_config,
                    run_config_path=run_config_path,
                )
                config_restored = True
                restored_files.append("主界面配置已更新")
                if run_config_path:
                    restored_files.append(f"运行配置来源: {os.path.basename(run_config_path)}")
            except Exception as e:
                warnings.append(f"还原到主界面失败: {str(e)}")
                logging.warning(f"还原到主界面失败: {str(e)}")
        
        if not config_restored:
            # 如果没有父窗口或还原失败，保存配置到默认位置
            try:
                default_config_path = os.path.join(os.getcwd(), "restored_config.json")
                with open(default_config_path, 'w', encoding='utf-8') as f:
                    json.dump(config_dict, f, ensure_ascii=False, indent=2)
                restored_files.append(f"配置已保存到: {default_config_path}")
                logging.info(f"配置已保存到 {default_config_path}")
            except Exception as e:
                warnings.append(f"保存配置文件失败: {str(e)}")
        
        # 构建返回消息
        success_msg = "还原完成！\n\n"
        if restored_files:
            success_msg += "已还原:\n" + "\n".join([f"• {item}" for item in restored_files])
        
        if warnings:
            success_msg += "\n\n警告:\n" + "\n".join([f"• {warning}" for warning in warnings])
            
        return success_msg

    def show_backtest_report(self, row):
        """显示回测报告"""
        try:
            if row >= len(self.results_data):
                QMessageBox.warning(self, "错误", "无效的行索引")
                return
                
            result = self.results_data[row]
            result_path = result['path']
            
            # 检查回测结果文件是否存在
            daily_stats_file = os.path.join(result_path, "daily_stats.csv")
            trades_file = os.path.join(result_path, "trades.csv")
            config_file = os.path.join(result_path, "config.csv")
            
            if not os.path.exists(daily_stats_file) and not os.path.exists(trades_file):
                QMessageBox.warning(self, "错误", "未找到回测结果文件")
                return
            
            # 调用BacktestResultWindow显示回测报告
            from backtest_result_window import BacktestResultWindow
            self.result_window = BacktestResultWindow(result_path)
            
            # 将窗口居中显示在主显示器
            from PyQt5.QtWidgets import QDesktopWidget
            desktop = QDesktopWidget()
            screen_geometry = desktop.screenGeometry(desktop.primaryScreen())
            window_geometry = self.result_window.frameGeometry()
            center_point = screen_geometry.center()
            window_geometry.moveCenter(center_point)
            self.result_window.move(window_geometry.topLeft())
            
            self.result_window.show()
            
        except Exception as e:
            QMessageBox.critical(self, "错误", f"显示回测报告失败:\n{str(e)}")
            logging.error(f"显示回测报告失败: {str(e)}")


    def apply_dark_theme(self):
        """应用深色主题"""
        dark_style = """
        QMainWindow {
            background-color: #2b2b2b;
            color: #ffffff;
        }
        QWidget {
            background-color: #2b2b2b;
            color: #ffffff;
        }
        QTableWidget {
            background-color: #3c3c3c;
            alternate-background-color: #404040;
            gridline-color: #555555;
            selection-background-color: #0078d4;
        }
        QHeaderView::section {
            background-color: #404040;
            color: #ffffff;
            border: 1px solid #555555;
            padding: 4px;
        }
        QTableCornerButton::section {
            background-color: #404040;
            border: none;
        }
        QPushButton {
            background-color: #0078d4;
            color: #ffffff;
            border: none;
            padding: 6px 12px;
            border-radius: 3px;
        }
        QPushButton:hover {
            background-color: #106ebe;
        }
        QPushButton:pressed {
            background-color: #005a9e;
        }
        QLineEdit, QComboBox {
            background-color: #404040;
            color: #ffffff;
            border: 1px solid #555555;
            padding: 4px;
            border-radius: 3px;
        }
        QTextEdit {
            background-color: #2b2b2b;
            color: #ffffff;
            border: 1px solid #555555;
        }
        QTabWidget::pane {
            border: 1px solid #555555;
            background-color: #3c3c3c;
        }
        QTabBar::tab {
            background-color: #404040;
            color: #ffffff;
            padding: 8px 16px;
            margin-right: 2px;
        }
        QTabBar::tab:selected {
            background-color: #0078d4;
        }
        QLabel {
            color: #ffffff;
        }
        QStatusBar {
            background-color: #404040;
            color: #ffffff;
        }
        QProgressBar {
            border: 1px solid #555555;
            border-radius: 3px;
            text-align: center;
        }
        QProgressBar::chunk {
            background-color: #0078d4;
            border-radius: 2px;
        }
        QCheckBox {
            color: #ffffff;
            background-color: transparent;
        }
        QCheckBox::indicator, QTableWidget::indicator {
            width: 16px;
            height: 16px;
            background-color: #404040;
            border: 1px solid #666666;
            border-radius: 2px;
        }
        QCheckBox::indicator:unchecked, QTableWidget::indicator:unchecked {
            background-color: #404040;
            border: 1px solid #666666;
        }
        QCheckBox::indicator:checked, QTableWidget::indicator:checked {
            background-color: #0078d4;
            border: 1px solid #0078d4;
        }
        QCheckBox::indicator:hover, QTableWidget::indicator:hover {
            border: 1px solid #0078d4;
        }
        """
        
        from duckdb_storage.import_dialog_common import _checkmark_rule  # 对勾要用图片文件，Qt 样式表不认内嵌的 svg
        self.setStyleSheet(dark_style + DARK_SCROLLBAR_QSS + _checkmark_rule())


if __name__ == "__main__":
    import sys
    from PyQt5.QtWidgets import QApplication
    
    app = QApplication(sys.argv)
    
    # 创建并显示回测历史管理器
    manager = BacktestHistoryManager()
    manager.show()
    
    sys.exit(app.exec_())
