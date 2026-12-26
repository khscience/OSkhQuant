"""通达信本地客户端（官方 tqcenter）数据导入窗口。

股票池（预设板块 / 文件 / 手动）、各周期独立日期、复权、进度与预计剩余、停止、断点续传、
结果汇总与失败清单、重试失败项；客户端未启动 / 未登录 / SDK 不兼容时给出明确提示。
下载、单位换算、事务与回读都在 ``tdx_service``。客户端目录可在窗口里填写，留空时自动识别
正在运行的通达信客户端。
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import time
from threading import Event

from PyQt5.QtCore import Qt, QDate, QThread, QSettings, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDateEdit, QDialog, QFileDialog,
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar,
    QPushButton, QRadioButton, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget)

from . import import_dialog_common as common
from .tdx_common import (DEFAULT_WORKERS, MAX_WORKERS, TdxError, exclusive_lock, friendly_error, source_volume_unit, validate_symbol,
                         validate_target_root)
from khTz import cn_now  # 按北京时间判断今天和收盘（2026-12-25）

# ------------------------------------------------------------------ 股票池读取
# 2026-11-15：原先借用 tx 导入窗口的同名函数；tx 入口去掉后搬到本模块。
PRESET_FILES = dict(common.PRESET_FILES)


def _resolve_preset_stock_pool_file(filename, legacy_dirs=()):
    from khPathUtils import get_stock_pool_path
    managed_path = get_stock_pool_path(filename)
    if managed_path and os.path.isfile(managed_path):
        return managed_path
    for directory in legacy_dirs:
        candidate = os.path.join(directory, filename)
        if os.path.isfile(candidate):
            return candidate
    return None


def read_stock_file(path):
    """CSV/TXT，可带表头；保留前导零与第一行数据。"""
    import csv
    content = Path(path).read_bytes()
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = content.decode('gb18030')
    rows = list(csv.reader(text.splitlines()))
    if not rows:
        return []
    header = rows[0]
    code_index = next((i for i, c in enumerate(header) if '代码' in c or 'code' in c.lower()), None)
    if code_index is not None:
        rows = rows[1:]
    else:
        code_index = 0
    return [r[code_index].strip() for r in rows if len(r) > code_index and r[code_index].strip()]


def normalize_code(value):
    import re
    from duckdb_storage.viewer import _normalize_market_security_code
    value = str(value).strip().upper()
    if re.fullmatch(r'92\d{4}', value):
        return value + '.BJ'
    return _normalize_market_security_code(value)


# 预设板块：与 tx / Tushare 导入窗口同一批股票池文件。通达信收沪深股票/ETF、沪深指数日线（3.4.2），
# 北交所只在后台模式；其余代码（转债、指数分钟线）在开始前列为“不支持”，不会整批失败。
PRESETS = [(label, key) for label, key in common.STANDARD_PRESETS
           if key not in ('hs_fund', 'hs_convertible_bonds')]
# 公共 13 项中通达信首版不支持的板块：界面里置灰并说明，布局与其他导入窗口一致
UNSUPPORTED_PRESETS = {
    'hs_fund': 'tdx首版暂不支持 LOF/场内基金（ETF 请选“沪深ETF”）',
    'hs_convertible_bonds': 'tdx首版暂不支持可转债',
}
PERIOD_LABELS = {k: v for k, v in common.PERIOD_LABELS.items() if k in ('1d', '1m', '5m')}
STATUS_TEXT = {'completed': '完成', 'skipped': '空返回', 'failed': '失败', 'cancelled': '已停止',
               'unsupported': '不支持', 'up_to_date': '已是最新', 'pending': '进行中', 'partial_failure': '部分失败',
               'running': '中断（程序未正常结束）', 'completed_with_skips': '完成（有空返回）', 'empty': '无成交'}
NOTICE = ('从本机通达信客户端导入行情：需要先安装、启动并登录支持 TQ 策略的通达信客户端（Windows 64 位），'
          '软件通过客户端自带的官方 tqcenter 接口取数，免费。数据仅限本人使用，不得转售或再分发。')
MINUTE_HINT_CLIENT = ('分钟线需要通达信账号有 L2 权限，没有 L2 只能导日线。'
                      '分钟线历史以客户端“盘后数据下载”的本地数据为准（1 分钟线最近 100 天、5 分钟线最近 700 天）；'
                      '收盘后（16:00 前不含当日）才处理当天。')
MINUTE_EMPTY_HINT = ('分钟线返回为空：tdx本地模式的分钟数据来自客户端“盘后数据下载”。'
                     '请在tdx客户端“选项 → 盘后数据下载 → 沪深京分钟线”（老版本在“系统”菜单）中勾选 1 分钟线 / 5 分钟线并下载对应日期后重试'
                     '（1 分钟线只能下最近 100 天，5 分钟线最近 700 天）。')


def _style(scale=1.0):
    """导入窗口公共样式（import_dialog_common），按字号比例缩放。"""
    return common.scale_stylesheet(common.preferred_base_style(), scale)


def split_supported(codes, periods, mode='client'):
    """把代码分成可导入 / 不支持两组（不支持的附原因），避免一只代码让整批失败。

    2026-12-09 第三轮实测：按周期分开判断——指数勾了日线 + 分钟线时，日线照常导入，只把分钟线
    列为不支持；原因用具体的校验信息（可转债 / 北交所客户端模式 / 指数分钟线各不相同），
    不再一律显示同一句笼统的话。返回 (supported, unsupported)：supported 为至少一个周期可导入的代码，
    unsupported 为 (代码, 周期或“—”, 原因)。
    """
    from .tdx_common import validate_client_symbol
    check = validate_client_symbol
    supported, unsupported = [], []
    for code in dict.fromkeys(codes):
        try:
            code = check(code)
        except TdxError as exc:
            unsupported.append((code, '—', f'暂不支持：{_reason(exc)}'))
            continue
        bad = []
        for period in periods:
            try:
                source_volume_unit(code, period)
            except TdxError as exc:
                bad.append((period, exc))
        if len(bad) < len(periods):
            supported.append(code)
        for period, exc in bad:
            unsupported.append((code, period, f'暂不支持：{_reason(exc)}'))
    return supported, unsupported


def _reason(exc):
    return str(exc).split(': ', 1)[-1]


def supported_for_periods(codes, periods):
    """某一组周期里可导入的代码（指数只进日线组）。"""
    result = []
    for code in codes:
        try:
            for period in periods:
                source_volume_unit(code, period)
        except TdxError:
            continue
        result.append(code)
    return result


def latest_unfinished_manifest(root):
    """目标目录里最近一次未完成（取消/部分失败/中断）的tdx任务记录。"""
    folder = Path(root) / 'tdx_imports'
    if not root or not folder.is_dir():
        return None
    candidates = sorted(folder.glob('*/manifest.json'), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates[:20]:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if data.get('source') != 'tdx':
            continue
        if data.get('status') in ('cancelled', 'partial_failure', 'running'):
            return str(path), data
        return None  # 最近一次已完成：不提示恢复
    return None


def unfinished_manifests(root):
    """最近一次窗口导入里所有未完成的任务记录（新到旧）。

    2026-12-09 第五轮：窗口一次导入可能按日期拆成多组，每组一份任务记录。以前只看最近一份，
    两组都没做完时恢复横幅只提最后一组，前一组的失败项再也补不上；第一组失败、第二组完成时
    更是一份都不提示。现在按开始导入时打上的同一批次标记（dialog_batch）把这一批没做完的都找出来；
    命令行或旧版本留下的记录没有批次标记，仍只看最近一份。
    """
    folder = Path(root) / 'tdx_imports'
    if not root or not folder.is_dir():
        return []
    candidates = sorted(folder.glob('*/manifest.json'), key=lambda p: p.stat().st_mtime, reverse=True)
    loaded = []
    for path in candidates[:40]:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if data.get('source') == 'tdx':
            loaded.append((str(path), data))
    if not loaded:
        return []
    unfinished = ('cancelled', 'partial_failure', 'running')
    batch = (loaded[0][1].get('options') or {}).get('dialog_batch')
    if not batch:
        return [loaded[0]] if loaded[0][1].get('status') in unfinished else []
    return [(path, data) for path, data in loaded
            if (data.get('options') or {}).get('dialog_batch') == batch and data.get('status') in unfinished]


def plan_task_count(options):
    """一组参数要处理的“证券×周期”数（含沪深300基准），扣掉续跑时上次已完成的。"""
    units = {(s, p) for s in options.get('stocks', []) for p in options.get('periods', [])}
    if not options.get('skip_benchmark'):
        units.add(('000300.SH', '1d'))
    done = {tuple(x) for x in options.get('resume_done') or []}
    return len(units - done)


PENDING_FILE = 'dialog_pending_plans.json'


def pending_plans_path(root):
    return Path(root) / 'tdx_imports' / PENDING_FILE


def load_pending_plans(root):
    """窗口一次导入可能拆成多组（各周期日期不同）。停止时还没开始的组记在这里，恢复时一并接着跑。"""
    if not root:
        return []
    try:
        data = json.loads(pending_plans_path(root).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if data.get('source') != 'tdx_dialog' or not isinstance(data.get('plans'), list):
        return []
    return [(item['options'], item.get('label', '')) for item in data['plans'] if isinstance(item, dict) and 'options' in item]


def save_pending_plans(root, plans):
    path = pending_plans_path(root)
    if not plans:
        try:
            path.unlink()
        except OSError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(source='tdx_dialog', saved_at=datetime.now().isoformat(timespec='seconds'),
                                   plans=[dict(options=o, label=l) for o, l in plans]), ensure_ascii=False, indent=1),
                   encoding='utf-8')
    os.replace(tmp, path)


class TdxImportThread(QThread):
    log = pyqtSignal(str)
    progress_event = pyqtSignal(dict)
    result_ready = pyqtSignal(dict)

    def __init__(self, plans, parent=None, *, probe=False):
        super().__init__(parent)
        # plans：[(options, label)]；probe 时 plans[0][0] 只需 client_path
        self.plans, self.probe = plans, probe
        self.cancel_event = Event()

    @property
    def options(self):  # 兼容旧调用
        return self.plans[0][0] if self.plans else {}

    def stop(self):
        self.cancel_event.set()

    def run(self):
        try:
            if self.probe:
                result = self._probe(self.plans[0][0])
            else:
                result = self._download()
        except KeyboardInterrupt:
            result = dict(ok=False, status='cancelled')
        except Exception as exc:
            code = getattr(exc, 'code', 'TDX_SDK_ERROR')
            result = dict(ok=False, status='failed', code=code, error=str(exc), friendly=friendly_error(code, exc))
            self.log.emit(result['friendly'])
        self.result_ready.emit(result)

    def _probe(self, options):
        from .tdx_client import TdxClient
        from .tdx_common import client_preflight
        from .tdx_importer import normalize_records
        folder = Path(tempfile.mkdtemp(prefix='khquant_tdx_probe_'))
        env = client_preflight(options['client_path'])
        self.log.emit(f"客户端目录有效，SDK 版本 {env['sdk_version']}"
                      f"{'（已实测验收）' if env['sdk_verified'] else '（新版本：按版本范围与接口能力放行，逐页校验单位）'}")
        client = TdxClient(options['client_path'], folder)
        identity = str(Path(options['client_path']).resolve())
        client.cancelled = self.cancel_event.is_set
        end = cn_now() - timedelta(days=1)
        start = (end - timedelta(days=10)).strftime('%Y%m%d')
        end = end.strftime('%Y%m%d')
        with exclusive_lock('tdx-client:' + identity), client:
            reply = client.fetch('000001.SZ', '1d', start, end)
        frame = normalize_records(reply['records'], '000001.SZ', '1d', start, end)
        if frame.empty:
            raise TdxError('TDX_EMPTY_UNCLASSIFIED', '连接成功但样本日线为空')
        self.log.emit(f'连接正常：平安银行近期日线 {len(frame)} 条（未写入行情库）。')
        return dict(ok=True, status='probe_completed', rows=len(frame), environment=env, evidence=str(folder))

    def _download(self):
        from . import tdx_service
        from .tdx_common import client_preflight
        client_preflight(self.plans[0][0]['client_path'])
        total = 0
        for options, _ in self.plans:
            total += plan_task_count(options)
        merged = dict(ok=True, status='completed', written=0, unchanged=0, skipped=0, failed=0, ledger_skipped=0,
                      tasks=[], manifests=[], total=total)
        offset = 0
        for position, (options, label) in enumerate(self.plans):
            if self.cancel_event.is_set():
                merged['status'] = 'cancelled'
                merged['pending_plans'] = list(self.plans[position:])  # 这一组尚未开始，没有任务记录
                break
            self.log.emit(f'—— {label} ——')

            def progress(event, base=offset):
                self.progress_event.emit(dict(event, index=base + event['index'], total=total))

            result = tdx_service.download(options, emit=self.log.emit, cancelled=self.cancel_event.is_set,
                                          progress=progress)
            offset += result['total_tasks'] if 'total_tasks' in result else plan_task_count(options)
            for key in ('written', 'unchanged', 'skipped', 'failed', 'ledger_skipped'):
                merged[key] += int(result.get(key, 0) or 0)
            merged['tasks'].extend(result.get('tasks', []))
            if result.get('manifest'):
                merged['manifests'].append(result['manifest'])
            if result.get('status') == 'cancelled':
                merged['status'] = 'cancelled'
                # 当前组有任务记录，可按记录续跑；后面还没开始的组单独记下
                merged['pending_plans'] = list(self.plans[position + 1:])
                break
        if merged['status'] != 'cancelled':
            merged['status'] = ('partial_failure' if merged['failed'] else
                                'completed_with_skips' if merged['skipped'] else 'completed')
        merged['ok'] = merged['status'] in ('completed', 'completed_with_skips')
        merged['manifest'] = merged['manifests'][-1] if merged['manifests'] else None
        return merged


class TdxImportDialog(QDialog):
    """数据管理器 → tdx数据导入。"""

    def __init__(self, data_root='', parent=None, *, preferences=None):
        super().__init__(parent)
        self.setObjectName('TdxImportDialog')
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowFlags(self.windowFlags() | Qt.Window)
        self.setWindowTitle('从tdx导入数据 · 官方 tqcenter')
        common.apply_standard_geometry(self)  # 与其他导入窗口同一尺寸档
        # 写入数据管理器当前目录（即软件设置里的 DuckDB 数据路径），与其他导入窗口一致
        self.data_root = str(data_root or '')
        self.preferences = preferences if preferences is not None else QSettings('KHQuant', 'TdxImport', self)
        self.thread = None
        self.last_result = None
        self._close_after_stop = False
        self._unsupported = []
        self._started_at = None
        self._resume_path = None
        self._pending_plans = []
        self._resuming = False
        self._last_plans = None
        try:
            from khUiScale import get_ui_font_scale
            self.font_scale = float(get_ui_font_scale())
        except Exception:
            self.font_scale = 1.0
        self.setProperty('ui_scale_managed', True)
        self._base_style_raw = common.preferred_base_style()
        self.setStyleSheet(common.scale_stylesheet(self._base_style_raw, self.font_scale))
        self._init_ui()
        # 对话框里按钮默认 autoDefault：在输入框按回车会触发“浏览…”弹出选目录
        common.disable_auto_default(self)
        common.arrange_two_columns(self)  # 左右两栏，一屏放下
        self.apply_ui_scale(self.font_scale)
        common.set_dark_titlebar(self)
        self._fit_width()
        self._load_preferences()
        self._check_resume()

    def _fit_width(self):
        """按内容最小宽度放宽窗口（不超过屏幕可用宽度），默认打开时不出现横向滚动条。"""
        scroll = self.findChild(QScrollArea)
        if scroll is None or scroll.widget() is None:
            return
        margins = self.layout().contentsMargins()
        needed = (scroll.widget().minimumSizeHint().width() + scroll.verticalScrollBar().sizeHint().width()
                  + 2 * scroll.frameWidth() + margins.left() + margins.right() + 8)
        screen = QApplication.primaryScreen()
        limit = screen.availableGeometry().width() - 40 if screen is not None else needed
        width = min(max(self.width(), needed), max(limit, 860))
        if width > self.width():
            self.resize(width, self.height())

    # ------------------------------------------------------------------ 界面
    def _init_ui(self):
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        layout = QVBoxLayout(body)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        self.notice_label = QLabel(NOTICE)
        self.notice_label.setObjectName('tdxNotice')
        self.notice_label.setWordWrap(True)
        self.notice_label.setProperty('ui_base_stylesheet', common.NOTICE_STYLE)
        self.notice_label.setStyleSheet(common.scale_stylesheet(common.NOTICE_STYLE, self.font_scale))
        layout.addWidget(self.notice_label)

        # 客户端与数据目录（都在软件设置里统一配置，这里只显示）
        conn = QGroupBox('取数来源与数据目录')
        self.conn_group = conn
        grid = QGridLayout(conn)
        self.client_label = QLabel('客户端目录：')
        grid.addWidget(self.client_label, 1, 0)
        self.client_edit = QLineEdit()
        self.client_edit.setPlaceholderText('未识别到：请先启动并登录通达信客户端，或在这里填写通达信安装目录')
        self.client_edit.setToolTip('通达信安装目录（含 PYPlugins 子目录）。留空时自动识别正在运行的通达信客户端')
        grid.addWidget(self.client_edit, 1, 1, 1, 2)
        self.test_btn = QPushButton('测试连接')
        self.test_btn.setToolTip('检查客户端目录、SDK 版本，并读取平安银行近期日线样本；不写行情库')
        self.test_btn.clicked.connect(lambda: self.start(probe=True))
        grid.addWidget(self.test_btn, 1, 3)
        self.client_state_label = QLabel('客户端状态：未检测')
        self.client_state_label.setWordWrap(True)
        state_box = QWidget()
        state_layout = QVBoxLayout(state_box)
        state_layout.setContentsMargins(0, 0, 0, 0)
        state_layout.addWidget(self.client_state_label)
        grid.addWidget(state_box, 2, 1, 1, 3)
        grid.addWidget(QLabel('数据目录：'), 3, 0)
        self.root_edit = QLineEdit(self.data_root)
        self.root_edit.setObjectName('tdx_data_root')
        self.root_edit.setReadOnly(True)
        self.root_edit.setPlaceholderText('未设置：请在软件设置的“DuckDB数据路径”中配置')
        self.root_edit.setToolTip('与其他导入窗口相同，写入软件设置里的 DuckDB 数据路径')
        grid.addWidget(self.root_edit, 3, 1, 1, 2)
        self.open_root_btn = QPushButton('打开目录')
        self.open_root_btn.clicked.connect(lambda: self._open_path(self.root_edit.text().strip()))
        grid.addWidget(self.open_root_btn, 3, 3)
        grid.setColumnStretch(1, 1)
        layout.addWidget(conn)

        # 股票池
        stock_group = QGroupBox(common.GROUP_STOCKS)
        stock_layout = QVBoxLayout(stock_group)
        methods = QHBoxLayout()
        self.method_group = QButtonGroup(self)
        self.preset_radio = QRadioButton('预设板块')
        self.file_radio = QRadioButton('从文件导入')
        self.manual_radio = QRadioButton('手动输入')
        self.existing_radio = QRadioButton('数据目录中已有证券')
        for button in (self.preset_radio, self.file_radio, self.manual_radio, self.existing_radio):
            self.method_group.addButton(button)
            methods.addWidget(button)
            button.toggled.connect(self._on_method_changed)
        methods.addStretch()
        stock_layout.addLayout(methods)
        # 预设板块：所有导入窗口同一份 13 项、每行 4 个；通达信暂不支持的置灰
        self.preset_checks = {}
        self.preset_frame = common.build_preset_grid(self.preset_checks, unsupported=UNSUPPORTED_PRESETS)
        stock_layout.addWidget(self.preset_frame)
        self.file_frame = QFrame()
        file_row = QHBoxLayout(self.file_frame)
        file_row.setContentsMargins(0, 0, 0, 0)
        self.file_edit = QLineEdit()
        self.file_edit.setPlaceholderText('选择股票列表 CSV/TXT 文件（含“代码”列或首列为代码）')
        file_row.addWidget(self.file_edit)
        self.file_browse_btn = QPushButton('浏览...')
        self.file_browse_btn.clicked.connect(self._browse_file)
        file_row.addWidget(self.file_browse_btn)
        stock_layout.addWidget(self.file_frame)
        self.manual_frame = QFrame()
        manual_layout = QVBoxLayout(self.manual_frame)
        manual_layout.setContentsMargins(0, 0, 0, 0)
        manual_layout.addWidget(common.hint_label(common.MANUAL_HINT))
        self.manual_edit = QTextEdit()
        self.manual_edit.setMaximumHeight(80)
        self.manual_edit.setPlaceholderText('000001.SZ\n600000\n510300')
        manual_layout.addWidget(self.manual_edit)
        stock_layout.addWidget(self.manual_frame)
        self.stock_hint = QLabel("支持沪深股票、ETF 和指数日线；北交所、可转债、指数分钟线暂不支持，开始前会单独列出。")
        self.stock_hint.setStyleSheet('color: #999999;')
        self.stock_hint.setWordWrap(True)
        stock_layout.addWidget(self.stock_hint)
        layout.addWidget(stock_group)

        # 周期与日期
        period_group = QGroupBox(common.GROUP_PERIODS)
        period_grid = QGridLayout(period_group)
        today = QDate.currentDate()
        # 与 CLI 一致：16:00 收盘后默认含当天，之前截到前一天。
        # 统一走 common.last_closed_qdate：日期与小时取自同一时钟（3.5.0，曾混用 Qt 日期与 Python 小时）
        last_closed = common.last_closed_qdate()
        defaults = {'1d': (today.addYears(-10), True), '1m': (today.addMonths(-1), False),
                    '5m': (today.addMonths(-3), False)}
        self.period_widgets = {}
        for row, period in enumerate(('1d', '1m', '5m')):
            check = QCheckBox(PERIOD_LABELS[period])
            check.setChecked(defaults[period][1])
            start, end = QDateEdit(defaults[period][0]), QDateEdit(last_closed)
            for edit in (start, end):
                edit.setCalendarPopup(True)
                edit.setDisplayFormat('yyyy-MM-dd')
                edit.setEnabled(check.isChecked())
            check.toggled.connect(lambda on, a=start, b=end: (a.setEnabled(on), b.setEnabled(on)))
            period_grid.addWidget(check, row, 0)
            period_grid.addWidget(QLabel('开始:'), row, 1)
            period_grid.addWidget(start, row, 2)
            period_grid.addWidget(QLabel('结束:'), row, 3)
            period_grid.addWidget(end, row, 4)
            self.period_widgets[period] = (check, start, end)
        self.period_checks = {p: w[0] for p, w in self.period_widgets.items()}
        minute_hint = QLabel(MINUTE_HINT_CLIENT)
        self.minute_hint = minute_hint
        minute_hint.setStyleSheet('color: #999999;')
        minute_hint.setWordWrap(True)
        period_grid.addWidget(minute_hint, 4, 0, 1, 5)
        layout.addWidget(period_group)

        # 复权与选项
        adj_group = QGroupBox(common.GROUP_PRICES)
        adj_layout = QGridLayout(adj_group)
        self.adj_none_check = QCheckBox('原始价（必存）')
        self.adj_none_check.setChecked(True)
        self.adj_none_check.setEnabled(False)
        self.adjustment_checks = {'front': QCheckBox('前复权（官方）'), 'back': QCheckBox('后复权（官方）')}
        # 回测默认用前复权：默认勾上，免得只导原始价后回测被完整性检查拦下（2026-12-18 沙盒验收）
        self.adjustment_checks['front'].setChecked(True)
        adj_layout.addWidget(self.adj_none_check, 0, 0)
        adj_layout.addWidget(self.adjustment_checks['front'], 0, 1)
        adj_layout.addWidget(self.adjustment_checks['back'], 0, 2)
        adj_hint = QLabel('复权按日线全历史重算并整列更新（前复权以最新一天为基准）；分钟线只取请求区间，已有的其他分钟按当日日线复权比例一并更新。')
        adj_hint.setStyleSheet('color: #999999;')
        adj_hint.setWordWrap(True)
        adj_layout.addWidget(adj_hint, 1, 0, 1, 4)
        self.refresh_combo = QComboBox()
        self.refresh_combo.addItem('下载前刷新客户端缓存（推荐）', 'auto')
        self.refresh_combo.addItem('只读本地缓存（更快；SDK 仍可能自动刷新）', 'local')
        self.refresh_label = QLabel('客户端缓存：')
        adj_layout.addWidget(self.refresh_label, 2, 0)
        adj_layout.addWidget(self.refresh_combo, 2, 1, 1, 2)
        # 3.4.1.16：多个取数进程按证券并发（实测 4 个约快 3 倍，再多不更快）
        workers_box = QWidget()
        workers_layout = QHBoxLayout(workers_box)
        workers_layout.setContentsMargins(0, 0, 0, 0)
        workers_layout.addWidget(QLabel('并发进程：'))
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, MAX_WORKERS)
        self.workers_spin.setValue(DEFAULT_WORKERS)
        self.workers_spin.setToolTip('同时向tdx客户端取数的进程数。4 个约快 3 倍；客户端卡顿时调小，设为 1 即逐只串行。')
        workers_layout.addWidget(self.workers_spin)
        workers_layout.addStretch(1)
        adj_layout.addWidget(workers_box, 2, 3)
        self.benchmark_check = QCheckBox('同时补充沪深300基准日线（回测基准用）')
        self.benchmark_check.setChecked(True)
        adj_layout.addWidget(self.benchmark_check, 3, 0, 1, 4)
        self.force_check = QCheckBox('强制覆写（整段重新取数）')
        self.force_check.setToolTip('改动的旧值保留改前记录')
        # 两个长复选框各占一行：同一行时放大字体后会把整个窗口撑宽、出现横向滚动条
        adj_layout.addWidget(self.force_check, 4, 0, 1, 4)
        # 不走增量续算，整段按全历史重新计算日线复权（不记忆）
        self.full_adjust_check = QCheckBox('按全历史重算日线复权')
        self.full_adjust_check.setToolTip('复权价出现断开、需要整段重算时勾选')
        adj_layout.addWidget(self.full_adjust_check, 5, 0, 1, 4)
        layout.addWidget(adj_group)

        # 恢复进度提示
        self.resume_row = QWidget()
        resume_layout = QHBoxLayout(self.resume_row)
        resume_layout.setContentsMargins(0, 0, 0, 0)
        self.resume_label = QLabel()
        self.resume_label.setStyleSheet('color: #ffa500;')
        self.resume_label.setWordWrap(True)
        resume_layout.addWidget(self.resume_label, 1)
        self.resume_btn = QPushButton('恢复上次进度')
        self.resume_btn.setStyleSheet('background-color: #d97706; padding: 4px 12px;')
        self.resume_btn.clicked.connect(self.resume_import)
        resume_layout.addWidget(self.resume_btn)
        layout.addWidget(self.resume_row)
        self.resume_row.hide()

        # 进度
        progress_group = QGroupBox(common.GROUP_PROGRESS)
        progress_layout = QVBoxLayout(progress_group)
        self.progress_bar = QProgressBar()
        self.progress_bar.setFormat(common.PROGRESS_FORMAT)  # 空闲时不显示数字，与其他导入窗口一致
        progress_layout.addWidget(self.progress_bar)
        self.status_label = QLabel('就绪')
        self.status_label.setWordWrap(True)
        progress_layout.addWidget(self.status_label)
        self.eta_label = QLabel('预计剩余：--')
        progress_layout.addWidget(self.eta_label)
        layout.addWidget(progress_group)

        # 结果汇总
        result_group = QGroupBox(common.GROUP_RESULTS)
        result_layout = QVBoxLayout(result_group)
        self.summary_label = QLabel('尚未运行')
        self.summary_label.setWordWrap(True)
        result_layout.addWidget(self.summary_label)
        self.results = QTableWidget(0, 6)
        self.results.setHorizontalHeaderLabels(['证券 / 周期', '状态', '区间', '写入', '已有一致', '说明'])
        self.results.verticalHeader().setVisible(False)
        self.results.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.results.setSelectionBehavior(QAbstractItemView.SelectRows)
        header = self.results.horizontalHeader()
        for col in range(5):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.Stretch)
        self.results.setMinimumHeight(150)  # 两栏排布下与日志分享右栏高度
        result_layout.addWidget(self.results)
        self.only_problem_check = QCheckBox('只显示失败 / 空返回 / 不支持')
        self.only_problem_check.toggled.connect(self._filter_results)
        result_layout.addWidget(self.only_problem_check)
        layout.addWidget(result_group)

        # 日志
        log_group = QGroupBox(common.GROUP_LOG)
        log_layout = QVBoxLayout(log_group)
        self.log_edit = QTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.document().setMaximumBlockCount(1500)
        self.log_edit.setMinimumHeight(110)
        log_layout.addWidget(self.log_edit)
        layout.addWidget(log_group)

        # 按钮
        buttons = QHBoxLayout()
        self.start_btn = QPushButton('开始导入')
        self.start_btn.setObjectName('tdx_start')
        self.start_btn.clicked.connect(lambda: self.start())
        self.stop_btn = QPushButton('停止')
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop)
        self.retry_btn = QPushButton('重试失败项')
        self.retry_btn.setVisible(False)
        self.retry_btn.clicked.connect(self.retry_failed)
        self.copy_failed_btn = QPushButton('复制失败清单')
        self.copy_failed_btn.setVisible(False)
        self.copy_failed_btn.clicked.connect(self.copy_failed)
        self.report_btn = QPushButton('打开任务记录')
        self.report_btn.setEnabled(False)
        self.report_btn.clicked.connect(self.open_report)
        self.close_btn = QPushButton('关闭')
        self.close_btn.clicked.connect(self.close)
        for button in (self.start_btn, self.stop_btn, self.retry_btn, self.copy_failed_btn, self.report_btn):
            buttons.addWidget(button)
        buttons.addStretch()
        buttons.addWidget(self.close_btn)
        outer.addLayout(buttons)

        self.inputs = body  # 兼容：运行时整体禁用输入
        self._input_groups = [conn, stock_group, period_group, adj_group]
        self.manual_radio.setChecked(True)
        self._on_method_changed()

    # ------------------------------------------------------------------ 记忆
    def _load_preferences(self):
        prefs = self.preferences
        prefs.remove('client_path')
        prefs.remove('data_root')
        self._refresh_client_path()
        method = prefs.value('method', 'manual')
        {'preset': self.preset_radio, 'file': self.file_radio, 'manual': self.manual_radio,
         'existing': self.existing_radio}.get(method, self.manual_radio).setChecked(True)
        self.manual_edit.setPlainText(str(prefs.value('manual_codes', '000001.SZ\n600000.SH\n510300.SH') or ''))
        self.file_edit.setText(str(prefs.value('stock_file', '') or ''))
        presets = str(prefs.value('presets', '') or '').split(',')
        for key, check in self.preset_checks.items():
            check.setChecked(key in presets)
        self._apply_client_texts()
        refresh = self.refresh_combo.findData(prefs.value('refresh', 'auto'))
        self.refresh_combo.setCurrentIndex(max(0, refresh))
        try:
            self.workers_spin.setValue(int(prefs.value('workers', DEFAULT_WORKERS)))
        except (TypeError, ValueError):
            self.workers_spin.setValue(DEFAULT_WORKERS)
        # 周期、开始日期、复权、基准：下次打开沿用。结束日期始终取最近已收盘日；“强制覆写”不记忆。
        def flag(key, default):
            value = prefs.value(key, None)
            return default if value is None else str(value).lower() in ('1', 'true')
        for period, (check, start, _end) in self.period_widgets.items():
            check.setChecked(flag(f'period_{period}', check.isChecked()))
            common.load_start_date(prefs, f'start_{period}', start)
        for key, check in self.adjustment_checks.items():
            check.setChecked(flag(f'adj_{key}', check.isChecked()))
        self.benchmark_check.setChecked(flag('benchmark', self.benchmark_check.isChecked()))

    def _save_preferences(self):
        prefs = self.preferences
        method = ('preset' if self.preset_radio.isChecked() else 'file' if self.file_radio.isChecked()
                  else 'existing' if self.existing_radio.isChecked() else 'manual')
        prefs.setValue('method', method)
        prefs.setValue('manual_codes', self.manual_edit.toPlainText())
        prefs.setValue('stock_file', self.file_edit.text().strip())
        prefs.setValue('presets', ','.join(k for k, c in self.preset_checks.items() if c.isChecked()))
        prefs.setValue('refresh', self.refresh_combo.currentData())
        prefs.setValue('workers', self.workers_spin.value())
        for period, (check, start, _end) in self.period_widgets.items():
            prefs.setValue(f'period_{period}', 'true' if check.isChecked() else 'false')
            common.save_start_date(prefs, f'start_{period}', start)
        for key, check in self.adjustment_checks.items():
            prefs.setValue(f'adj_{key}', 'true' if check.isChecked() else 'false')
        prefs.setValue('benchmark', 'true' if self.benchmark_check.isChecked() else 'false')
        prefs.sync()
        self._save_client_path()

    # ------------------------------------------------------------------ 浏览
    def _refresh_client_path(self):
        """客户端目录：窗口里填写的优先，其次软件设置里记住的，都没有时自动识别正在运行的通达信客户端。"""
        import kh_settings
        path = self.client_edit.text().strip() or str(kh_settings.get('tdx_client_path', '') or '')
        if not path:
            from .tdx_common import detect_running_tdx_client_dir
            try:
                path = detect_running_tdx_client_dir() or ''
            except Exception:
                path = ''
            self._client_auto_detected = bool(path)
        self.client_edit.setText(path)
        if getattr(self, '_client_auto_detected', False):
            self.client_state_label.setText('客户端状态：已自动识别正在运行的通达信客户端')

    def _save_client_path(self):
        import kh_settings
        path = self.client_edit.text().strip()
        if path and path != str(kh_settings.get('tdx_client_path', '') or ''):
            try:
                kh_settings.set_value('tdx_client_path', path)
            except Exception:
                pass

    def _apply_client_texts(self):
        self.setWindowTitle('从tdx客户端导入数据 · 官方 tqcenter')
        self.minute_hint.setText(MINUTE_HINT_CLIENT)
        if not getattr(self, '_client_auto_detected', False):
            self.client_state_label.setText('客户端状态：未检测')
        self._refresh_client_path()

    def _browse_file(self):
        path = QFileDialog.getOpenFileName(self, '选择股票列表文件', '', 'CSV/TXT (*.csv *.txt);;全部文件 (*)')[0]
        if path:
            self.file_edit.setText(path)

    def _open_path(self, path):
        if path and Path(path).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _on_method_changed(self):
        self.preset_frame.setVisible(self.preset_radio.isChecked())
        self.file_frame.setVisible(self.file_radio.isChecked())
        self.manual_frame.setVisible(self.manual_radio.isChecked())

    # ------------------------------------------------------------------ 参数
    def get_stock_list(self):
        codes = []
        if self.preset_radio.isChecked():
            legacy = [os.path.join(os.path.dirname(os.path.dirname(__file__)), 'stock_lists')]
            for key, check in self.preset_checks.items():
                if check.isChecked():
                    path = _resolve_preset_stock_pool_file(PRESET_FILES[key], legacy)
                    if not path:
                        raise TdxError('INVALID_REQUEST', f'找不到预设板块股票池文件：{PRESET_FILES[key]}')
                    codes.extend(read_stock_file(path))
        elif self.file_radio.isChecked():
            path = self.file_edit.text().strip()
            if not path or not Path(path).is_file():
                raise TdxError('INVALID_REQUEST', '股票列表文件不存在')
            codes = read_stock_file(path)
        elif self.existing_radio.isChecked():
            root = Path(self.root_edit.text().strip())
            for market in ('SH', 'SZ'):
                codes.extend(f'{p.stem}.{market}' for p in (root / market).glob('*.db')
                             if len(p.stem) == 6 and p.stem.isdigit())
            codes = [c for c in codes if c != '000300.SH']  # 基准单独补
        else:
            codes = common.split_manual_codes(self.manual_edit.toPlainText())
        result = []
        for code in codes:
            try:
                result.append(normalize_code(code))
            except Exception:
                result.append(str(code).strip().upper())
        result = list(dict.fromkeys(result))
        if self.manual_radio.isChecked():
            try:
                common.check_manual_codes(result)
            except common.InvalidManualCodes as exc:
                raise TdxError('INVALID_REQUEST', str(exc))
        return result

    def selection(self):
        periods = [(p, s.date().toString('yyyyMMdd'), e.date().toString('yyyyMMdd'))
                   for p, (c, s, e) in self.period_widgets.items()
                   if c.isChecked()]
        if not periods:
            raise TdxError('INVALID_REQUEST', '请至少选择一个周期')
        if any(start > end for _, start, end in periods):
            raise TdxError('INVALID_RANGE', '开始日期不能晚于结束日期')
        return periods, ['none'] + [a for a, c in self.adjustment_checks.items() if c.isChecked()]

    def build_plans(self, stocks=None, *, benchmark=None):
        """按日期区间分组生成服务层参数：同一区间的周期一起跑，基准日线只补一次。"""
        periods, adjustments = self.selection()
        stocks = self.get_stock_list() if stocks is None else list(stocks)
        if not stocks:
            raise TdxError('INVALID_REQUEST', '请先选择股票（预设板块、文件、手动输入或目录中已有证券）')
        supported, self._unsupported = split_supported(stocks, [p for p, _, _ in periods])
        if not supported:
            raise TdxError('INVALID_REQUEST', '所选代码都不在通达信客户端支持范围（沪深股票/ETF、指数日线）')
        groups = {}
        for period, start, end in periods:
            groups.setdefault((start, end), []).append(period)
        want_benchmark = self.benchmark_check.isChecked() if benchmark is None else benchmark
        plans, benchmark_done = [], not want_benchmark
        for (start, end), group in groups.items():
            # 指数只开放日线：日线和分钟线同区间时拆成两组，各自只带能导入的代码
            buckets = {}
            for period in group:
                group_codes = supported_for_periods(supported, [period])
                if group_codes:
                    buckets.setdefault(tuple(group_codes), []).append(period)
            for group_codes, sub_group in buckets.items():
                plans.append(self._plan(list(group_codes), sub_group, start, end, adjustments, benchmark_done))
                benchmark_done = True
        return plans

    def _plan(self, codes, group, start, end, adjustments, benchmark_done):
        from .tdx_service import build_options, validate_options
        options = build_options(stocks=codes, periods=group, adjustments=adjustments,
                                client_path=self.client_edit.text().strip(), data_root=self.root_edit.text().strip(),
                                start=start, end=end, skip_benchmark=benchmark_done,
                                refresh=self.refresh_combo.currentData(), force=self.force_check.isChecked(),
                                full_adjustment=self.full_adjust_check.isChecked(), workers=self.workers_spin.value())
        return validate_options(options), f"{'/'.join(group)}：{options['start']}–{options['end']}"

    def build_options(self):
        """兼容旧调用：返回第一组参数。"""
        return self.build_plans()[0][0]

    # ------------------------------------------------------------------ 运行
    def start(self, *, probe=False, plans=None):
        if self.is_import_running():
            return
        self._refresh_client_path()
        try:
            if probe:
                plans = [(dict(mode='client', client_path=self.client_edit.text().strip()), '测试连接')]
            elif plans is None:
                plans = self.build_plans()
                self._resuming = False
        except Exception as exc:
            code = getattr(exc, 'code', '')
            message = friendly_error(code, str(exc).split(': ', 1)[-1])
            self._set_text(self.status_label, '参数检查失败：' + message)
            self._log(message)
            return
        if not probe:
            # 写库前让数据管理器释放只读连接并锁住浏览，结束后恢复
            owner = self.parent()
            if owner is not None and hasattr(owner, '_prepare_tdx_import'):
                if not owner._prepare_tdx_import(self.root_edit.text().strip()):
                    return
                self._prepared_root = self.root_edit.text().strip()
        self._save_preferences()
        self.last_result = None
        if not probe:
            import uuid
            batch = uuid.uuid4().hex[:12]
            plans = [(dict(options, dialog_batch=batch), label) for options, label in plans]
            self._last_plans = plans
            self.results.setRowCount(0)
            self._set_text(self.summary_label, '运行中：每完成一项在下表追加一行，结束后在这里汇总')
            for code, period, reason in self._unsupported:
                self._add_row(code, period, 'unsupported', '', '', '', reason)
            if self._unsupported:
                self._log(f'{len(self._unsupported)} 项（代码/周期）不在支持范围，已列在结果中并跳过。')
        self.thread = TdxImportThread(plans, self, probe=probe)
        self.thread.log.connect(self._log)
        self.thread.progress_event.connect(self._progress)
        self.thread.result_ready.connect(self._result)
        self.thread.finished.connect(self._finished)
        self._set_running(True)
        self._started_at = time.monotonic()
        self.progress_bar.setRange(0, 0)
        self._set_text(self.status_label, '正在测试连接…' if probe else '正在导入…')
        self.eta_label.setText('预计剩余：--')
        self.thread.start()

    def _set_text(self, label, text):
        """自动换行标签在滚动区内不会自动长高：按当前宽度算好高度，避免文字被裁切。"""
        # 2026-12-09 第五轮：任务记录路径是一长串没有空格的字符，标签没法折行，把整个窗口撑宽、
        # 出现横向滚动条，右半边被挤出可视区。反斜杠后加零宽空格，让路径可以在目录处折行。
        text = str(text).replace('\\', '\\\u200b')
        label.setText(text)
        width = label.width() if label.width() > 50 else max(200, self.width() - 160)
        label.setMinimumHeight(label.heightForWidth(width))

    def _set_running(self, running):
        for group in self._input_groups:
            group.setEnabled(not running)
        self.start_btn.setEnabled(not running)
        self.test_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.retry_btn.setEnabled(not running)
        self.resume_btn.setEnabled(not running)

    def _log(self, message):
        self.log_edit.append(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")

    def _progress(self, event):
        total, index = max(1, int(event.get('total') or 1)), int(event.get('index') or 0)
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(min(index, total))
        if event.get('phase') == 'start':
            self._set_text(self.status_label, f"正在导入 {event['stock']} / {event['period']}（{index + 1}/{total}）")
        elif event.get('task'):
            self._add_task_row(event['task'])
        elif event.get('ledger_skipped'):
            # 2026-12-09：下载记录显示已完整、没有取数的项也列出来，不让所选证券在结果表里“消失”
            self._add_row(event.get('stock', ''), event.get('period', ''), 'up_to_date', '', '', '',
                          '下载记录显示所选区间已完整，未取数（要重取请勾“强制覆写”）')
        if self._started_at and index:
            elapsed = time.monotonic() - self._started_at
            remain = elapsed / index * (total - index)
            self.eta_label.setText(f'已用 {self._fmt(elapsed)}，预计剩余 {self._fmt(remain)}')

    @staticmethod
    def _fmt(seconds):
        seconds = int(max(0, seconds))
        return f'{seconds // 60} 分 {seconds % 60} 秒' if seconds >= 60 else f'{seconds} 秒'

    def _add_task_row(self, task):
        status = task.get('status', '')
        note = ''
        if status == 'failed':
            note = friendly_error(task.get('code'), task.get('error', ''))
            if task.get('code') not in (None, '') and task.get('error') and task['code'] not in note:
                note += f"（{task['code']}）"
        elif status == 'skipped':
            note = (MINUTE_EMPTY_HINT if task.get('period') in ('1m', '5m') else
                    'tdx返回 0 条（不判定停牌或缺失），未重试')
        elif task.get('coverage_note'):
            note = task['coverage_note']
        elif task.get('unit_outliers'):
            note = f"{len(task['unit_outliers'])} 根源数据量额与价格量级不符，按原值保存：{task['unit_outliers'][0]}"
        if task.get('benchmark'):
            note = ('基准日线；' + note) if note else '基准日线'
        span = f"{task.get('start', '')}–{task.get('end', '')}" if task.get('start') else ''
        if self._merge_completed_row(task, status, note):
            return
        self._add_row(task.get('stock', ''), task.get('period', ''), status, span,
                      task.get('written', ''), task.get('unchanged', ''), note)

    def _merge_completed_row(self, task, status, note):
        """同一证券/周期分段完成（如指数日线按年取数）时合并成一行：区间取首尾、条数相加。

        2026-12-09 第三轮实测：指数日线 10 年在结果表里占 11 行，其他股票只占 1 行。
        """
        if status != 'completed' or note.replace('基准日线', '').strip('；') or not task.get('start'):
            return False
        stock, period = task.get('stock', ''), task.get('period', '')
        for row in range(self.results.rowCount() - 1, -1, -1):
            data = self.results.item(row, 0).data(Qt.UserRole) or {}
            if (data.get('stock'), data.get('period'), data.get('status')) != (stock, period, 'completed'):
                continue
            if self.results.item(row, 5).text() != note:
                return False
            first = self.results.item(row, 2).text().split('–')[0]
            span = f"{min(first, str(task['start']))}–{max(self.results.item(row, 2).text().split('–')[-1], str(task.get('end', '')))}"

            def add(col, value):
                old = self.results.item(row, col).text()
                if value in (None, '') and old == '':
                    return ''
                return str(int(float(old or 0)) + int(float(value or 0)))
            for col, value in ((2, span), (3, add(3, task.get('written'))), (4, add(4, task.get('unchanged')))):
                self.results.item(row, col).setText(value)
                self.results.item(row, col).setToolTip(value)
            return True
        return False

    def _add_row(self, stock, period, status, span, written, unchanged, note):
        row = self.results.rowCount()
        self.results.insertRow(row)
        values = [f'{stock} / {period}', STATUS_TEXT.get(status, status), span,
                  '' if written in (None, '') else str(written), '' if unchanged in (None, '') else str(unchanged), note]
        colors = {'failed': '#ff6b6b', 'skipped': '#e0b050', 'unsupported': '#999999', 'cancelled': '#e0b050',
                  'completed': '#7ed27e', 'up_to_date': '#7ed27e'}
        for col, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setData(Qt.UserRole, dict(stock=stock, period=period, status=status))
            if col == 1 and status in colors:
                item.setForeground(QColor(colors[status]))
            item.setToolTip(value)
            self.results.setItem(row, col, item)
        self._filter_results()

    def _filter_results(self):
        only = self.only_problem_check.isChecked()
        for row in range(self.results.rowCount()):
            data = self.results.item(row, 0).data(Qt.UserRole) or {}
            self.results.setRowHidden(row, only and data.get('status') not in ('failed', 'skipped', 'unsupported'))

    def failed_items(self):
        items = []
        for row in range(self.results.rowCount()):
            data = self.results.item(row, 0).data(Qt.UserRole) or {}
            if data.get('status') == 'failed':
                items.append((data['stock'], data['period'], self.results.item(row, 5).text()))
        return items

    def _result(self, result):
        self.last_result = result
        status = result.get('status')
        if status == 'probe_completed':
            env = result.get('environment') or {}
            text = (f"连接正常：SDK {env.get('sdk_version', '?')}，客户端运行中，"
                    f"平安银行日线样本 {result.get('rows', 0)} 条；未写入行情库")
            self._set_text(self.client_state_label, '客户端状态：' + text)
            self._set_text(self.status_label, text)
            return
        if result.get('friendly'):
            self._set_text(self.client_state_label, '客户端状态：' + result['friendly'])
            self._set_text(self.status_label, '未开始或已中止：' + result['friendly'])
            self._set_text(self.summary_label, result['friendly'])
            # 没开始就被拦下（客户端忙、未启动等）：进度条清空，不显示成 100%
            self.progress_bar.setRange(0, 1)
            self.progress_bar.reset()
            return
        root = (self._last_plans or [({}, '')])[0][0].get('data_root')
        try:
            if status == 'cancelled':
                save_pending_plans(root, result.get('pending_plans') or [])
            elif self._resuming:
                save_pending_plans(root, [])  # 恢复的各组都已跑完
        except OSError as exc:
            self._log(f'未能记录未开始的周期组：{exc}')
        if status != 'cancelled' and self.progress_bar.maximum() > 0:
            self.progress_bar.setValue(self.progress_bar.maximum())
        if self._started_at:
            self.eta_label.setText(f'用时 {self._fmt(time.monotonic() - self._started_at)}')
        summary = (f"写入/补齐 {result.get('written', 0)}，已有一致 {result.get('unchanged', 0)}，"
                   + (f"已是最新 {result['ledger_skipped']} 项，" if result.get('ledger_skipped') else '')
                   + f"空返回 {result.get('skipped', 0)}，失败 {result.get('failed', 0)}，"
                   f"不支持 {len(self._unsupported)}")
        if status == 'cancelled':
            text = '已停止：已提交数据和任务记录保留，可“恢复上次进度”。' + summary
        elif result.get('ok'):
            text = ('完成（有空返回）：' if status == 'completed_with_skips' else '完成：') + summary
        else:
            text = '部分失败：' + summary + '。失败原因见结果表，可“重试失败项”。'
        self._set_text(self.status_label, text)
        self._set_text(self.summary_label, text + (f"\n任务记录：{result['manifest']}" if result.get('manifest') else ''))
        if result.get('manifest'):
            self._log('任务记录：' + result['manifest'])
        self.report_btn.setEnabled(bool(result.get('manifest')))
        has_failed = bool(self.failed_items())
        self.retry_btn.setVisible(has_failed)
        self.copy_failed_btn.setVisible(has_failed)
        from .tdx_common import minute_empty_needs_download_hint
        if minute_empty_needs_download_hint(result.get('tasks', [])):
            self._log(MINUTE_EMPTY_HINT)

    def _finished(self):
        self._set_running(False)
        if self.progress_bar.maximum() == 0:
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
        finished_thread, self.thread = self.thread, None
        if finished_thread:
            finished_thread.deleteLater()
        root, self._prepared_root = getattr(self, '_prepared_root', None), None
        owner = self.parent()
        if root is not None and owner is not None and hasattr(owner, '_finish_tdx_import'):
            owner._finish_tdx_import(root)
        self._check_resume()
        if self._close_after_stop:
            self.close()

    def stop(self):
        if self.thread is not None:
            self.thread.stop()
            self.stop_btn.setEnabled(False)
            self._set_text(self.status_label, '正在停止，等待当前事务安全收尾…')

    def stop_import(self):
        self.stop()

    def start_import(self):
        self.start()

    def retry_failed(self):
        failed = self.failed_items()
        if not failed or self.is_import_running():
            return
        stocks = list(dict.fromkeys(stock for stock, _, _ in failed))
        try:
            periods = {p for _, p, _ in failed}
            for period, (check, _, _) in self.period_widgets.items():
                check.setChecked(period in periods)
            # 只重试失败项：基准日线本身没失败就不再重跑（10 年基准会白白重查一遍）
            others = [s for s in stocks if s != '000300.SH']
            plans = (self.build_plans(stocks=others, benchmark='000300.SH' in stocks) if others
                     else self.build_plans(stocks=stocks, benchmark=False))
        except Exception as exc:
            self._set_text(self.status_label, '重试参数检查失败：' + friendly_error(getattr(exc, 'code', ''), exc))
            return
        self._log(f'重试失败项：{len(stocks)} 只证券，周期 {"/".join(sorted(periods))}')
        self.start(plans=plans)

    def copy_failed(self):
        lines = [f'{stock}\t{period}\t{reason}' for stock, period, reason in self.failed_items()]
        QApplication.clipboard().setText('\n'.join(lines))
        self._log(f'已复制 {len(lines)} 条失败清单到剪贴板')

    def open_report(self):
        manifest = (self.last_result or {}).get('manifest')
        if manifest:
            self._open_path(str(Path(manifest).parent))

    # ------------------------------------------------------------------ 断点续传
    def _check_resume(self):
        root = self.root_edit.text().strip()
        found_all = []
        if root and not self.is_import_running():
            try:
                validate_target_root(root)
                found_all = unfinished_manifests(root)
            except Exception:
                found_all = []
        pending = []
        if root and not self.is_import_running():
            try:
                validate_target_root(root)
                pending = load_pending_plans(root)
            except Exception:
                pending = []
        self._pending_plans = pending
        later = (f"另有 {len(pending)} 组周期（{'、'.join('/'.join(o.get('periods', [])) for o, _ in pending)}）"
                 f"尚未开始，恢复时一并导入。") if pending else ''
        last = getattr(self, 'last_result', None) or {}
        last_manifests = list(last.get('manifests') or ([last['manifest']] if last.get('manifest') else []))
        if last_manifests and not self.retry_btn.isHidden():
            # 2026-12-09：刚跑完、结果表里就有失败项时，“重试失败项”已经覆盖这次跑过的各组，不再同时弹“发现未完成任务”
            same = {os.path.normcase(str(Path(m).resolve())) for m in last_manifests}
            found_all = [(path, data) for path, data in found_all
                         if not (data.get('status') == 'partial_failure'
                                 and os.path.normcase(str(Path(path).resolve())) in same)]
        self._resume_paths = [path for path, _ in found_all]
        self._resume_path = self._resume_paths[0] if self._resume_paths else None
        if found_all:
            from .tdx_service import completed_units
            parts = []
            for path, data in reversed(found_all):  # 按导入顺序（旧到新）列出
                options = data.get('options', {})
                done = len(completed_units(data) | {tuple(x) for x in options.get('resume_done') or []})
                parts.append(
                    f"{len(options.get('stocks', []))} 只 × {'/'.join(options.get('periods', []))}，"
                    f"{options.get('start')}–{options.get('end')}，"
                    f"{STATUS_TEXT.get(data.get('status'), data.get('status'))}，已完成 {done} 项")
            head = (f"发现未完成任务（{Path(self._resume_path).parent.name[:8]}）：" if len(parts) == 1
                    else f"发现 {len(parts)} 组未完成任务：")
            self.resume_label.setText(
                head + '；'.join(parts) + "（证券×周期）。恢复时跳过已完成的，只补其余部分。" + later)
            self.resume_row.show()
        elif pending:
            self.resume_label.setText('上次导入被停止：' + later)
            self.resume_row.show()
        else:
            self.resume_row.hide()

    def resume_import(self):
        resume_paths = list(getattr(self, '_resume_paths', None) or ([self._resume_path] if self._resume_path else []))
        if not (resume_paths or self._pending_plans) or self.is_import_running():
            return
        from .tdx_service import resume_options, validate_options
        plans = []
        try:
            for path in reversed(resume_paths):  # 旧到新，与原来的导入顺序一致
                options = validate_options(resume_options(path))
                validate_target_root(options['data_root'])
                plans.append((options, f"恢复 {'/'.join(options.get('periods', []))}：{options['start']}–{options['end']}"))
            for options, label in self._pending_plans:
                validate_target_root(options.get('data_root'))
                plans.append((options, label or f"{'/'.join(options.get('periods', []))}：{options.get('start')}–{options.get('end')}"))
        except Exception as exc:
            self._set_text(self.status_label, '无法恢复：' + friendly_error(getattr(exc, 'code', ''), exc))
            return
        self._unsupported = []
        self._log(f'恢复任务：{len(resume_paths)} 份未完成记录' + ('、上次未开始的周期组' if self._pending_plans else '')
                  + f'（共 {len(plans)} 组）')
        self._resuming = True
        self.start(plans=plans)

    # ------------------------------------------------------------------ 关闭
    def is_import_running(self):
        # run() 返回到 finished 送达之间也视为运行中。
        return self.thread is not None

    def request_close_after_stop(self):
        self._close_after_stop = True
        self.close()

    def apply_ui_scale(self, scale=None):
        common.apply_dialog_scale(self, self._base_style_raw, scale)

    def closeEvent(self, event):
        if self.is_import_running():
            # 2026-12-09：与 BaoStock / 统一下载一致，用户点 × 时先确认；主窗口统一收尾时已置位，不再询问
            if not self._close_after_stop:
                answer = QMessageBox.question(
                    self, '确认关闭',
                    '导入正在进行，确定要停止并关闭吗？\n'
                    '已写入的数据和任务记录会保留，下次打开可“恢复上次进度”。',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    event.ignore()
                    return
                self._close_after_stop = True
            if self.is_import_running():
                self.stop()
                event.ignore()
                return
            # 确认框弹着时导入恰好结束：不再等“结束后关闭”的回调（它已经错过），直接关
        try:
            self._save_preferences()
        except Exception:
            pass
        super().closeEvent(event)
