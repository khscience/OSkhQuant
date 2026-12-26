"""数据管理器各“数据导入”窗口共用的界面规范与部件（2026-11-14 统一）。

各数据源的导入窗口原先各写一份样式、尺寸、预设板块、默认日期、进度/剩余时间格式和文案，看起来割裂。这里集中定义共性部分：

- 窗口尺寸档、深色样式表、深色标题栏、字号缩放；
- 预设板块（同一份 13 项、同一顺序、每行 4 个；数据源不支持的项置灰并说明原因）；
- 默认日期（结束日 = 最近已收盘交易日；1d 10 年、1m 1 个月、5m 1 年、tick 1 个月）；
- 进度条格式与“已用 / 预计剩余”文案；
- 统一的分组标题、按钮文案、价格字段叫法；
- 滚动区 + 固定底部按钮栏的骨架；回车不触发按钮；
- 界面选项记忆（股票池方式、预设、手动代码、文件、周期、开始日期、复权）。

数据源特有的部分（客户端目录等）仍由各窗口自己实现。开源版目前只有通达信导入窗口使用本模块。
"""
from __future__ import annotations

from datetime import datetime
import re

from PyQt5.QtCore import QDate, QEvent, QObject, QTimer
from PyQt5.QtGui import QFont, QTextCursor
from PyQt5.QtWidgets import (QAbstractScrollArea, QApplication, QHeaderView, QCheckBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
                             QLineEdit, QPlainTextEdit, QPushButton, QRadioButton, QScrollArea, QSizePolicy,
                             QStackedWidget, QTextEdit, QVBoxLayout, QWidget, QTabBar, QComboBox,
                             QAbstractSpinBox, QAbstractItemView)
from khTz import cn_now  # 按北京时间判断今天和收盘（2026-12-25）

# ------------------------------------------------------------------ 尺寸
# 左右两栏排布（arrange_two_columns）后的尺寸档。软件不用 Qt 高 DPI 缩放，尺寸是物理像素：
# 1080p 屏（字号倍率 1.0）可用区约 1920×1040，1360×900 放得下全部内容。字号随屏幕放大
# （2K 1.4、4K 1.8）时内容变高，窗口首次显示时按内容再长高/加宽（fit_to_content），
# 以屏幕可用区为上限；仍放不下时滚动区兜底。
DEFAULT_SIZE = (1360, 900)
MINIMUM_SIZE = (1100, 640)
# 竖放的屏幕（如 1080×1920）放不下两栏：保持原来的单栏，窗口按屏幕高度拉高
TWO_COLUMN_MIN_SCREEN_WIDTH = 1400
SINGLE_COLUMN_SIZE = (880, 1400)
SINGLE_COLUMN_MINIMUM = (820, 640)


def apply_standard_geometry(dialog, *, default=DEFAULT_SIZE, minimum=MINIMUM_SIZE):
    """所有导入窗口同一尺寸档：最小 1100×640，初始 1360×900（不超过屏幕可用区域）。"""
    width, height = default
    # 字号放大（2K 1.4、4K 1.8）时内容变宽：默认宽度跟着放大，否则右栏日志被挤窄（高度由 fit_to_content 按需长）
    scale = float(getattr(dialog, 'font_scale', 0) or 1.0)
    if scale > 1.0:
        width = int(round(width * scale * 0.85))
    area = _screen_area(dialog)
    if area is not None and area.width() > 320 and area.height() > 240:
        # 2026-12-09 第三轮实测：小屏（如 1366×768 开 125% 缩放，可用约 1093×614）时最小尺寸本身就比屏幕大，
        # 底部“开始/关闭”按钮被推出屏幕；最小尺寸也以屏幕可用区为上限（与统一下载/维护窗口一致），内容靠滚动区兜底
        minimum = (min(minimum[0], max(640, area.width() - 40)), min(minimum[1], max(480, area.height() - 60)))
    dialog.setMinimumSize(*minimum)
    if area is not None:
        width = min(width, max(minimum[0], area.width() - 40))
        height = min(height, max(minimum[1], area.height() - 60))
    dialog.resize(width, height)


def pin_stretch_group_minimums(dialog):
    """右栏结果/日志分组：显式最小高度 = 当前字号下内容所需最小高度。

    组里有自动换行文字时 Qt 按“宽度求高度”排版，会把分组压到比内容还矮，结果表和日志框重叠；
    显式最小高度能挡住这种压缩。字号缩放之后（首次显示时）调用。
    """
    line = dialog.fontMetrics().lineSpacing()
    for group in dialog.findChildren(QGroupBox):
        if group.title() == GROUP_STOCKS:
            # 手动输入代码框原先限高 80–100 像素，字号放大后只剩两行、提示文字被截：限高随字号放到 4 行
            for box in group.findChildren(QTextEdit):
                base = box.property('kh_base_max_height')
                if base is None:
                    base = box.maximumHeight()
                    box.setProperty('kh_base_max_height', base)
                if int(base) < 16777215:
                    box.setMaximumHeight(max(int(base), line * 4 + 16))
            continue
        if group.title() in (GROUP_RESULTS, GROUP_LOG):
            # 框内日志/表格至少能看到 5 行：原定的像素最小高度在字号放大后只剩一两行
            for box in group.findChildren(QAbstractScrollArea):
                # 表格的表头本身也是滚动区：不能给它设 5 行最小高度，否则表头被撑高、数据区只剩一行
                if isinstance(box, QHeaderView):
                    continue
                base = box.property('kh_base_min_height')
                if base is None:
                    base = box.minimumHeight()
                    box.setProperty('kh_base_min_height', base)
                box.setMinimumHeight(max(int(base), line * 5 + 12))
            group.setMinimumHeight(0)
            if group.layout() is not None:  # 框内最小高度刚改过：清掉布局缓存再取分组所需高度
                group.layout().invalidate()
            group.setMinimumHeight(group.minimumSizeHint().height())


