"""
个股分析窗口模块
用于分析回测期间单个股票的交易明细和收益曲线
"""
import logging
logging.getLogger('matplotlib').setLevel(logging.ERROR)

import matplotlib
matplotlib.use('Qt5Agg')

from PyQt5.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                              QLabel, QComboBox, QTableWidget, QTableWidgetItem,
                              QGroupBox, QSplitter, QHeaderView, QSizePolicy,
                              QMessageBox, QDialog)
from PyQt5.QtCore import Qt, QSettings
from PyQt5.QtGui import QColor, QIcon, QFont
import matplotlib.pyplot as plt
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from matplotlib.collections import LineCollection, PolyCollection
from matplotlib.patches import Rectangle
from matplotlib.ticker import FuncFormatter
import pandas as pd
import numpy as np
import os
import re
import sys
from datetime import datetime, timedelta
from khUiScale import DARK_SCROLLBAR_QSS
from khUiScale import exact_chart

# 设置matplotlib的字体和其他参数
plt.rcParams['font.sans-serif'] = ['PingFang SC', 'Heiti SC', 'STHeiti', 'Arial Unicode MS', 'Microsoft YaHei', 'SimHei', 'DejaVu Sans']
plt.rcParams['axes.unicode_minus'] = False
plt.rcParams['font.family'] = 'sans-serif'
plt.style.use('dark_background')


def format_amount_tick(value, pos=None):
    """金额类Y轴刻度缩写：超过万/亿用中文单位，避免"-12000"这类长数字
    把轴标题挤出画布左边界。"""
    av = abs(value)
    if av >= 1e8:
        return f"{value / 1e8:g}亿"
    if av >= 1e4:
        return f"{value / 1e4:g}万"
    return f"{value:g}"


UP_COLOR, DOWN_COLOR = '#F44336', '#4CAF50'  # 红涨绿跌


def add_bars(ax, x, height, width=0.8, bottom=0.0, **style):
    """一次画完所有柱子。ax.bar 每根柱子是一个图形对象，几千根时画一遍要两秒，鼠标一动界面就卡住。"""
    x, height = np.asarray(x, dtype=float), np.asarray(height, dtype=float)
    low = np.broadcast_to(np.asarray(bottom, dtype=float), x.shape)
    left, right, high = x - width / 2, x + width / 2, low + height
    corners = [(left, low), (left, high), (right, high), (right, low)]
    # 描一圈细边：时间跨度长时一根柱子不到一个像素宽，只填色会淡得看不见
    bars = PolyCollection(np.stack([np.column_stack(corner) for corner in corners], axis=1),
                          linewidths=0.6, edgecolors='face', **style)
    if np.ndim(bottom) == 0:
        bars.sticky_edges.y.append(float(bottom))
    ax.add_collection(bars)
    ax.autoscale_view()
    return bars


def draw_candles(ax, kline_df, wick_width=1.0, min_body=0.001):
    """画蜡烛图，横坐标是第几根。"""
    open_p, high, low, close = (kline_df[name].to_numpy(dtype=float) for name in ('open', 'high', 'low', 'close'))
    x = np.arange(len(kline_df))
    colors = np.where(close >= open_p, UP_COLOR, DOWN_COLOR)
    ax.add_collection(LineCollection(np.stack([np.column_stack([x, low]), np.column_stack([x, high])], axis=1),
                                     colors=colors, linewidths=wick_width))
    add_bars(ax, x, np.maximum(np.abs(close - open_p), min_body), 0.6, np.minimum(open_p, close), facecolors=colors)


def draw_trade_marks(ax, kline_df, rows, side, size=7):
    """在第 rows 根 K 线旁标买卖点：买入在下方橙色三角加 B，卖出在上方青色三角加 S。"""
    if not len(rows):
        return
    buy = side == 'buy'
    color, sign = ('#FF9800', -1) if buy else ('#00BCD4', 1)
    bottom, top = ax.get_ylim()
    y = kline_df['low' if buy else 'high'].to_numpy(dtype=float)[rows] + sign * (top - bottom) * 0.03
    few = len(rows) <= 150  # 再多就叠成一片：去掉白边和字母，三角画小一点
    ax.scatter(rows, y, marker='^' if buy else 'v', s=(size if few else size * 0.6) ** 2, color=color,
               edgecolors='white', linewidths=0.8 if few else 0, zorder=4)
    if few:
        ax.scatter(rows, y + sign * (top - bottom) * 0.032, marker='$B$' if buy else '$S$', s=(size - 1.5) ** 2,
                   color=color, linewidths=0.3, zorder=4)


class HoverLayer:
    """悬停提示单独一层：底图只画一次，鼠标移动时贴回底图、只重画提示，图再复杂也跟手。"""

    def __init__(self, canvas):
        self.canvas, self.artists, self.key, self._back = canvas, [], None, None
        canvas.mpl_connect('draw_event', self._on_draw)
        canvas.mpl_connect('figure_leave_event', lambda event: self.show(None))

    def reset(self, *artists):
        """底图重画前换成新的一组提示元素。"""
        self.artists, self.key = list(artists), None
        for artist in artists:
            artist.set(animated=True, visible=False)
        return artists

    def show(self, key, place=None):
        """key 是提示的内容标识，没变就不重画；None 表示收起。place 负责把元素摆好并设为可见。"""
        if key == self.key:
            return
        self.key = key
        for artist in self.artists:
            artist.set_visible(False)
        if key is not None:
            place()
        if self._back is None:
            return
        self.canvas.restore_region(self._back)
        self._paint()
        self.canvas.blit(self.canvas.figure.bbox)

    def _on_draw(self, event):
        self._back = self.canvas.copy_from_bbox(self.canvas.figure.bbox)
        self._paint()

    def _paint(self):
        for artist in self.artists:
            if artist.get_visible() and artist.axes is not None:
                artist.axes.draw_artist(artist)


def hover_box(ax, size=9):
    """悬停提示框，内容和位置由调用方在显示时填。"""
    return ax.annotate('', xy=(0, 0), xytext=(10, 10), textcoords='offset points', fontsize=size, color='#e8e8e8', zorder=100,
                       bbox=dict(boxstyle='round,pad=0.5', facecolor='#1a1a1a', edgecolor='#606060', alpha=0.95))


def place_hover_box(box, x, y, text):
    """提示框放在点的右上方；点靠右或靠上时换到另一侧，不伸出图外。"""
    ax = box.axes
    fx, fy = ax.transAxes.inverted().transform(ax.transData.transform((x, y)))
    box.set(text=text, visible=True, position=(-10 if fx > 0.7 else 10, -10 if fy > 0.6 else 10),
            ha='right' if fx > 0.7 else 'left', multialignment='left', va='top' if fy > 0.6 else 'bottom')
    box.xy = (x, y)


def zoom_box(ax):
    return ax.add_artist(Rectangle((0, 0), 0, 0, fill=False, edgecolor='#00BFFF', linestyle='--', linewidth=1.5))


def held_market_values(daily_stats_df, stock_code):
    """每日统计里这只股票每天的持仓市值 {YYYYMMDD: 市值}；旧结果没有持仓明细时为空。"""
    if daily_stats_df is None or 'positions' not in daily_stats_df or 'date' not in daily_stats_df:
        return {}
    # 持仓列是字典的文字，数值可能写成 np.float64(…)；几千天逐行还原整个字典太慢，只取要的这一项
    pattern = rf"'{re.escape(stock_code)}': \{{[^{{}}]*'market_value': (?:np\.float64\()?([-+.\deE]+)"
    values = pd.to_numeric(daily_stats_df['positions'].astype(str).str.extract(pattern, expand=False), errors='coerce')
    days = pd.to_datetime(daily_stats_df['date']).dt.strftime('%Y%m%d')
    return {day: value for day, value in zip(days, values) if value == value}


