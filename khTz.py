# coding: utf-8
"""行情时间统一按上海时区（北京时间）换算，与运行机器的时区无关（v3.5.0，2026-12-13）。

背景：DuckDB/QMT 的行情时间多为秒/毫秒时间戳（绝对时刻）。原先多处用
``datetime.fromtimestamp(ts)`` / ``naive_dt.timestamp()`` 换算，默认取本机时区。
本机不是 UTC+8（例如 Windows 时区设为东南亚 UTC+7，或打包版不认 TZ 环境变量）时，
分钟/tick 回测的 K 线对齐、成交时间整体偏移，结果随机器而变。

本模块提供唯一的换算入口：
- cn_fromtimestamp(ts)   时间戳 → 北京时间墙钟（naive datetime）
- cn_timestamp(dt)       北京时间墙钟（naive）→ 秒级时间戳；aware datetime 直接取其时间戳
- cn_now() / cn_today()  当前北京时间 / 北京日期（判断交易时段、"今天"等）
- cn_utc_offset_seconds(ts)  该时刻北京时间相对 UTC 的偏移秒数

固定按 UTC+8 换算（北京时间自 1991 年起无夏令时）。与 Windows "China Standard Time"、
TZ=CST-8 以及 duckdb_storage.xtdata_adapter 读库口径一致，原有金标准在中国时区机器上的结果不变。
（pandas tz_localize('Asia/Shanghai') 含 1986–1991 夏令时，仅这几年夏季会有 1 小时差，属既有口径。）
日志时间、文件修改时间、运行耗时等属于用户本机的墙钟时间，不走本模块。
"""
import datetime as _dt


CN_UTC_OFFSET_SECONDS = 8 * 3600
CN_TZ = _dt.timezone(_dt.timedelta(seconds=CN_UTC_OFFSET_SECONDS), "Asia/Shanghai")


def _to_seconds(ts):
    """秒或毫秒时间戳统一为秒（>1e10 视为毫秒，与框架原有判断一致）。"""
    ts = float(ts)
    return ts / 1000.0 if abs(ts) > 1e10 else ts


def cn_fromtimestamp(ts, auto_ms=False):
    """时间戳 → 北京时间 naive datetime。auto_ms=True 时自动识别毫秒。"""
    seconds = _to_seconds(ts) if auto_ms else float(ts)
    return _dt.datetime.fromtimestamp(seconds, CN_TZ).replace(tzinfo=None)


def cn_localize(dt):
    """北京时间 naive datetime → 带时区 datetime；已带时区的原样返回。"""
    if dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=CN_TZ)


def cn_timestamp(dt):
    """北京时间 naive datetime（或带时区 datetime）→ 秒级时间戳（float）。"""
    return cn_localize(dt).timestamp()


def cn_now():
    """当前北京时间（naive）。"""
    return _dt.datetime.now(CN_TZ).replace(tzinfo=None)


def cn_today():
    """当前北京日期。"""
    return cn_now().date()


def cn_utc_offset_seconds(ts):
    """秒级时间戳对应时刻，北京时间相对 UTC 的偏移（秒），固定 28800。"""
    return float(CN_UTC_OFFSET_SECONDS)