def fit_to_content(dialog):
    """按滚动区内容（含未显示的页签）把窗口长高/加宽到不需要滚动条，不超出屏幕可用区。"""
    pin_stretch_group_minimums(dialog)
    dialog._kh_auto_size = dialog.size()
    if dialog.layout() is not None:
        dialog.layout().activate()
    scrolls = [s for s in dialog.findChildren(QScrollArea) if s.widget() is not None]
    # 各页签的滚动区同样大小；未显示页签的几何可能尚未更新，统一按当前可见的那个算可用空间
    visible = [s.maximumViewportSize() for s in scrolls if s.isVisible()]
    if not visible:
        return
    room_w = max(size.width() for size in visible)
    room_h = max(size.height() for size in visible)
    need_h = need_w = 0
    for scroll in scrolls:
        content = scroll.widget()
        hint = content.minimumSizeHint()
        need_h = max(need_h, hint.height() - room_h)
        need_w = max(need_w, hint.width() - room_w)
    screen = QApplication.screenAt(dialog.frameGeometry().center()) or QApplication.primaryScreen()
    area = screen.availableGeometry() if screen is not None else None
    frame = dialog.frameGeometry()
    extra_w, extra_h = frame.width() - dialog.width(), frame.height() - dialog.height()
    # 2026-12-10：最小宽度不小于内容所需（大字号下两栏内容比 1100 宽，拖到最小时出横向滚动条），以屏幕可用宽度为上限
    min_w = dialog.width() + need_w + 4
    if area is not None:
        min_w = min(min_w, area.width() - extra_w)
    if min_w > dialog.minimumWidth():
        dialog.setMinimumWidth(min_w)
    if need_h <= 0 and need_w <= 0:
        return
    width = dialog.width() + max(need_w, 0) + (4 if need_w > 0 else 0)
    height = dialog.height() + max(need_h, 0) + (4 if need_h > 0 else 0)
    if area is not None:
        width = min(width, area.width() - extra_w)
        height = min(height, area.height() - extra_h)
    dialog.resize(width, height)
    dialog._kh_auto_size = dialog.size()
    if area is not None:  # 长高后仍整体留在屏幕内
        frame = dialog.frameGeometry()
        x = min(max(frame.x(), area.left()), area.right() - frame.width() + 1)
        y = min(max(frame.y(), area.top()), area.bottom() - frame.height() + 1)
        dialog.move(x, y)


def _later(owner, func):
    """下一轮事件循环再执行；计时器挂在窗口上，窗口先关闭销毁则自动取消（不会对已销毁窗口操作而崩溃）。"""
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.timeout.connect(func)
    timer.timeout.connect(timer.deleteLater)
    timer.start(0)


def _scrollbar_showing(dialog):
    return any(s.isVisible() and s.verticalScrollBar().isVisible() for s in dialog.findChildren(QScrollArea))


def _grow_until_no_scrollbar(dialog, steps=12):
    """自动换行的说明文字按宽度变高，最小尺寸提示估不准：滚动条还在就再长一点，直到消失或到屏幕上限。"""
    try:
        if steps <= 0 or not dialog.isVisible() or not _scrollbar_showing(dialog):
            return
        screen = QApplication.screenAt(dialog.frameGeometry().center()) or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        limit = area.height() - (dialog.frameGeometry().height() - dialog.height())
        if dialog.height() >= limit:
            return
        dialog.resize(dialog.width(), min(limit, dialog.height() + 24))
        dialog._kh_auto_size = dialog.size()
        frame = dialog.frameGeometry()
        if frame.bottom() > area.bottom():
            dialog.move(frame.x(), max(area.top(), area.bottom() - frame.height() + 1))
        _later(dialog, lambda: _grow_until_no_scrollbar(dialog, steps - 1))
    except RuntimeError:  # 窗口已销毁
        pass


class _FitOnFirstShow(QObject):
    """首次显示时按内容调整窗口；之后软件设置里改字号（字体/样式变化）时再调整一次。"""

    def __init__(self, dialog):
        super().__init__(dialog)  # 不另存窗口引用（会形成循环引用，窗口被垃圾回收延后、在随机时机销毁而崩溃）
        self._done = False
        self._pending = False
        self._growing = False

    def eventFilter(self, obj, event):
        kind = event.type()
        dialog = self.parent()
        if dialog is None:
            return False
        if obj is not dialog:
            # 滚动区的竖向滚动条出现了（排版晚到、后来显示的“恢复进度”行等）：窗口还能长就长到它消失
            # 只看“滚动条出现”这一个事件；其他事件（含窗口销毁过程中的）一律不碰窗口对象
            if kind != QEvent.Show or not self._done or self._growing:
                return False
            self._growing = True

            def grow():
                self._growing = False
                try:
                    # 用户自己拖小了窗口（尺寸已不是上次自动调整的结果）就不自作主张长回去
                    auto_size = getattr(dialog, '_kh_auto_size', None)
                    if auto_size is not None and dialog.size() != auto_size:
                        return
                    _grow_until_no_scrollbar(dialog)
                except RuntimeError:  # 窗口已销毁
                    pass
            _later(dialog, grow)
            return False
        if kind == QEvent.Show and not self._done:
            self._done = True
            self._schedule(obj)
        elif kind in (QEvent.FontChange, QEvent.StyleChange) and self._done and obj.isVisible():
            self._schedule(obj)
        return False

    def _schedule(self, dialog):
        if self._pending:  # 一次缩放会连发多个字体/样式事件，合并成一次
            return
        self._pending = True

        def run():
            self._pending = False
            _fit_if_alive(dialog)
        _later(dialog, run)


def _fit_if_alive(dialog):
    try:
        fit_to_content(dialog)
        _later(dialog, lambda: _grow_until_no_scrollbar(dialog))
    except RuntimeError:  # 窗口已销毁
        pass


# ------------------------------------------------------------------ 文案
GROUP_STOCKS = '股票池选择'
GROUP_PERIODS = '数据周期设置'
GROUP_PRICES = '价格字段（原始价为基础必存；复权价存放在附加列中）'
GROUP_PROGRESS = '进度信息'
GROUP_RESULTS = '结果汇总与失败清单'
GROUP_LOG = '执行日志'
START_TEXT = '开始导入'
STOP_TEXT = '停止'
CLOSE_TEXT = '关闭'
RETRY_TEXT = '重试失败项'
METHOD_PRESET, METHOD_FILE, METHOD_MANUAL, METHOD_EXISTING = '预设板块', '从文件导入', '手动输入', '保存目录中已有证券'
ADJ_LABELS = {'none': '原始价（必存）', 'front': '前复权', 'back': '后复权',
              'front_ratio': '等比前复权', 'back_ratio': '等比后复权'}
PERIOD_LABELS = {'1d': '日线 (1d)', '1m': '1分钟 (1m)', '5m': '5分钟 (5m)', 'tick': 'Tick'}
MANUAL_HINT = '输入代码（每行一个，或用空格、逗号、分号分隔；支持纯数字）：'
_CODE_SEPARATORS = re.compile(r'[\s,，;；、]+')


def split_manual_codes(text):
    """手动输入框的代码拆分：换行、空格、中英文逗号/分号、顿号都算分隔；保持顺序并去重。"""
    return list(dict.fromkeys(c for c in _CODE_SEPARATORS.split(text or '') if c))