TRADE_FEE_FIELDS = ('commission', 'stamp_tax', 'transfer_fee', 'flow_fee')


def _price_win_rate(stock_trades):
    """按回测结果窗口同一规则计算胜率（小数 0~1）。

    规则与 BacktestResultWindow.calculate_win_rate_and_profit_ratio 一致：
    按成交价计算的移动平均成本，不含手续费；每笔有持仓的卖出计一次，
    卖出量超过持仓时按持仓量计算；盈亏为 0 的卖出、无持仓的卖出不计入分母。
    """
    if stock_trades is None or len(stock_trades) == 0:
        return 0.0
    if 'action' not in stock_trades.columns or 'price' not in stock_trades.columns \
            or 'volume' not in stock_trades.columns:
        return 0.0
    position = 0.0
    cost_basis = 0.0
    wins = 0
    decided = 0
    for action, price, volume in zip(stock_trades['action'].values,
                                     stock_trades['price'].values,
                                     stock_trades['volume'].values):
        try:
            price = float(price)
            volume = float(volume)
        except (TypeError, ValueError):
            continue
        if pd.isna(price) or pd.isna(volume):
            continue
        side = str(action).strip().lower()
        if side in ('buy', '买入'):
            new_position = position + volume
            if new_position > 0:
                cost_basis = (cost_basis * position + price * volume) / new_position
            position = new_position
        elif side in ('sell', '卖出') and position > 0:
            sell_volume = min(position, volume)
            profit_loss = (price - cost_basis) * sell_volume
            if profit_loss > 0:
                wins += 1
                decided += 1
            elif profit_loss < 0:
                decided += 1
            position -= sell_volume
    return wins / decided if decided > 0 else 0.0


def _trade_total_fee(row):
    """返回一笔成交的完整费用，空值和旧报告缺失字段按 0 处理。"""
    total = 0.0
    for field in TRADE_FEE_FIELDS:
        value = row.get(field, 0)
        try:
            if pd.notna(value):
                total += float(value)
        except (TypeError, ValueError):
            continue
    return total


def _dividend_type_to_fq(dividend_type):
    """把回测配置的 dividend_type 映射为 khHistory 的 fq 参数（日线/分钟线共用）。"""
    return {
        'front': 'pre',
        'front_ratio': 'pre',
        'back': 'post',
        'back_ratio': 'post',
        'none': 'none',
    }.get(str(dividend_type).lower(), 'pre')


def _filter_daily_kline_range(df, start_dt, end_dt):
    """按回测日期区间过滤日K线，区间两端均按整天计算。

    DuckDB 日线时间戳为 09:30，若直接与结束日 00:00 比较会漏掉结束日整根K线。
    """
    day = pd.to_datetime(df['time']).dt.normalize()
    start_day = pd.Timestamp(start_dt).normalize()
    end_day = pd.Timestamp(end_dt).normalize()
    return df[(day >= start_day) & (day <= end_day)]