_VALID_SECURITY_CODE = re.compile(r'^\d{6}\.(SH|SZ|BJ)$')


class InvalidManualCodes(ValueError):
    """手动输入里有格式不对的代码（如两行粘成一行的 000001.SZ000002）。"""

    def __init__(self, invalid):
        self.invalid = list(invalid)
        shown = '、'.join(self.invalid[:10])
        more = f' 等共 {len(self.invalid)} 个' if len(self.invalid) > 10 else ''
        super().__init__(
            f'以下代码格式不对：{shown}{more}。\n'
            '代码应为 6 位数字加 .SH / .SZ / .BJ（如 000001.SZ），也可只填 6 位数字；'
            '多个代码请换行或用空格、逗号分隔。请改正后再开始。'
        )


def check_manual_codes(codes):
    """2026-12-09：手动输入的代码规范化后逐个校验格式，有不合格的就整批不开始（抛 InvalidManualCodes）。

    以前不校验：两行代码粘成一行时会直接拿去请求，下载失败，还在数据目录留下
    ``SZ000002\\000001.db`` 这样的错误目录和空库。"""
    invalid = [str(c) for c in codes if not _VALID_SECURITY_CODE.match(str(c or ''))]
    if invalid:
        raise InvalidManualCodes(invalid)
    return list(codes)


FILE_PLACEHOLDER = '选择股票列表 CSV/TXT 文件（含“代码”列或首列为代码）'
FORCE_TEXT = '强制覆写已有数据（跳过增量检测，重新下载所选区间）'

# ------------------------------------------------------------------ 预设板块
STANDARD_PRESETS = [
    ('沪深A股', 'all_a'), ('上证A股', 'sh_a'), ('深证A股', 'sz_a'), ('沪深300', 'hs300'),
    ('上证50', 'sz50'), ('中证500', 'zz500'), ('创业板', 'cyb'), ('科创板', 'kcb'),
    ('沪深ETF', 'hs_etf'), ('沪深场内基金（含ETF/LOF）', 'hs_fund'), ('沪深转债', 'hs_convertible_bonds'),
    ('T0型ETF', 't0_etf'), ('常用指数', 'common_index'),
]
PRESET_FILES = {
    'all_a': '沪深A股_股票列表.csv', 'sh_a': '上证A股_股票列表.csv', 'sz_a': '深证A股_股票列表.csv',
    'hs300': '沪深300成分股_股票列表.csv', 'sz50': '上证50成分股_股票列表.csv', 'zz500': '中证500成分股_股票列表.csv',
    'cyb': '创业板_股票列表.csv', 'kcb': '科创板_股票列表.csv', 'hs_etf': '沪深ETF_成分股列表.csv',
    'hs_fund': '沪深基金_列表.csv', 'hs_convertible_bonds': '沪深转债_列表.csv', 't0_etf': 'T0型ETF.csv',
    'common_index': '指数_股票列表.csv',
}
PRESET_COLUMNS = 4


def build_preset_grid(checks, *, unsupported=None, default_checked=(), columns=PRESET_COLUMNS):
    """生成预设板块网格（同一份 13 项、同一顺序）。

    checks：调用方的 dict，按 key 填入 QCheckBox（保持各窗口原有的 preset_checks 属性）。
    unsupported：{key: 原因}，这些项置灰并在提示里说明，不从列表里删掉，保证各窗口布局一致。
    """
    unsupported = unsupported or {}
    frame = QFrame()
    grid = QGridLayout(frame)
    grid.setContentsMargins(0, 0, 0, 0)
    for index, (label, key) in enumerate(STANDARD_PRESETS):
        box = QCheckBox(label)
        if key in unsupported:
            box.setEnabled(False)
            box.setToolTip(unsupported[key])
        elif key in default_checked:
            box.setChecked(True)
        checks[key] = box
        grid.addWidget(box, index // columns, index % columns)
    return frame


# ------------------------------------------------------------------ 日期
CLOSE_HOUR = 16
DEFAULT_SPANS = {'1d': ('years', 10), '1m': ('months', 1), '5m': ('years', 1), 'tick': ('months', 1)}


def last_closed_qdate(now=None):
    """最近已收盘日：16:00 前为前一天，之后为当天（与命令行一致；非交易日由数据源返回为空）。"""
    now = now or cn_now()
    today = QDate(now.year, now.month, now.day)
    return today if now.hour >= CLOSE_HOUR else today.addDays(-1)


def default_start_qdate(period, end=None, spans=None):
    unit, amount = (spans or DEFAULT_SPANS).get(period, ('years', 1))
    end = end or last_closed_qdate()
    return end.addYears(-amount) if unit == 'years' else end.addMonths(-amount) if unit == 'months' else end.addDays(-amount)


DATE_FORMAT = 'yyyy-MM-dd'


def style_date_edit(edit, date=None):
    """日期框统一为 yyyy-MM-dd + 日历弹出（之前有的窗口显示“2016/11/14/星期一”）。"""
    edit.setCalendarPopup(True)
    edit.setDisplayFormat(DATE_FORMAT)
    if date is not None:
        edit.setDate(date)
    return edit


# ------------------------------------------------------------------ 进度
PROGRESS_FORMAT = '%v/%m (%p%)'


def fmt_duration(seconds):
    seconds = int(max(0, seconds or 0))
    if seconds >= 3600:
        return f'{seconds // 3600} 小时 {seconds % 3600 // 60} 分'
    return f'{seconds // 60} 分 {seconds % 60} 秒' if seconds >= 60 else f'{seconds} 秒'


def eta_text(elapsed, done, total):
    """统一的“已用 / 预计剩余”文案。done 为已完成项数。"""
    if not total or done <= 0:
        return f'已用 {fmt_duration(elapsed)}，预计剩余：计算中…' if elapsed else '预计剩余：--'
    remain = elapsed / done * max(0, total - done)
    return f'已用 {fmt_duration(elapsed)}，预计剩余 {fmt_duration(remain)}'


# ------------------------------------------------------------------ 样式与缩放
BASE_STYLE = """
    QDialog, QWidget { background-color: #333333; color: #e8e8e8; font-family: "Microsoft YaHei UI"; }
    QLabel { color: #e8e8e8; }
    QLineEdit, QTextEdit, QPlainTextEdit { background-color: #3c3c3c; color: #e8e8e8; border: 1px solid #555555;
                                           border-radius: 3px; padding: 5px; }
    QPushButton { background-color: #0078d4; color: #ffffff; border: none; border-radius: 4px; padding: 6px 14px;
                  font-family: "Microsoft YaHei UI"; font-weight: bold; font-size: 14px; }
    QPushButton:hover { background-color: #106ebe; }
    QPushButton:pressed { background-color: #005a9e; }
    QPushButton:disabled { background-color: #555555; color: #888888; }
    QPushButton[secondary="true"] { background-color: #3c3c3c; color: #ffffff; border: 1px solid #555555;
                                    font-weight: normal; padding: 6px 12px; }
    QPushButton[secondary="true"]:hover { background-color: #4a4a4a; border-color: #777777; }
    QPushButton[secondary="true"]:disabled { background-color: #2b2b2b; color: #666666; border-color: #3c3c3c; }
    QCheckBox, QRadioButton { color: #e8e8e8; }
    QCheckBox::indicator { width: 18px; height: 18px; border: 1px solid #8a8a8a; border-radius: 3px;
                           background-color: #3c3c3c; }
    QCheckBox::indicator:checked { background-color: #0078d4; border-color: #0078d4; }
    QCheckBox::indicator:disabled { background-color: #4a4a4a; }
    QCheckBox::indicator:checked:disabled { background-color: #2f6596; border-color: #2f6596; }
    QCheckBox:disabled, QRadioButton:disabled { color: #888888; }
    QRadioButton::indicator { width: 18px; height: 18px; border: 1px solid #8a8a8a; border-radius: 9px;
                              background-color: #3c3c3c; }
    QRadioButton::indicator:checked { background-color: #0078d4; border-color: #0078d4; }
    QGroupBox { border: 1px solid #555555; border-radius: 5px; margin-top: 10px; padding-top: 10px; color: #e8e8e8; }
    QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; }
    QProgressBar { background-color: #3c3c3c; border: 1px solid #555555; border-radius: 3px; text-align: center;
                   color: #e8e8e8; }
    QProgressBar::chunk { background-color: #0078d4; }
    QSpinBox, QDateEdit, QComboBox { background-color: #3c3c3c; color: #e8e8e8; border: 1px solid #555555;
                                     border-radius: 3px; padding: 4px; }
    QComboBox QAbstractItemView { background-color: #3c3c3c; color: #e8e8e8; }
    QTableWidget { background-color: #2b2b2b; color: #e8e8e8; gridline-color: #444444; }
    QHeaderView::section { background-color: #3c3c3c; color: #e8e8e8; border: 1px solid #555555; padding: 4px; }
    QTableCornerButton::section {
        background-color: #3c3c3c;
        border: none;
    }
    QTabWidget::pane { border: 1px solid #555555; }
    QTabBar::tab { background-color: #3c3c3c; color: #e8e8e8; padding: 6px 14px; }
    QTabBar::tab:selected { background-color: #0078d4; color: #ffffff; }
    QScrollArea { border: none; }
    QScrollBar:vertical { background: #2b2b2b; width: 12px; margin: 0; }
    QScrollBar::handle:vertical { background: #5a5a5a; min-height: 30px; border-radius: 5px; }
    QScrollBar::handle:vertical:hover { background: #707070; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
    QScrollBar:horizontal { background: #2b2b2b; height: 12px; margin: 0; }
    QScrollBar::handle:horizontal { background: #5a5a5a; min-width: 30px; border-radius: 5px; }
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
    QFrame { background-color: #333333; color: #e8e8e8; }
"""
NOTICE_STYLE = ('QLabel { color: #f0c36d; background-color: #3a3324; border: 1px solid #5c4b2a; '
                'border-radius: 4px; padding: 8px; font-size: 12px; }')
HINT_STYLE = 'color: #999999;'


_ARROW_ICON_PATHS = {}


def _arrow_scale(scale=None):
    """箭头图标的放大倍率：跟随界面字号倍率（高分屏上字号放大了，箭头也要跟着放大）。"""
    if scale:
        return max(0.75, float(scale))
    try:
        from khUiScale import get_ui_font_scale
        return max(0.75, float(get_ui_font_scale() or 1.0))
    except Exception:
        return 1.0


def arrow_icon_url(direction='down', color='#d0d0d0', scale=None, base=(10, 7)):
    """下拉框/数字框用的小三角图标（PNG，按需生成到临时目录）。

    2026-12-09：Qt 样式表不支持用 border 画三角（网页写法），之前下拉箭头显示成一条白杠，
    数字框的上下按钮是一块没箭头的灰条。
    2026-12-20（箭头显示成小白点）：Windows 高分屏上样式表里给箭头写 width/height 会被
    缩成三四个像素的小点。图标改为按界面倍率直接生成合适像素大小，样式表里不再写 width/height。
    """
    import os
    s = _arrow_scale(scale)
    w = max(6, int(round(base[0] * s)))
    h = max(4, int(round(base[1] * s)))
    key = (direction, color, w, h)
    path = _ARROW_ICON_PATHS.get(key)
    if path and os.path.isfile(path):
        return path.replace(os.sep, '/')
    try:
        import tempfile
        from PyQt5.QtCore import QPointF, Qt
        from PyQt5.QtGui import QColor, QPainter, QPixmap, QPolygonF
        tag = color.lstrip('#').lower()
        path = os.path.join(tempfile.gettempdir(), f'khquant_arrow_{direction}_{tag}_{w}x{h}.png')
        if not os.path.isfile(path):
            pm = QPixmap(w, h)
            pm.fill(Qt.transparent)
            painter = QPainter(pm)
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color))
            mx, my = w * 0.08, h * 0.12
            if direction == 'up':
                pts = [QPointF(mx, h - my), QPointF(w - mx, h - my), QPointF(w / 2.0, my)]
            else:
                pts = [QPointF(mx, my), QPointF(w - mx, my), QPointF(w / 2.0, h - my)]
            painter.drawPolygon(QPolygonF(pts))
            painter.end()
            pm.save(path, 'PNG')
        _ARROW_ICON_PATHS[key] = path
        return path.replace(os.sep, '/')
    except Exception:
        return ''


def arrow_stylesheet():
    """下拉框、日期框、数字框的箭头样式（深色主题）。"""
    down, up = arrow_icon_url('down'), arrow_icon_url('up')
    sdown, sup = arrow_icon_url('down', base=(8, 5)), arrow_icon_url('up', base=(8, 5))
    if not down or not up:
        return ''
    k = max(1.0, _arrow_scale())
    dd_w, sp_w = int(10 * k) + 6, int(8 * k) + 8
    return f"""
    QComboBox::drop-down, QDateEdit::drop-down {{ subcontrol-origin: padding; subcontrol-position: top right;
        width: {dd_w}px; border: none; border-left: 1px solid #555555; }}
    QComboBox::down-arrow, QDateEdit::down-arrow {{ image: url({down}); border: none; }}
    QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-origin: border; subcontrol-position: top right;
        width: {sp_w}px; border: none; border-left: 1px solid #555555; background-color: #4a4a4a; }}
    QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-origin: border; subcontrol-position: bottom right;
        width: {sp_w}px; border: none; border-left: 1px solid #555555; background-color: #4a4a4a; }}
    QSpinBox::up-button:hover, QSpinBox::down-button:hover,
    QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{ background-color: #5a5a5a; }}
    QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url({sup}); }}
    QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url({sdown}); }}
"""