class StockAnalysisWindow(QMainWindow):
    """个股分析窗口"""

    def __init__(self, backtest_dir, trades_df, daily_stats_df, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.backtest_dir = backtest_dir
        self.trades_df = trades_df.copy() if trades_df is not None else pd.DataFrame()
        self.daily_stats_df = daily_stats_df.copy() if daily_stats_df is not None else pd.DataFrame()

        # 读取回测配置
        self._load_backtest_config()

        # K线数据缓存
        self.kline_cache = {}

        # 当前选中的股票
        self.current_stock = None

        # 日K线数据（用于点击交互）
        self.daily_kline_df = None
        self.kline_load_error = None

        # 每日交易汇总
        self.daily_trades = {}

        # 获取有交易的股票列表
        self.stock_list = self._get_traded_stocks()

        # 检测屏幕分辨率并设置字体缩放比例
        self.font_scale = self._detect_screen_resolution()

        # 设置窗口标题栏颜色（Windows）
        self._setup_dark_titlebar()

        self.setWindowTitle("个股分析")
        self._load_icon()
        self._init_ui()
        self._apply_dark_theme()

        # 如果有股票，默认选择第一个
        if self.stock_list:
            self.stock_combo.setCurrentIndex(0)
            self._on_stock_changed(0)

    def closeEvent(self, event):
        """释放日K画布和数据副本，避免反复打开个股分析后资源累积。"""
        try:
            canvas = getattr(self, 'canvas', None)
            figure = getattr(self, 'figure', None)
            if canvas is not None:
                canvas.close()
            if figure is not None:
                figure.clear()
                plt.close(figure)
            if hasattr(self, 'kline_cache'):
                self.kline_cache.clear()
            self.daily_kline_df = None
            self.trades_df = None
            self.daily_stats_df = None
            self.daily_trades = {}
        except Exception as exc:
            logging.warning(f"关闭个股分析窗口时释放资源失败: {exc}")
        event.accept()

    def _load_backtest_config(self):
        """读取回测配置"""
        self.start_time = ''
        self.end_time = ''
        self.dividend_type = 'front'

        try:
            config_path = os.path.join(self.backtest_dir, "config.csv")
            if os.path.exists(config_path):
                config_df = pd.read_csv(config_path, encoding='utf-8-sig')
                if len(config_df) > 0:
                    row = config_df.iloc[0]
                    self.start_time = str(row.get('start_time', ''))
                    self.end_time = str(row.get('end_time', ''))
                    self.dividend_type = str(row.get('dividend_type', 'front'))
        except Exception as e:
            print(f"读取回测配置失败: {e}")
    
    def _detect_screen_resolution(self):
        """检测屏幕分辨率并返回缩放比例"""
        try:
            from PyQt5.QtWidgets import QApplication
            screen = QApplication.primaryScreen()
            if screen:
                dpi = screen.logicalDotsPerInch()
                return max(1.0, dpi / 96.0)
        except:
            pass
        return 1.0
    
    def _setup_dark_titlebar(self):
        """设置深色标题栏"""
        try:
            from ctypes import windll, c_int, byref, sizeof
            DWMWA_USE_IMMERSIVE_DARK_MODE = 20
            DWMWA_CAPTION_COLOR = 35

            windll.dwmapi.DwmSetWindowAttribute(
                int(self.winId()),
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                byref(c_int(2)),
                sizeof(c_int)
            )

            caption_color = c_int(0x2b2b2b)
            windll.dwmapi.DwmSetWindowAttribute(
                int(self.winId()),
                DWMWA_CAPTION_COLOR,
                byref(caption_color),
                sizeof(caption_color)
            )
        except Exception as e:
            print(f"设置标题栏深色模式失败: {str(e)}")
    
    def _load_icon(self):
        """加载窗口图标"""
        try:
            icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons", "stock_icon.png")
            if os.path.exists(icon_path):
                self.setWindowIcon(QIcon(icon_path))
        except:
            pass
    
    def _get_traded_stocks(self):
        """获取有交易记录的股票列表"""
        if self.trades_df.empty:
            return []
        
        # 获取所有交易过的股票代码
        if 'code' in self.trades_df.columns:
            stocks = self.trades_df['code'].unique().tolist()
            return sorted(stocks)
        return []
    
    def _init_ui(self):
        """初始化UI"""
        # 设置窗口大小
        base_width, base_height = 1200, 800
        scaled_width = int(base_width * self.font_scale)
        scaled_height = int(base_height * self.font_scale)
        self.resize(scaled_width, scaled_height)
        
        # 创建主窗口部件
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QVBoxLayout()
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_widget.setLayout(main_layout)
        
        # 顶部：股票选择区域
        top_widget = self._create_stock_selector()
        main_layout.addWidget(top_widget)
        
        # 中部：分割器包含图表和统计信息
        splitter = QSplitter(Qt.Vertical)
        splitter.setHandleWidth(2)
        
        # 图表区域
        chart_widget = self._create_chart_area()
        splitter.addWidget(chart_widget)
        
        # 交易明细表格
        trades_widget = self._create_trades_table()
        splitter.addWidget(trades_widget)
        
        splitter.setSizes([500, 300])
        main_layout.addWidget(splitter)

    def _create_stock_selector(self):
        """创建股票选择区域"""
        widget = QWidget()
        layout = QHBoxLayout()
        layout.setContentsMargins(5, 5, 5, 5)

        # 股票选择标签
        label = QLabel("选择股票:")
        label.setStyleSheet(f"""
            font-size: {int(14 * self.font_scale)}px;
            font-weight: bold;
            color: #e8e8e8;
        """)
        layout.addWidget(label)

        # 股票下拉框
        self.stock_combo = QComboBox()
        self.stock_combo.setMinimumWidth(int(200 * self.font_scale))
        self.stock_combo.setStyleSheet(f"""
            QComboBox {{
                background-color: #3c3c3c;
                color: #e8e8e8;
                border: 1px solid #505050;
                border-radius: 4px;
                padding: 5px 10px;
                font-size: {int(14 * self.font_scale)}px;
            }}
            QComboBox::drop-down {{
                border: none;
                width: 20px;
            }}
            QComboBox QAbstractItemView {{
                background-color: #3c3c3c;
                color: #e8e8e8;
                selection-background-color: #505050;
            }}
        """)

        # 添加股票到下拉框
        for stock in self.stock_list:
            self.stock_combo.addItem(stock)

        self.stock_combo.currentIndexChanged.connect(self._on_stock_changed)
        layout.addWidget(self.stock_combo)

        # 统计信息标签
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet(f"""
            font-size: {int(14 * self.font_scale)}px;
            color: #a0a0a0;
            margin-left: 20px;
        """)
        layout.addWidget(self.stats_label)

        layout.addStretch()
        widget.setLayout(layout)
        return widget

    def _create_chart_area(self):
        """创建图表区域"""
        group = QGroupBox("收益曲线")
        group.setStyleSheet(f"""
            QGroupBox {{
                font-size: {int(16 * self.font_scale)}px;
                font-weight: bold;
                background-color: #2d2d2d;
                border: 2px solid #404040;
                border-radius: 8px;
                padding: {int(10 * self.font_scale)}px;
            }}
            QGroupBox::title {{
                padding: 0 {int(8 * self.font_scale)}px;
                background-color: #2d2d2d;
            }}
        """)

        layout = QVBoxLayout()

        # 创建matplotlib图表
        self.figure = Figure(figsize=(10, 6), facecolor='#2d2d2d')
        self.canvas = exact_chart(FigureCanvas(self.figure))

        # 创建子图 - 价格图占更大比例 (3:1)
        # 调整布局：增加顶部和左侧边距，确保标题和标签显示完整
        self.ax_price = self.figure.add_subplot(411)  # 价格走势占3份
        self.ax_price.set_position([0.06, 0.28, 0.92, 0.65])  # [left, bottom, width, height]
        self.ax_pnl = self.figure.add_subplot(412)    # 累计盈亏占1份
        self.ax_pnl.set_position([0.06, 0.06, 0.92, 0.15])

        # 设置子图样式
        for ax in [self.ax_price, self.ax_pnl]:
            ax.set_facecolor('#2d2d2d')
            ax.tick_params(axis='both', colors='#a0a0a0')
            ax.grid(True, linestyle='--', alpha=0.1, color='#808080')
            for spine in ax.spines.values():
                spine.set_color('#404040')

        # 保存原始视图范围
        self._original_xlim_price = None
        self._original_ylim_price = None
        self._original_xlim_pnl = None
        self._original_ylim_pnl = None

        # 框选缩放的起点；提示框和框选的虚线框都在悬停层上
        self._zoom_start = None
        self._hover = HoverLayer(self.canvas)

        # 连接鼠标事件
        self.canvas.mpl_connect('button_press_event', self._on_mouse_press)
        self.canvas.mpl_connect('button_release_event', self._on_mouse_release)
        self.canvas.mpl_connect('motion_notify_event', self._on_mouse_move)
        self.canvas.mpl_connect('resize_event', self._on_canvas_resize)

        layout.addWidget(self.canvas)
        group.setLayout(layout)
        return group

    def _on_canvas_resize(self, event):
        """画布大小改变时调整布局"""
        if event.width > 0 and event.height > 0:
            # 根据画布大小动态调整边距
            left_margin = max(0.05, 62 * self.font_scale / event.width)  # 放得下“1.5万”这样的刻度和纵轴标题
            right_margin = 0.98
            width = right_margin - left_margin

            # 更新子图位置
            self.ax_price.set_position([left_margin, 0.28, width, 0.65])
            self.ax_pnl.set_position([left_margin, 0.06, width, 0.15])

    def _on_mouse_press(self, event):
        """鼠标按下事件"""
        if event.inaxes not in [self.ax_price, self.ax_pnl]:
            return

        if event.button == 1:  # 左键 - 开始框选
            self._zoom_start = (event.xdata, event.ydata, event.inaxes)
        elif event.button == 3:  # 右键 - 恢复原始视图
            self._reset_zoom()

    def _on_mouse_move(self, event):
        """鼠标移动事件 - 绘制框选矩形和悬停提示"""
        if self._zoom_start is not None:
            x0, y0, ax = self._zoom_start
            if event.inaxes == ax:
                x1, y1 = event.xdata, event.ydata
                box = self._zoom_boxes[0 if ax == self.ax_price else 1]
                self._hover.show(('框选', x1, y1), lambda: box.set(xy=(x0, y0), width=x1 - x0, height=y1 - y0, visible=True))
            return

        # 悬停提示只在价格图上显示
        idx = int(round(event.xdata)) if event.inaxes == self.ax_price and self.daily_kline_df is not None else -1
        if 0 <= idx < (0 if self.daily_kline_df is None else len(self.daily_kline_df)):
            self._hover.show(idx, lambda: place_hover_box(
                self._hover_annotation, idx, self.daily_kline_df['high'].iloc[idx], self._daily_hover_text(idx)))
        else:
            self._hover.show(None)

    def _daily_hover_text(self, idx):
        """某一天的提示内容。"""
        row = self.daily_kline_df.iloc[idx]
        day = pd.to_datetime(row['time'])
        lines = [f"日期: {day:%Y-%m-%d}",
                 f"开: {row['open']:.3f}  高: {row['high']:.3f}",
                 f"低: {row['low']:.3f}  收: {row['close']:.3f}"]
        prev_close = row.get('prev_close')  # 涨跌和前一交易日收盘比；没有前一天的数据时不显示
        if prev_close is not None and prev_close == prev_close and prev_close != 0:
            change = (row['close'] / prev_close - 1) * 100
            lines.append(f"涨跌: {change:+.2f}%")
        trades = self.daily_trades.get(f"{day:%Y%m%d}", {})
        for key, name in (('buys', '买入'), ('sells', '卖出')):
            items = trades.get(key) or []
            lines += [f"{name}: {item['volume']}股@{item['price']:.3f}" for item in items[:5]]
            if len(items) > 5:
                lines.append(f"{name}: 当天共 {len(items)} 笔")
        return '\n'.join(lines)

    def _on_mouse_release(self, event):
        """鼠标释放事件 - 完成框选缩放或点击打开日内图"""
        if self._zoom_start is None or event.button != 1:
            self._zoom_start = None
            return

        ax = self._zoom_start[2]
        x0, y0 = self._zoom_start[0], self._zoom_start[1]
        x1, y1 = event.xdata, event.ydata

        self._hover.show(None)  # 收起虚线框

        if x1 is None or y1 is None:
            self._zoom_start = None
            self.canvas.draw_idle()
            return

        # 判断是点击还是拖拽（使用相对偏移量判断）
        y_range = ax.get_ylim()
        price_range = y_range[1] - y_range[0] if y_range[1] != y_range[0] else 1
        is_click = abs(x1 - x0) < 0.5 and abs(y1 - y0) < price_range * 0.02

        if is_click:
            # 点击 - 如果在价格图上，尝试打开日内图
            if ax == self.ax_price and self.daily_kline_df is not None:
                x = int(round(x0))
                if 0 <= x < len(self.daily_kline_df):
                    row = self.daily_kline_df.iloc[x]
                    date_str = pd.to_datetime(row['time']).strftime('%Y%m%d')
                    self._zoom_start = None
                    self._show_intraday_chart(date_str)
                    return
        else:
            # 拖拽 - 框选缩放
            # 保存原始范围（如果还没保存）
            if self._original_xlim_price is None:
                self._original_xlim_price = self.ax_price.get_xlim()
                self._original_ylim_price = self.ax_price.get_ylim()
                self._original_xlim_pnl = self.ax_pnl.get_xlim()
                self._original_ylim_pnl = self.ax_pnl.get_ylim()

            # 横向范围两张图一起缩放，保持同一天上下对齐；纵向只缩放框选的那张
            for linked_ax in (self.ax_price, self.ax_pnl):
                linked_ax.set_xlim(min(x0, x1), max(x0, x1))
            ax.set_ylim(min(y0, y1), max(y0, y1))

        self._zoom_start = None
        self.canvas.draw_idle()

    def _reset_zoom(self):
        """重置缩放到原始范围"""
        if self._original_xlim_price is not None:
            self.ax_price.set_xlim(self._original_xlim_price)
            self.ax_price.set_ylim(self._original_ylim_price)
            self.ax_pnl.set_xlim(self._original_xlim_pnl)
            self.ax_pnl.set_ylim(self._original_ylim_pnl)
            self.canvas.draw_idle()

    def _create_trades_table(self):
        """创建交易明细表格"""
        self.trades_group = group = QGroupBox("交易明细")
        group.setStyleSheet(f"""
            QGroupBox {{
                font-size: {int(16 * self.font_scale)}px;
                font-weight: bold;
                background-color: #2d2d2d;
                border: 2px solid #404040;
                border-radius: 8px;
                padding: {int(10 * self.font_scale)}px;
            }}
            QGroupBox::title {{
                padding: 0 {int(8 * self.font_scale)}px;
                background-color: #2d2d2d;
            }}
        """)

        layout = QVBoxLayout()

        self.trades_table = QTableWidget()
        self.trades_table.setStyleSheet(f"""
            QTableWidget {{
                background-color: #2d2d2d;
                gridline-color: #404040;
                color: #e8e8e8;
                font-size: {int(14 * self.font_scale)}px;
            }}
            QTableWidget::item {{
                padding: {int(6 * self.font_scale)}px;
                border-bottom: 1px solid #404040;
            }}
            QHeaderView::section {{
                background-color: #333333;
                color: #e8e8e8;
                font-size: {int(14 * self.font_scale)}px;
                font-weight: bold;
                padding: {int(8 * self.font_scale)}px;
                border: none;
                border-right: 1px solid #404040;
                border-bottom: 2px solid #404040;
            }}
        """)

        self.trades_table.setColumnCount(13)
        self.trades_table.setHorizontalHeaderLabels([
            "交易时间", "交易方向", "成交价格", "成交数量",
            "成交金额", "手续费", "已实现盈亏", "累计已实现", "浮动盈亏", "总盈亏",
            "持仓资金", "可用资金", "总资产"
        ])
        self.trades_table.setAlternatingRowColors(True)
        header = self.trades_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        self.trades_table.setHorizontalScrollMode(QTableWidget.ScrollPerPixel)
        self.trades_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.trades_table.verticalHeader().setVisible(False)

        layout.addWidget(self.trades_table)
        group.setLayout(layout)
        return group

    def _on_stock_changed(self, index):
        """股票选择变化时的处理"""
        if index < 0 or index >= len(self.stock_list):
            return

        stock_code = self.stock_list[index]
        self._load_stock_data(stock_code)

    def _load_stock_data(self, stock_code):
        """加载指定股票的数据"""
        # 筛选该股票的交易记录
        stock_trades = self.trades_df[self.trades_df['code'] == stock_code].copy()

        if stock_trades.empty:
            self.stats_label.setText("无交易记录")
            return

        # 确保datetime列是datetime类型
        if 'datetime' in stock_trades.columns:
            stock_trades['datetime'] = pd.to_datetime(stock_trades['datetime'])
            stock_trades = stock_trades.sort_values('datetime', kind='mergesort')  # 稳定排序，同一时刻保持成交顺序

        # 重置索引，避免后续操作出错
        stock_trades = stock_trades.reset_index(drop=True)

        # 计算每笔交易的盈亏，同时获取最终持仓信息
        stock_trades, final_position, final_cost = self._calculate_trade_pnl(stock_trades)

        # 先换成这只股票的日K线：旧结果没有持仓明细时，浮动盈亏要用它的收盘价
        self.daily_kline_df = daily_kline_df = self._load_daily_kline(stock_code)

        # 更新统计信息（传入持仓信息用于计算未实现盈亏）
        self._update_stats(stock_trades, stock_code, final_position, final_cost)

        # 更新交易明细表格
        self._update_trades_table(stock_trades)

        # 保存当前股票代码
        self.current_stock = stock_code

        # 汇总每日交易
        self._summarize_daily_trades(stock_trades)

        # 更新图表（日K蜡烛图）
        self._update_chart(stock_trades, stock_code, daily_kline_df)

    def _summarize_daily_trades(self, stock_trades):
        """汇总每日交易"""
        self.daily_trades = {}
        for _, row in stock_trades.iterrows():
            trade_time = pd.to_datetime(row['datetime'])
            date_str = trade_time.strftime('%Y%m%d')
            if date_str not in self.daily_trades:
                self.daily_trades[date_str] = {'buys': [], 'sells': []}

            trade_info = {
                'time': trade_time,
                'price': row['price'],
                'volume': row['volume'],
                'action': row['action']
            }
            if row['action'] == 'buy':
                self.daily_trades[date_str]['buys'].append(trade_info)
            else:
                self.daily_trades[date_str]['sells'].append(trade_info)

    def _load_daily_kline(self, stock_code):
        """加载日K线数据"""
        cache_key = f"{stock_code}_1d_{self.dividend_type}"
        if cache_key in self.kline_cache:
            return self.kline_cache[cache_key]

        self.kline_load_error = None
        try:
            from khQTTools import kh_history_quiet, khHistory

            # 计算需要的K线数量
            start_dt = datetime.strptime(self.start_time, '%Y%m%d')
            end_dt = datetime.strptime(self.end_time, '%Y%m%d')
            bar_count = (end_dt - start_dt).days + 30  # 多取一些
            # khHistory 的语义是不包含 current_time；报表需要包含回测结束日，
            # 因此查询截止时间向后移动一天，再按原始区间过滤。
            query_end = (end_dt + timedelta(days=1)).strftime('%Y%m%d')
            fq = _dividend_type_to_fq(self.dividend_type)

            # 使用 khHistory 获取日K线
            with kh_history_quiet():
                data = khHistory(
                    symbol_list=stock_code,
                    fields=['open', 'high', 'low', 'close', 'volume'],
                    bar_count=bar_count,
                    fre_step='1d',
                    current_time=query_end,
                    fq=fq
                )

            if data and stock_code in data:
                df = data[stock_code].copy()
                if not df.empty:
                    # 筛选回测日期范围（结束日按全天计算，保留 09:30 时间戳的结束日K线）
                    df['time'] = pd.to_datetime(df['time'])
                    df['prev_close'] = df['close'].shift(1)
                    df = _filter_daily_kline_range(df, start_dt, end_dt)
                    df = df.reset_index(drop=True)

                    if not df.empty:
                        self.kline_cache[cache_key] = df
                        return df
                    self.kline_load_error = "数据库中没有回测区间内的日K线"
            else:
                self.kline_load_error = "行情数据源未返回该股票的日K线"
        except Exception as e:
            self.kline_load_error = str(e)
            logging.warning("加载 %s 日K线数据失败: %s", stock_code, e)

        return None

    def _load_intraday_kline(self, stock_code, date_str):
        """加载某一天的分钟K线，返回 (数据, 周期)；没有 1 分钟线时用 5 分钟线。"""
        # 复权方式与日线保持一致，并纳入缓存键，避免不同复权方式串用缓存
        fq = _dividend_type_to_fq(getattr(self, 'dividend_type', 'front'))
        for period, bar_count in (('1m', 250), ('5m', 50)):  # 一天的根数，略多取一点
            cache_key = f"{stock_code}_{date_str}_{period}_{fq}"
            if cache_key in self.kline_cache:
                return self.kline_cache[cache_key], period
            try:
                from khQTTools import kh_history_quiet, khHistory

                # khHistory 不包含 current_time；使用收盘后时间以保留 15:00 K线。
                with kh_history_quiet():
                    data = khHistory(
                        symbol_list=stock_code,
                        fields=['open', 'high', 'low', 'close', 'volume'],
                        bar_count=bar_count,
                        fre_step=period,
                        current_time=f"{date_str} 235959",
                        fq=fq
                    )
                df = data[stock_code].copy() if data and stock_code in data else pd.DataFrame()
                if not df.empty:
                    df['time'] = pd.to_datetime(df['time'])
                    df = df[df['time'].dt.strftime('%Y%m%d') == date_str].reset_index(drop=True)
                if not df.empty:
                    self.kline_cache[cache_key] = df
                    return df, period
            except Exception as e:
                logging.warning("加载 %s %s 的 %s 数据失败: %s", stock_code, date_str, period, e)

        return None, None

    def _calculate_trade_pnl(self, stock_trades):
        """计算每笔交易的盈亏

        使用成本法计算单只股票的盈亏：
        - 买入时记录成本（金额 + 手续费）
        - 卖出时计算盈亏 = 卖出金额 - 成本 - 手续费
        - 浮动盈亏 = 当前市值 - 持仓成本
        - 总盈亏 = 累计已实现盈亏 + 浮动盈亏

        Returns:
            (stock_trades, position, total_cost): 修改后的DataFrame、最终持仓、持仓成本
        """
        # 初始化盈亏列
        stock_trades['pnl'] = 0.0
        stock_trades['cum_pnl'] = 0.0
        stock_trades['unrealized_pnl'] = 0.0
        stock_trades['total_pnl'] = 0.0

        if len(stock_trades) == 0:
            return stock_trades, 0, 0

        # 使用成本法计算单只股票的盈亏
        position = 0      # 当前持仓数量
        total_cost = 0    # 持仓总成本（金额 + 手续费）
        cum_pnl = 0       # 累计已实现盈亏

        results = []
        for row in stock_trades.to_dict('records'):  # 逐行读写表格很慢，两万笔要十几秒
            action = row.get('action', '')
            volume = int(row.get('volume', 0))
            price = float(row.get('price', 0))
            amount = float(row.get('amount', 0))
            # 计算总手续费（佣金 + 印花税 + 过户费 + 流量费）
            commission = _trade_total_fee(row)

            if action == 'buy':
                # 买入：增加持仓和成本
                position += volume
                total_cost += amount + commission
                pnl = 0  # 买入时盈亏为0
            elif action == 'sell':
                # 卖出：计算盈亏
                if position > 0 and volume > 0:
                    # 计算卖出部分的成本（按比例分摊）；卖出量超过持仓时按持仓量计算
                    sell_vol = min(volume, position)
                    sell_cost = (total_cost / position) * sell_vol
                    sell_amount = amount * sell_vol / volume
                    # 盈亏 = 卖出金额 - 卖出成本 - 手续费
                    pnl = sell_amount - sell_cost - commission
                    # 更新剩余持仓成本
                    total_cost -= sell_cost
                else:
                    pnl = 0
                position -= volume
                if position <= 0:
                    position = 0
                    total_cost = 0
            else:
                pnl = 0

            cum_pnl += pnl

            # 计算浮动盈亏（当前市值 - 持仓成本）
            market_value = position * price
            unrealized_pnl = market_value - total_cost if position > 0 else 0

            # 总盈亏 = 累计已实现 + 浮动
            total_pnl = cum_pnl + unrealized_pnl

            results.append((pnl, cum_pnl, unrealized_pnl, total_pnl))

        stock_trades[['pnl', 'cum_pnl', 'unrealized_pnl', 'total_pnl']] = np.array(results, dtype=float)
        return stock_trades, position, total_cost

    def _update_stats(self, stock_trades, stock_code, final_position=0, final_cost=0):
        """更新统计信息"""
        total_trades = len(stock_trades)
        buy_trades = len(stock_trades[stock_trades['action'] == 'buy'])
        sell_trades = len(stock_trades[stock_trades['action'] == 'sell'])

        # 计算已实现盈亏（累计盈亏的最后一个值）
        if len(stock_trades) > 0 and 'cum_pnl' in stock_trades.columns:
            realized_pnl = stock_trades['cum_pnl'].iloc[-1]
        else:
            realized_pnl = stock_trades['pnl'].sum()

        # 未实现盈亏：用账户最后一天这只股票的市值；旧结果没有持仓明细时用日K线收盘价；都没有时为 None
        unrealized_pnl = 0
        if final_position > 0:
            held = held_market_values(self.daily_stats_df, stock_code)
            if held:
                unrealized_pnl = held[max(held)] - final_cost
            elif self.daily_kline_df is not None and len(self.daily_kline_df) > 0:
                unrealized_pnl = final_position * self.daily_kline_df['close'].iloc[-1] - final_cost
            else:
                unrealized_pnl = None

        # 计算胜率 - 与回测结果窗口同一规则：按成交价计算，不赚不亏的卖出、
        # 无持仓的卖出不计入分母
        win_rate = _price_win_rate(stock_trades) * 100

        def money(name, value):
            """红色代表盈利，绿色代表亏损，零不着色"""
            text = f"{name}: {value:+,.2f}" if round(value, 2) else f"{name}: 0.00"
            color = UP_COLOR if round(value, 2) > 0 else DOWN_COLOR if round(value, 2) < 0 else None
            return f"<span style='color: {color};'>{text}</span>" if color else text

        # 构建统计信息文本
        stats_text = f"共 {total_trades} 笔交易 (买入: {buy_trades}, 卖出: {sell_trades}) | "
        if unrealized_pnl is None:
            stats_text += f"{money('已实现', realized_pnl)} | 仍持有 {final_position:,.0f}，没有日K线，算不出浮动盈亏"
        else:
            stats_text += money('总盈亏', realized_pnl + unrealized_pnl)  # 总盈亏 = 已实现 + 未实现
            if final_position > 0:  # 如果有持仓，显示已实现和未实现盈亏
                stats_text += f" ({money('已实现', realized_pnl)}, {money('浮动', unrealized_pnl)})"

        stats_text += f" | 胜率: {win_rate:.1f}%"

        self.stats_label.setText(stats_text)

    MAX_TRADE_ROWS = 10000  # 明细表最多显示的笔数，与回测结果窗口一致

    def _update_trades_table(self, stock_trades):
        """更新交易明细表格"""
        from khQTTools import determine_pool_type

        table, total = self.trades_table, len(stock_trades)
        decimals = determine_pool_type(stock_trades['code'].iloc[:1].tolist())[1] if 'code' in stock_trades else 3
        rows = stock_trades.head(self.MAX_TRADE_ROWS)
        self.trades_group.setTitle("交易明细" if total <= len(rows) else f"交易明细（只列前 {len(rows):,} 笔，共 {total:,} 笔，全部在 trades.csv）")
        table.setUpdatesEnabled(False)
        try:
            table.setRowCount(len(rows))
            for i, row in enumerate(rows.to_dict('records')):
                when = pd.to_datetime(row.get('datetime', ''), errors='coerce')
                if pd.isna(when):
                    when_text = str(row.get('datetime', ''))
                else:
                    when_text = f"{when:%Y-%m-%d}" if when == when.normalize() else f"{when:%Y-%m-%d %H:%M:%S}"
                buy = row.get('action', '') == 'buy'
                cells = [(when_text, None), ("买入" if buy else "卖出", "#F44336" if buy else "#2196F3"),
                         (f"{float(row.get('price', 0)):.{decimals}f}", None), (f"{int(row.get('volume', 0)):,}", None),
                         (f"{float(row.get('amount', 0)):,.2f}", None), (f"{_trade_total_fee(row):.2f}", None)]
                for name in ('pnl', 'cum_pnl', 'unrealized_pnl', 'total_pnl'):
                    value = round(float(row.get(name, 0)), 2)  # 红赚绿亏，不赚不亏不上色
                    cells.append((f"{value:+,.2f}" if value else "0.00", None if not value else UP_COLOR if value > 0 else DOWN_COLOR))
                for name in ('market_value', 'cash', 'total_asset'):
                    value = row.get(name, 0.0)
                    cells.append((f"{float(value) if pd.notna(value) else 0.0:,.2f}", None))
                for column, (text, color) in enumerate(cells):
                    item = QTableWidgetItem(text)
                    item.setTextAlignment(Qt.AlignCenter if column < 2 else Qt.AlignRight | Qt.AlignVCenter)
                    if color:
                        item.setForeground(QColor(color))
                    table.setItem(i, column, item)
            table.resizeColumnsToContents()  # 分钟策略的时间带时分秒，固定列宽会被截成省略号
        finally:
            table.setUpdatesEnabled(True)

    def _update_chart(self, stock_trades, stock_code, kline_df=None):
        """更新图表 - 绘制日K蜡烛图"""
        # 清除旧图表
        self.ax_price.clear()
        self.ax_pnl.clear()

        # clear() 会清掉提示框和框选的虚线框，重新建一组
        self._hover_annotation = hover_box(self.ax_price)
        self._zoom_boxes = (zoom_box(self.ax_price), zoom_box(self.ax_pnl))
        self._hover.reset(self._hover_annotation, *self._zoom_boxes)

        if stock_trades.empty:
            self.canvas.draw()
            return

        # 获取交易数据 - 使用总盈亏（已实现+浮动）
        total_pnl = stock_trades['total_pnl'].values

        chart_title = f'{stock_code} 日K线 (框选放大/右键还原/点击日内)'
        if kline_df is not None and not kline_df.empty:
            first_day, first_trade = pd.to_datetime(kline_df['time'].iloc[0]), pd.to_datetime(stock_trades['datetime'].iloc[0])
            if first_trade.normalize() < first_day.normalize():
                chart_title += f'  {first_day:%Y-%m-%d} 之前没有日K线'
        if kline_df is not None and not kline_df.empty:
            kline_df = kline_df.reset_index(drop=True)
            n_bars = len(kline_df)

            # 绘制蜡烛图
            draw_candles(self.ax_price, kline_df)

            # 设置Y轴范围（需要在标记买卖点之前）
            price_min = kline_df['low'].min()
            price_max = kline_df['high'].max()
            price_range = price_max - price_min if price_max != price_min else 1
            offset = price_range * 0.15  # 留出标注空间
            self.ax_price.set_ylim(price_min - offset, price_max + offset)
            self.ax_price.set_xlim(-0.5, n_bars - 0.5)

            # 标记买卖点
            days = pd.to_datetime(kline_df['time']).dt.strftime('%Y%m%d')
            for key, side in (('buys', 'buy'), ('sells', 'sell')):
                marked = {day for day, trades in self.daily_trades.items() if trades[key]}
                draw_trade_marks(self.ax_price, kline_df, np.flatnonzero(days.isin(marked)), side)

            # 设置X轴标签
            self._set_daily_axis_labels(self.ax_price, kline_df)

            # 计算每日总盈亏曲线（使用每日收盘价计算浮动盈亏）
            daily_total_pnl = self._calculate_daily_total_pnl(stock_trades, kline_df)

            if len(daily_total_pnl) > 0:
                pnl_values = np.array(list(daily_total_pnl.values()), dtype=float)
                pnl_indices = np.arange(len(pnl_values))

                # 每天一格，和上面的 K 线对齐；正负分两次填色，切换的那天不留空
                self.ax_pnl.fill_between(pnl_indices, 0, np.maximum(pnl_values, 0), color=UP_COLOR, alpha=0.3, step='mid', linewidth=0)
                self.ax_pnl.fill_between(pnl_indices, 0, np.minimum(pnl_values, 0), color=DOWN_COLOR, alpha=0.3, step='mid', linewidth=0)
                self.ax_pnl.step(pnl_indices, pnl_values, color='#FFA500', linewidth=2, label='总盈亏', where='mid')
            self.ax_pnl.axhline(y=0, color='#808080', linestyle='--', alpha=0.5)
            self._set_daily_axis_labels(self.ax_pnl, kline_df)
            # 盈亏图和 K 线图用同一横轴范围，同一天上下对齐（盈亏图默认会按数据自动留边）
            self.ax_pnl.set_xlim(self.ax_price.get_xlim())
        else:
            # 降级方案：明确标注只显示成交点，避免两点折线被误认为K线。
            trade_prices = stock_trades['price'].values
            x_indices = list(range(len(trade_prices)))
            colors = ['#F44336' if action == 'buy' else '#2196F3'
                      for action in stock_trades['action']]
            self.ax_price.scatter(x_indices, trade_prices, c=colors, s=48, zorder=3)
            self.ax_pnl.step(x_indices, total_pnl, color='#FFA500', linewidth=2, label='总盈亏', where='post')
            labels = [pd.to_datetime(value).strftime('%m-%d')
                      for value in stock_trades['datetime']]
            for ax in (self.ax_price, self.ax_pnl):
                ax.set_xticks(x_indices)
                ax.set_xticklabels(labels)
                ax.set_xlim(-0.5, len(x_indices) - 0.5)
            reason = self.kline_load_error or '未取得回测区间内的日K线'
            if len(reason) > 80:
                reason = reason[:77] + '...'
            self.ax_price.text(
                0.5, 0.08,
                f'日K线加载失败，仅显示成交点\n{reason}',
                transform=self.ax_price.transAxes,
                ha='center', va='bottom', color='#FFB74D', fontsize=9,
                bbox=dict(boxstyle='round,pad=0.45', facecolor='#332B20',
                          edgecolor='#7A5A2A', alpha=0.95),
            )
            chart_title = f'{stock_code} 成交记录（日K线未加载）'

        self.ax_price.set_title(chart_title,
                                color='#e8e8e8', fontsize=int(11 * self.font_scale), fontweight='bold', pad=8)
        self.ax_price.set_ylabel('价格', color='#a0a0a0', fontsize=int(10 * self.font_scale), labelpad=2)

        self.ax_pnl.yaxis.set_major_formatter(FuncFormatter(format_amount_tick))
        self.ax_pnl.set_ylabel('盈亏', color='#a0a0a0', fontsize=int(9 * self.font_scale), labelpad=2)
        self.ax_pnl.legend(loc='upper left', fontsize=int(8 * self.font_scale))

        for ax in [self.ax_price, self.ax_pnl]:
            ax.set_facecolor('#2d2d2d')
            ax.tick_params(axis='both', colors='#a0a0a0', labelsize=int(9 * self.font_scale))
            ax.grid(True, linestyle='--', alpha=0.1, color='#808080')
            for spine in ax.spines.values():
                spine.set_color('#404040')

        # 添加水印到价格图
        self.ax_price.text(0.5, 0.5, 'khQuant',
                          horizontalalignment='center', verticalalignment='center',
                          transform=self.ax_price.transAxes, fontsize=60, alpha=0.1,
                          color='#888888', fontweight='bold',
                          zorder=0)

        # 保存原始视图范围
        self._original_xlim_price = self.ax_price.get_xlim()
        self._original_ylim_price = self.ax_price.get_ylim()
        self._original_xlim_pnl = self.ax_pnl.get_xlim()
        self._original_ylim_pnl = self.ax_pnl.get_ylim()

        self.canvas.draw()

    def _calculate_daily_total_pnl(self, stock_trades, kline_df):
        """每根日K线对应的总盈亏（已实现+浮动）{第几根: 总盈亏}。

        浮动部分用账户当天这只股票的市值，和上方的“总盈亏”是同一个数；分钟线和日线复权到不同日期时，
        拿日线收盘价乘持仓会差出一个分红。没有持仓明细的旧结果才用日线收盘价。
        """
        held = held_market_values(getattr(self, 'daily_stats_df', None), stock_trades['code'].iloc[0]) if 'code' in stock_trades and len(stock_trades) else {}
        trades = [(pd.to_datetime(trade['datetime']).strftime('%Y%m%d'), trade) for trade in stock_trades.to_dict('records')]
        position = total_cost = cum_realized_pnl = done = 0
        daily_pnl = {}
        for idx, (when, close_price) in enumerate(zip(pd.to_datetime(kline_df['time']), kline_df['close'])):
            day = when.strftime('%Y%m%d')
            # 这一天及之前还没算进来的成交；成交当天缺日K线时并到下一根，不会漏掉
            while done < len(trades) and trades[done][0] <= day:
                trade = trades[done][1]
                done += 1
                volume, amount, fee = trade['volume'], trade['amount'], _trade_total_fee(trade)
                if trade['action'] == 'buy':
                    total_cost += amount + fee
                    position += volume
                elif trade['action'] == 'sell':
                    if position > 0 and volume > 0:
                        # 卖出量超过持仓时按持仓量计算，与 khTradeStats 一致
                        sell_vol = min(volume, position)
                        sell_cost = (total_cost / position) * sell_vol
                        cum_realized_pnl += amount * sell_vol / volume - sell_cost - fee
                        total_cost -= sell_cost
                    position -= volume
                    if position <= 0:
                        position = total_cost = 0
            daily_pnl[idx] = cum_realized_pnl + (held.get(day, position * close_price) - total_cost if position > 0 else 0)

        return daily_pnl

    def _set_daily_axis_labels(self, ax, kline_df):
        """设置日K线X轴标签"""
        n_points = len(kline_df)
        if n_points == 0:
            return

        n_labels = min(8, n_points)  # 减少标签数量，避免拥挤
        step = max(1, n_points // n_labels)

        tick_positions = list(range(0, n_points, step))
        days = pd.to_datetime(kline_df['time'])
        day_format = '%m-%d' if days.iloc[0].year == days.iloc[-1].year else '%Y-%m-%d'  # 跨年时带上年份
        tick_labels = [days.iloc[pos].strftime(day_format)
                      for pos in tick_positions if pos < len(kline_df)]

        ax.set_xticks(tick_positions[:len(tick_labels)])
        ax.set_xticklabels(tick_labels, rotation=0, ha='center')  # 水平显示

    def _show_intraday_chart(self, date_str):
        """显示日内分钟图"""
        if not self.current_stock:
            return

        # 加载日内K线数据
        intraday_df, period = self._load_intraday_kline(self.current_stock, date_str)

        if intraday_df is None or intraday_df.empty:
            day = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
            QMessageBox.warning(self, "数据缺失",
                f"{self.current_stock} 在 {day} 没有 1 分钟线，也没有 5 分钟线。\n"
                "先到“数据管理”补充这一天的分钟线，再点开日内图。")
            return

        # 创建日内图窗口
        dialog = IntradayChartDialog(
            self.current_stock, date_str, intraday_df,
            self.daily_trades.get(date_str, {'buys': [], 'sells': []}),
            period, self.font_scale, self
        )
        dialog.exec_()

    def _apply_dark_theme(self):
        """应用深色主题"""
        self.setStyleSheet(DARK_SCROLLBAR_QSS + f"""
            QMainWindow {{
                background-color: #2b2b2b;
            }}
            QWidget {{
                background-color: #2b2b2b;
                color: #e8e8e8;
            }}
            QLabel {{
                color: #e8e8e8;
            }}
            QGroupBox {{
                color: #e8e8e8;
            }}
            QTableWidget {{
                alternate-background-color: #333333;
            }}
        """)


class IntradayChartDialog(QDialog):
    """日内分钟图对话框"""

    def __init__(self, stock_code, date_str, kline_df, trades, period, font_scale, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.stock_code = stock_code
        self.date_str = date_str
        self.kline_df = kline_df
        self.trades = trades
        self.period = period
        self.font_scale = font_scale

        self._setup_dark_titlebar()
        self._init_ui()

    def _setup_dark_titlebar(self):
        """设置深色标题栏"""
        try:
            from ctypes import windll, c_int, byref, sizeof
            DWMWA_USE_IMMERSIVE_DARK_MODE = 20
            DWMWA_CAPTION_COLOR = 35
            windll.dwmapi.DwmSetWindowAttribute(
                int(self.winId()), DWMWA_USE_IMMERSIVE_DARK_MODE,
                byref(c_int(2)), sizeof(c_int))
            caption_color = c_int(0x2b2b2b)
            windll.dwmapi.DwmSetWindowAttribute(
                int(self.winId()), DWMWA_CAPTION_COLOR,
                byref(caption_color), sizeof(caption_color))
        except:
            pass

    def _init_ui(self):
        """初始化UI"""
        self.date_display = f"{self.date_str[:4]}-{self.date_str[4:6]}-{self.date_str[6:]}"
        self.setWindowTitle(f"{self.stock_code} {self.date_display} 日内走势 ({self.period})")
        self.resize(int(900 * self.font_scale), int(500 * self.font_scale))

        layout = QVBoxLayout()
        layout.setContentsMargins(10, 10, 10, 10)

        # 创建matplotlib图表
        self.figure = Figure(figsize=(10, 5), facecolor='#2d2d2d')
        self.canvas = exact_chart(FigureCanvas(self.figure))

        self.ax = self.figure.add_subplot(111)
        self.ax.set_position([0.06, 0.10, 0.92, 0.82])  # 调整位置确保标题和标签显示完整
        self.ax.set_facecolor('#2d2d2d')

        # 绘制分钟K线
        self._draw_intraday_chart(self.ax)

        # 保存原始视图范围
        self._original_xlim = self.ax.get_xlim()
        self._original_ylim = self.ax.get_ylim()

        # 框选缩放的起点；提示框和框选的虚线框都在悬停层上
        self._zoom_start = None
        self._hover = HoverLayer(self.canvas)
        self._hover_annotation, self._zoom_box = self._hover.reset(hover_box(self.ax), zoom_box(self.ax))

        # 保存K线数据用于悬停提示
        self._kline_df_indexed = self.kline_df.reset_index(drop=True)

        # 连接鼠标事件
        self.canvas.mpl_connect('button_press_event', self._on_mouse_press)
        self.canvas.mpl_connect('button_release_event', self._on_mouse_release)
        self.canvas.mpl_connect('motion_notify_event', self._on_mouse_move)
        self.canvas.mpl_connect('resize_event', self._on_canvas_resize)

        layout.addWidget(self.canvas)

        self.setLayout(layout)
        self.setStyleSheet("""
            QDialog { background-color: #2b2b2b; }
            QWidget { background-color: #2b2b2b; color: #e8e8e8; }
        """)

        self.canvas.draw()

    def closeEvent(self, event):
        """分钟图是临时窗口，关闭后立即释放 Matplotlib 资源。"""
        try:
            if getattr(self, 'canvas', None) is not None:
                self.canvas.close()
            if getattr(self, 'figure', None) is not None:
                self.figure.clear()
                plt.close(self.figure)
            self.kline_df = None
            self.trades = {}
        except Exception as exc:
            logging.warning(f"关闭分钟图时释放资源失败: {exc}")
        event.accept()

    def _on_canvas_resize(self, event):
        """画布大小改变时调整布局"""
        if event.width > 0 and event.height > 0:
            left_margin = max(0.05, 62 * self.font_scale / event.width)  # 放得下“1.5万”这样的刻度和纵轴标题
            right_margin = 0.98
            width = right_margin - left_margin
            self.ax.set_position([left_margin, 0.10, width, 0.82])

    def _on_mouse_press(self, event):
        """鼠标按下事件"""
        if event.inaxes != self.ax:
            return
        if event.button == 1:  # 左键 - 开始框选
            self._zoom_start = (event.xdata, event.ydata)
        elif event.button == 3:  # 右键 - 恢复原始视图
            self.ax.set_xlim(self._original_xlim)
            self.ax.set_ylim(self._original_ylim)
            self.canvas.draw_idle()

    def _on_mouse_move(self, event):
        """鼠标移动事件 - 框选和悬停提示"""
        inside = event.inaxes == self.ax
        if self._zoom_start is not None:
            if inside:
                (x0, y0), x1, y1 = self._zoom_start, event.xdata, event.ydata
                self._hover.show(('框选', x1, y1), lambda: self._zoom_box.set(xy=(x0, y0), width=x1 - x0, height=y1 - y0, visible=True))
            return

        idx = int(round(event.xdata)) if inside else -1
        if 0 <= idx < len(self._kline_df_indexed):
            self._hover.show(idx, lambda: place_hover_box(
                self._hover_annotation, idx, self._kline_df_indexed['high'].iloc[idx], self._bar_hover_text(idx)))
        else:
            self._hover.show(None)

    def _bar_hover_text(self, idx):
        """某一根分钟线的提示内容。"""
        row = self._kline_df_indexed.iloc[idx]
        lines = [f"时间: {pd.to_datetime(row['time']):%H:%M}",
                 f"开: {row['open']:.3f}  高: {row['high']:.3f}",
                 f"低: {row['low']:.3f}  收: {row['close']:.3f}"]
        for key, name in (('buys', '买入'), ('sells', '卖出')):
            lines += [f"{name}: {trade['volume']}股@{trade['price']:.3f}" for trade in self.trades.get(key, [])
                      if self._bar_of(trade) == idx][:6]
        return '\n'.join(lines)

    def _bar_of(self, trade):
        """成交落在哪一根分钟线上：时间最近的那根，和图上的标记一致。"""
        return int(np.abs(pd.to_datetime(self.kline_df['time']) - pd.to_datetime(trade['time'])).to_numpy().argmin())

    def _on_mouse_release(self, event):
        """鼠标释放事件"""
        if self._zoom_start is None or event.button != 1:
            self._zoom_start = None
            return
        x0, y0 = self._zoom_start
        x1, y1 = event.xdata, event.ydata
        self._hover.show(None)  # 收起虚线框
        if x1 is None or y1 is None:
            self._zoom_start = None
            self.canvas.draw_idle()
            return
        if abs(x1 - x0) > 0.5 and abs(y1 - y0) > 0.001:
            self.ax.set_xlim(min(x0, x1), max(x0, x1))
            self.ax.set_ylim(min(y0, y1), max(y0, y1))
        self._zoom_start = None
        self.canvas.draw_idle()

    def _draw_intraday_chart(self, ax):
        """绘制日内分钟图"""
        kline_df = self.kline_df.reset_index(drop=True)
        n_bars = len(kline_df)

        if n_bars == 0:
            return

        draw_candles(ax, kline_df, wick_width=0.8, min_body=0.0001)

        # 获取价格范围用于计算标注偏移
        ax.set_xlim(-1, n_bars)
        all_lows = kline_df['low'].values
        all_highs = kline_df['high'].values
        price_min, price_max = all_lows.min(), all_highs.max()
        price_range = price_max - price_min if price_max != price_min else 1
        offset = price_range * 0.08
        ax.set_ylim(price_min - offset * 2, price_max + offset * 2)

        # 标记买卖点
        for key, side in (('buys', 'buy'), ('sells', 'sell')):
            draw_trade_marks(ax, kline_df, np.array(sorted({self._bar_of(trade) for trade in self.trades.get(key, [])}), dtype=int), side, size=8)

        # 设置X轴标签
        n_labels = min(8, n_bars)
        step = max(1, n_bars // n_labels)
        tick_positions = list(range(0, n_bars, step))
        tick_labels = [pd.to_datetime(kline_df.iloc[pos]['time']).strftime('%H:%M')
                      for pos in tick_positions if pos < n_bars]

        ax.set_xticks(tick_positions[:len(tick_labels)])
        ax.set_xticklabels(tick_labels, rotation=0, ha='center')  # 水平显示

        ax.set_title(f'{self.stock_code} {self.date_display} 日内 (框选放大/右键还原)',
                    color='#e8e8e8', fontsize=int(11 * self.font_scale), fontweight='bold', pad=8)
        ax.set_ylabel('价格', color='#a0a0a0', fontsize=int(10 * self.font_scale), labelpad=2)
        ax.set_xlabel('时间', color='#a0a0a0', fontsize=int(10 * self.font_scale), labelpad=2)
        ax.tick_params(axis='both', colors='#a0a0a0', labelsize=int(9 * self.font_scale))
        ax.grid(True, linestyle='--', alpha=0.1, color='#808080')
        for spine in ax.spines.values():
            spine.set_color('#404040')

        # 添加水印
        ax.text(0.5, 0.5, 'khQuant',
               horizontalalignment='center', verticalalignment='center',
               transform=ax.transAxes, fontsize=60, alpha=0.1,
               color='#888888', fontweight='bold',
               zorder=0)