def _checkmark_png_url(color_hex: str) -> str:
    """复选框选中对勾图标（2026-12-09：之前选中只是实心蓝块，看不出是勾选）。"""
    import os
    key = f"check:{color_hex}"
    cached = _ARROW_ICON_PATHS.get(key)
    if cached and os.path.isfile(cached):
        return cached.replace("\\", "/")
    try:
        import tempfile
        from PyQt5.QtCore import QPointF, Qt
        from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap

        tag = color_hex.lstrip("#").lower()
        out_path = os.path.join(tempfile.gettempdir(), f"khquant_check_{tag}.png")
        if not os.path.isfile(out_path):
            pm = QPixmap(32, 32)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing, True)
            pen = QPen(QColor(color_hex), 4.2)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            path = QPainterPath(QPointF(7.5, 16.5))
            path.lineTo(QPointF(13.5, 22.5))
            path.lineTo(QPointF(24.5, 10.0))
            p.drawPath(path)
            p.end()
            pm.save(out_path, "PNG")
        _ARROW_ICON_PATHS[key] = out_path
        return out_path.replace("\\", "/")
    except Exception:
        return ""


def _checkmark_rule():
    """选中的复选框画白色对勾（原先只是实心蓝块，和未选不好区分）；Qt 样式表不认内嵌的 svg，要用图片文件。"""
    url = _checkmark_png_url("#ffffff")
    return f"\n    QCheckBox::indicator:checked, QTableWidget::indicator:checked {{ image: url({url}); }}\n" if url else ""


def preferred_base_style():
    style = BASE_STYLE + arrow_stylesheet() + _checkmark_rule()
    try:
        from khUiScale import get_preferred_ui_font_family
        family = get_preferred_ui_font_family()
        if family and family != 'Microsoft YaHei UI':
            style = style.replace('"Microsoft YaHei UI"', f'"{family}"')
    except Exception:
        pass
    return style


def scale_stylesheet(style, scale):
    if not style:
        return style

    def repl(match):
        return f"font-size: {max(6, int(round(float(match.group(1)) * float(scale))))}{match.group(2)}"
    out = re.sub(r"font-size\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(px|pt)", repl, style, flags=re.IGNORECASE)
    # 复选 / 单选指示器随字号放大（原先固定 18px，1.4 倍下比文字小一圈）
    ind = max(14, int(round(18 * float(scale))))
    out = out.replace("width: 18px; height: 18px", f"width: {ind}px; height: {ind}px")
    return out.replace("border-radius: 9px;", f"border-radius: {ind // 2}px;")


def current_font_scale():
    try:
        from khUiScale import get_ui_font_scale
        return float(get_ui_font_scale())
    except Exception:
        return 1.0


def apply_dialog_scale(dialog, base_style, scale=None):
    """统一字号缩放：样式表里的 font-size 按比例换算，窗口和常用控件用 14×比例 像素字号。

    子控件可以用属性 ui_base_stylesheet（单独样式）和 ui_base_font_pt（单独字号）声明自己的基准。
    """
    scale = current_font_scale() if scale is None else float(scale)
    dialog.font_scale = scale
    if base_style:
        dialog.setStyleSheet(scale_stylesheet(base_style, scale))
    px = max(10, round(14 * scale))
    font = QFont(QApplication.font().family())
    font.setPixelSize(px)
    dialog.setFont(font)
    for child in dialog.findChildren(QWidget):
        try:
            base_ss = child.property('ui_base_stylesheet')
            if base_ss:
                child.setStyleSheet(scale_stylesheet(base_ss, scale))
                continue
            # 分组标题、页签、日期框、下拉框、数字框、表格原先只继承全局字体：单独打开数据管理器时不放大，
            # 与按钮/标签字号不一致。这里一并设成同一像素字号。
            if isinstance(child, (QPushButton, QLabel, QLineEdit, QTextEdit, QPlainTextEdit, QCheckBox, QRadioButton,
                                  QGroupBox, QTabBar, QComboBox, QAbstractSpinBox, QAbstractItemView, QHeaderView)):
                child_font = child.font()
                child_font.setPixelSize(px)
                child.setFont(child_font)
            base_pt = child.property('ui_base_font_pt')
            if base_pt:
                child_font = child.font()
                child_font.setPointSize(max(6, int(round(float(base_pt) * scale))))
                child.setFont(child_font)
        except Exception:
            continue
    return scale


def _normalize_single_code(token):
    """把 600000、sh.600000、600000.SH 统一成 600000.SH；不是证券代码返回 None。"""
    import re
    from duckdb_storage.viewer import _normalize_market_security_code
    text = str(token or "").strip().upper()
    if re.fullmatch(r"92\d{4}", text):
        return f"{text}.BJ"
    code = _normalize_market_security_code(text)
    return code if re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code) else None


def read_stock_code_file(path):
    """读取股票列表 CSV/TXT 文件（UTF-8-SIG / GB18030），优先匹配“代码/code”列并保序去重。

    Excel 存 CSV 时会把 000001 写成 1，“代码”列里不足 6 位的数字补回前导 0；
    本来就以 0 开头的没丢过 0（如港股 00700），不补。
    """
    import csv
    from pathlib import Path
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    try:
        content = p.read_bytes()
    except OSError:
        return []
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("gb18030", errors="replace")
    rows = list(csv.reader(text.splitlines()))
    if not rows:
        return []
    header = rows[0]
    code_index = next((i for i, c in enumerate(header) if "代码" in c or "code" in c.lower()), None)
    named = code_index is not None
    if named:
        rows = rows[1:]
    else:
        code_index = 0

    codes = []
    seen = set()
    for row in rows:
        if not row:
            continue
        candidates = []
        if len(row) > code_index and row[code_index].strip():
            code = row[code_index].strip()
            candidates.append(code.zfill(6) if named and code.isdigit() and code[0] != "0" else code)
        for cell in row[:2]:
            c = str(cell or "").strip()
            if c and c not in candidates:
                candidates.append(c)
        for cand in candidates:
            norm = _normalize_single_code(cand)
            if norm is not None:
                if norm not in seen:
                    seen.add(norm)
                    codes.append(norm)
                break
    return codes


def set_dark_titlebar(widget):
    try:
        import platform
        if platform.system() != 'Windows':
            return
        from ctypes import byref, c_int, sizeof, windll
        from ctypes.wintypes import DWORD
        windll.dwmapi.DwmSetWindowAttribute(int(widget.winId()), 20, byref(c_int(2)), sizeof(c_int))
        color = DWORD(0x333333)
        windll.dwmapi.DwmSetWindowAttribute(int(widget.winId()), 35, byref(color), sizeof(color))
    except Exception:
        pass


def disable_auto_default(dialog):
    """对话框里 QPushButton 默认 autoDefault：在输入框按回车会触发第一个按钮（如“浏览…”）。"""
    for button in dialog.findChildren(QPushButton):
        button.setAutoDefault(False)
        button.setDefault(False)


def notice_label(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setProperty('ui_base_stylesheet', NOTICE_STYLE)
    label.setStyleSheet(NOTICE_STYLE)
    return label


def hint_label(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet(HINT_STYLE)
    return label


def scroll_skeleton(dialog):
    """统一骨架：内容放进滚动区，底部按钮栏固定在滚动区外（大字号时按钮不会被挤出窗口）。

    返回 (body_layout, button_layout)。调用方往 body_layout 加分组，往 button_layout 加按钮。
    """
    outer = QVBoxLayout(dialog)
    scroll = QScrollArea()
    scroll.setObjectName('importScrollArea')
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    body = QWidget()
    body_layout = QVBoxLayout(body)
    scroll.setWidget(body)
    outer.addWidget(scroll, 1)
    buttons = QHBoxLayout()
    outer.addLayout(buttons)
    return body_layout, buttons


def wrap_existing_layout_in_scroll(dialog, content_layout, button_layout):
    """给已有窗口补滚动区：把内容布局放进滚动区，按钮布局留在外面。"""
    outer = QVBoxLayout(dialog)
    scroll = QScrollArea()
    scroll.setObjectName('importScrollArea')
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    body = QWidget()
    body.setLayout(content_layout)
    scroll.setWidget(body)
    outer.addWidget(scroll, 1)
    if button_layout is not None:
        outer.addLayout(button_layout)
    return scroll


RIGHT_COLUMN_GROUPS = (GROUP_PROGRESS, GROUP_RESULTS, GROUP_LOG)
LEFT_COLUMN_GROUPS = (GROUP_STOCKS, GROUP_PERIODS, GROUP_PRICES)


def _arrange_layout(layout):
    """把一列分组改成：顶部说明 → 左栏（配置、股票池、周期、价格字段）| 右栏（进度、结果、日志）→ 底部按钮。"""
    items = [layout.takeAt(0) for _ in range(layout.count())]
    groups = [i for i, item in enumerate(items) if isinstance(item.widget(), QGroupBox)]
    if not groups:
        for item in items:
            layout.addItem(item)
        return False
    first, last = groups[0], groups[-1]
    top, left, right, bottom, config = [], [], [], [], []
    for i, item in enumerate(items):
        widget = item.widget()
        if item.spacerItem() is not None:
            continue  # 原来的 addStretch：两栏里重新加
        if i < first and isinstance(widget, QLabel):
            top.append(item)  # 数据来源说明横跨两栏
        elif i > last and widget is None:
            bottom.append(item)  # 页签内的按钮行横跨两栏
        elif isinstance(widget, QGroupBox) and widget.title() in RIGHT_COLUMN_GROUPS:
            right.append(item)
        elif (isinstance(widget, QGroupBox) and widget.title() not in LEFT_COLUMN_GROUPS
              and not left and not config):
            config.append(item)  # 数据源配置 / 功能说明：放右栏顶部，左栏只留股票池、周期、价格字段
        else:
            left.append(item)
    right = config + right
    for item in top:
        layout.addItem(item)
    columns = QHBoxLayout()
    left_box, right_box = QVBoxLayout(), QVBoxLayout()
    for item in left:
        left_box.addItem(item)
    left_box.addStretch(1)
    for item in right:
        right_box.addItem(item)
        widget = item.widget()
        # 日志（及结果表）随窗口高度伸缩，配置与进度分组保持紧凑
        if widget is not None and widget.title() in (GROUP_RESULTS, GROUP_LOG):
            right_box.setStretchFactor(widget, 1)
            # 日志框/结果表只按最小高度占位、剩余空间全给它：否则有自动换行文字时滚动区按它们的
            # “推荐高度”算，凭空多出滚动条。只改框内的文本框/表格，分组框本身照常计算，不会互相重叠。
            # 结果表（只有通达信有）不这样处理：它和自动换行的汇总文字同组，忽略推荐高度会让表格被压、与下方勾选框重叠
            for box in widget.findChildren(QTextEdit):
                if box.minimumHeight() <= 0:
                    box.setMinimumHeight(100)
                policy = box.sizePolicy()
                policy.setVerticalPolicy(QSizePolicy.Ignored)
                box.setSizePolicy(policy)
    if not right:
        right_box.addStretch(1)
    columns.addLayout(left_box, 1)
    columns.addLayout(right_box, 1)
    layout.addLayout(columns, 1)
    for item in bottom:
        layout.addItem(item)
    return True


def _screen_area(dialog):
    """窗口将要出现的屏幕：跟随父窗口（数据管理器）所在屏幕，没有父窗口时用主屏。"""
    parent = dialog.parentWidget()
    screen = None
    if parent is not None:
        screen = QApplication.screenAt(parent.window().frameGeometry().center())
    screen = screen or QApplication.primaryScreen()
    return screen.availableGeometry() if screen is not None else None


def wrap_progress_labels(dialog):
    """进度分组里的状态文字自动换行。

    导入结束时状态行可能是一整句长警告（如“导入后仍有 N 个交易日待核验……”），不换行会把窗口撑宽、
    出现横向滚动条，把右侧的“复制失败清单 / 重试失败项”挤出可见区。
    """
    for group in dialog.findChildren(QGroupBox):
        if group.title() != GROUP_PROGRESS:
            continue
        for label in group.findChildren(QLabel):
            label.setWordWrap(True)
        _stretch_labels(group.layout())


def _stretch_labels(layout):
    """自动换行的文字旁边常有 addStretch()：不给伸缩系数时只拿到推荐宽度，短句也会在半行处折行。"""
    if layout is None:
        return
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item.layout() is not None:
            _stretch_labels(item.layout())
        elif isinstance(item.widget(), QLabel) and isinstance(layout, QHBoxLayout):
            layout.setStretch(index, 1)


def arrange_two_columns(dialog):
    """导入窗口统一横向排布：对窗口里每个滚动区的内容（含 MiniQMT/BaoStock 各页签）分左右两栏。

    屏幕宽度不足（竖屏）时保持单栏。首次显示后按内容长高/加宽，尽量不出现滚动条。
    """
    area = _screen_area(dialog)
    arranged = 0
    if area is None or area.width() >= TWO_COLUMN_MIN_SCREEN_WIDTH:
        for scroll in dialog.findChildren(QScrollArea):
            content = scroll.widget()
            layout = content.layout() if content is not None else None
            if isinstance(layout, QVBoxLayout) and _arrange_layout(layout):
                arranged += 1
        apply_standard_geometry(dialog)
    else:
        apply_standard_geometry(dialog, default=SINGLE_COLUMN_SIZE, minimum=SINGLE_COLUMN_MINIMUM)
    dialog.setProperty('kh_two_columns', bool(arranged))
    wrap_progress_labels(dialog)
    attach_failure_tools(dialog)
    dialog._fit_on_show = _FitOnFirstShow(dialog)
    dialog.installEventFilter(dialog._fit_on_show)
    for scroll in dialog.findChildren(QScrollArea):
        scroll.verticalScrollBar().installEventFilter(dialog._fit_on_show)
    return arranged


# ------------------------------------------------------------------ 设置记忆
DEFAULT_START_PROPERTY = 'kh_default_start'


def load_start_date(prefs, key, edit):
    """读回用户改过的开始日期；先记下当天的默认值，保存时据此判断用户是否改过。"""
    edit.setProperty(DEFAULT_START_PROPERTY, edit.date().toString('yyyy-MM-dd'))
    saved = QDate.fromString(str(prefs.value(key, '') or ''), 'yyyy-MM-dd')
    if saved.isValid():
        edit.setDate(saved)


def save_start_date(prefs, key, edit):
    """只记住用户改过的开始日期。

    默认开始日是滚动的（如“10 年前”），若把当天的默认值也存下来，以后就永远停在那一天。
    与打开时的默认值相同就删除记录，下次继续按当天推算。
    """
    value = edit.date().toString('yyyy-MM-dd')
    default = edit.property(DEFAULT_START_PROPERTY)
    if default and value == default:
        prefs.remove(key)
    else:
        prefs.setValue(key, value)


def _flag(value, default):
    return default if value is None else str(value).lower() in ('1', 'true')


def save_common_selection(prefs, *, method=None, preset_checks=None, manual_edit=None, file_edit=None,
                          period_widgets=None, adjustment_checks=None):
    """保存各窗口共有的界面选项。period_widgets：{period: (勾选框或 None, 开始日期框, 结束日期框)}。
    结束日期不记忆（每次取最近已收盘日）；“强制覆写”不记忆（避免误带到下次）。"""
    if prefs is None:
        return
    if method:
        prefs.setValue('method', method)
    if preset_checks is not None:
        prefs.setValue('presets', ','.join(k for k, c in preset_checks.items() if c.isChecked()))
    if manual_edit is not None:
        prefs.setValue('manual_codes', manual_edit.toPlainText())
    if file_edit is not None:
        prefs.setValue('stock_file', file_edit.text().strip())
    for period, (check, start, _end) in (period_widgets or {}).items():
        if check is not None:
            prefs.setValue(f'period_{period}', 'true' if check.isChecked() else 'false')
        if start is not None:
            save_start_date(prefs, f'start_{period}', start)
    for key, check in (adjustment_checks or {}).items():
        if check.isEnabled():
            prefs.setValue(f'adj_{key}', 'true' if check.isChecked() else 'false')
    try:
        prefs.sync()
    except Exception:
        pass


def load_common_selection(prefs, *, method_radios=None, preset_checks=None, manual_edit=None, file_edit=None,
                          period_widgets=None, adjustment_checks=None):
    """读回 save_common_selection 保存的选项；没保存过的项保持窗口默认值。"""
    if prefs is None:
        return
    method = prefs.value('method', None)
    if method and method_radios and method in method_radios and method_radios[method] is not None:
        method_radios[method].setChecked(True)
    if preset_checks is not None and prefs.value('presets', None) is not None:
        chosen = set(str(prefs.value('presets', '') or '').split(','))
        for key, check in preset_checks.items():
            if check.isEnabled():
                check.setChecked(key in chosen)
    if manual_edit is not None and prefs.value('manual_codes', None) is not None:
        manual_edit.setPlainText(str(prefs.value('manual_codes') or ''))
    if file_edit is not None and prefs.value('stock_file', None) is not None:
        file_edit.setText(str(prefs.value('stock_file') or ''))
    for period, (check, start, _end) in (period_widgets or {}).items():
        if check is not None and check.isEnabled():
            check.setChecked(_flag(prefs.value(f'period_{period}', None), check.isChecked()))
        if start is not None:
            load_start_date(prefs, f'start_{period}', start)
    for key, check in (adjustment_checks or {}).items():
        if check.isEnabled():
            check.setChecked(_flag(prefs.value(f'adj_{key}', None), check.isChecked()))


# ------------------------------------------------------------------ 失败清单与重试
# 各导入窗口逐只失败都会写进执行日志（✗ / [错误] / [未完成] / 异常 / failed …）。这里从日志里认出失败的
# 证券，在进度分组下显示“失败 N 只 [复制失败清单] [重试失败项]”；重试 = 切到手动输入、填入这些代码、
# 按原来的周期与价格字段重新开始（增量模式，已完整的部分会跳过）。通达信自带结果表与重试，不重复加。
FAILURE_MARKS = ('✗', '[ERR]', '[错误]', '[未完成]', '失败', '异常', 'failed', 'FAILED')
SUCCESS_MARKS = ('✓', '[OK]', '[完成]', '成功')
FAILURE_SKIP_WORDS = ('基准', '基线')  # 补基准指数失败不算所选证券的失败
START_TEXTS = (START_TEXT, '开始扫描并补充', '开始下载')
_CODE_DOT = re.compile(r'(?<![0-9A-Za-z])(\d{6})\.(SH|SZ|BJ)(?![A-Za-z])', re.IGNORECASE)
_CODE_PREFIX = re.compile(r'(?<![A-Za-z])(sh|sz|bj)\.(\d{6})(?!\d)', re.IGNORECASE)
_PERIOD = re.compile(r'(?<![0-9A-Za-z])(1d|1m|5m|tick)(?![0-9A-Za-z])', re.IGNORECASE)


def parse_failure_line(line):
    """一行日志 → [(代码, 周期或'', 原因)]；不是失败行返回空列表。"""
    text = str(line or '').strip()
    if not text or not any(mark in text for mark in FAILURE_MARKS):
        return []
    if any(mark in text for mark in SUCCESS_MARKS) or any(word in text for word in FAILURE_SKIP_WORDS):
        return []
    codes = [f"{num}.{mkt.upper()}" for num, mkt in _CODE_DOT.findall(text)]
    codes += [f"{num}.{mkt.upper()}" for mkt, num in _CODE_PREFIX.findall(text)]
    if not codes:
        return []
    period = _PERIOD.search(text)
    reason = re.sub(r'^\[[0-9:]{5,8}\]\s*', '', text)
    return [(code, period.group(1).lower() if period else '', reason) for code in dict.fromkeys(codes)]


class FailureTracker(QObject):
    """跟踪一个执行日志框里出现的失败证券，并提供复制与重试。"""

    def __init__(self, log_edit, row_layout, *, retry=None):
        super().__init__(log_edit)
        self._retry = retry
        self.failures = {}  # 代码 → {'periods': [...], 'reason': 最近一条原因}
        self.row = QWidget()
        self.row.setObjectName('importFailureRow')
        layout = QHBoxLayout(self.row)
        layout.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel()
        self.label.setStyleSheet('color: #f0a35e;')
        self.copy_btn = QPushButton('复制失败清单')
        self.copy_btn.setToolTip('复制失败的代码、周期与原因（制表符分隔），可粘贴到表格或手动输入框')
        self.copy_btn.clicked.connect(self.copy)
        self.retry_btn = QPushButton('重试失败项')
        self.retry_btn.setToolTip('切到“手动输入”，填入失败的代码，按当前周期与价格字段重新导入（已完整的部分会跳过）')
        self.retry_btn.clicked.connect(self.retry_failed)
        self.retry_btn.setVisible(retry is not None)
        for button in (self.copy_btn, self.retry_btn):
            button.setAutoDefault(False)
            button.setDefault(False)
        layout.addWidget(self.label, 1)
        layout.addWidget(self.copy_btn)
        layout.addWidget(self.retry_btn)
        row_layout.addWidget(self.row)
        self.row.hide()
        self._doc = log_edit.document()
        self._doc.contentsChange.connect(self._on_change)

    def _on_change(self, position, _removed, added):
        if self._doc.isEmpty():
            self.reset()
            return
        if added <= 0:
            return
        cursor = QTextCursor(self._doc)
        cursor.setPosition(position)
        cursor.setPosition(min(position + added, self._doc.characterCount() - 1), QTextCursor.KeepAnchor)
        for line in cursor.selectedText().split(' '):
            for code, period, reason in parse_failure_line(line):
                self.add_failure(code, period, reason)

    def add_failure(self, code, period='', reason=''):
        entry = self.failures.setdefault(code, {'periods': [], 'reason': ''})
        if period and period not in entry['periods']:
            entry['periods'].append(period)
        if reason:
            entry['reason'] = reason
        self._refresh()

    def reset(self):
        self.failures = {}
        self._refresh()

    def _refresh(self):
        self.label.setText(f'失败 {len(self.failures)} 只（详见执行日志）')
        self.row.setVisible(bool(self.failures))

    def failed_codes(self):
        return list(self.failures)

    def clipboard_text(self):
        return '\n'.join(f"{code}\t{','.join(item['periods'])}\t{item['reason']}"
                         for code, item in self.failures.items())

    def copy(self):
        QApplication.clipboard().setText(self.clipboard_text())

    def retry_failed(self):
        codes = self.failed_codes()
        if codes and self._retry is not None:
            self._retry(codes)


def _page_of(widget, dialog):
    """控件所在页：页签里的那一页，没有页签就是窗口本身。"""
    current = widget
    while current is not None and current is not dialog:
        parent = current.parentWidget()
        if parent is None or parent is dialog:
            return dialog
        if isinstance(parent, QStackedWidget):
            return current
        current = parent
    return dialog


def _start_buttons(container):
    return [b for b in container.findChildren(QPushButton) if b.text() in START_TEXTS]


def _find_retry_target(dialog, page):
    """在本页找“手动输入”与开始按钮；本页没有股票池（如 MiniQMT 全量页）就用其他页的。"""
    radios = [r for r in page.findChildren(QRadioButton) if r.text() == '手动输入'] or \
             [r for r in dialog.findChildren(QRadioButton) if r.text() == '手动输入']
    if not radios:
        return None
    radio = radios[0]
    group = radio.parentWidget()
    while group is not None and not isinstance(group, QGroupBox):
        group = group.parentWidget()
    edits = (group or dialog).findChildren((QTextEdit, QPlainTextEdit))
    radio_page = _page_of(radio, dialog)
    starts = _start_buttons(radio_page) if radio_page is not dialog else []
    starts = starts or _start_buttons(dialog)
    if not edits or not starts:
        return None
    edit, start = edits[0], starts[0]

    def retry(codes):
        if not start.isEnabled():
            return
        stack = radio_page.parentWidget()
        if isinstance(stack, QStackedWidget) and hasattr(stack.parentWidget(), 'setCurrentWidget'):
            stack.parentWidget().setCurrentWidget(radio_page)
        radio.setChecked(True)
        edit.setPlainText(' '.join(codes))
        start.click()
    return retry


def attach_failure_tools(dialog):
    """给窗口每个执行日志挂上失败清单与重试（通达信有自己的结果表与重试，跳过）。"""
    groups = dialog.findChildren(QGroupBox)
    if any(g.title() == GROUP_RESULTS for g in groups):
        dialog._failure_trackers = []
        return []
    trackers = []
    for log_group in [g for g in groups if g.title() == GROUP_LOG]:
        logs = log_group.findChildren((QTextEdit, QPlainTextEdit))
        if not logs:
            continue
        page = _page_of(log_group, dialog)
        progress = [g for g in page.findChildren(QGroupBox) if g.title() == GROUP_PROGRESS]
        holder = progress[0] if progress else log_group
        if holder.layout() is None:
            continue
        tracker = FailureTracker(logs[0], holder.layout(), retry=_find_retry_target(dialog, page))
        # 开始新一轮导入（含“重试失败项”）时清空上一轮的失败清单
        starts = (_start_buttons(page) if page is not dialog else []) or _start_buttons(dialog)
        for start in starts:
            start.clicked.connect(tracker.reset)
        trackers.append(tracker)
    dialog._failure_trackers = trackers
    return trackers
