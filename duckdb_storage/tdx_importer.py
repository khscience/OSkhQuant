"""Validate native tqcenter bars before opening any write connection."""
from __future__ import annotations
from datetime import timedelta
import hashlib
import json

import numpy as np
import pandas as pd

from .tdx_common import (PERIODS, PROFILE, RAW_COLUMNS, SDK_ROW_LIMIT, TdxError, parse_date, source_volume_unit,
                         validate_symbol)
from .units import normalize_kline_units


def normalize_records(records, stock, period, start, end, *, adjusted=False):
    validate_symbol(stock)
    if period not in PERIODS:
        raise TdxError("UNSUPPORTED_PERIOD", "tdx只支持 1d/1m/5m")
    volume_unit = source_volume_unit(stock, period)
    frame = records.copy() if isinstance(records, pd.DataFrame) else pd.DataFrame(records)
    if frame.empty:
        return pd.DataFrame(columns=RAW_COLUMNS)
    missing = set(RAW_COLUMNS) - set(frame)
    if missing:
        raise TdxError("TDX_RESPONSE_INVALID", f"缺少字段：{sorted(missing)}")
    frame = frame[RAW_COLUMNS].copy()
    frame.time = pd.to_datetime(frame.time, errors="raise")
    if frame.time.dt.tz is not None or frame.time.isna().any():
        raise TdxError("TDX_TIME_INVALID", "需要中国市场本地时间，不接受空值/混合时区")
    if (frame.time < pd.Timestamp(start)).any() or (frame.time >= pd.Timestamp(end) + pd.Timedelta(days=1)).any():
        raise TdxError("TDX_RANGE_MISMATCH", "源返回值超出请求范围，拒绝静默裁剪")
    if period == "1d":
        frame.time = frame.time.dt.normalize() + pd.Timedelta(hours=9, minutes=30)
    else:
        minutes = frame.time.dt.hour * 60 + frame.time.dt.minute
        step = 1 if period == "1m" else 5
        valid = (((minutes >= 570 + step) & (minutes <= 690)) |
                 ((minutes >= 780 + step) & (minutes <= 900))) & ((minutes % step) == 0)
        if not valid.all() or not frame.time.eq(frame.time.dt.floor("min")).all():
            raise TdxError("TDX_TIME_INVALID", "分钟标签与已验证的结束时刻网格不符")
    if frame.time.duplicated().any():
        raise TdxError("TDX_DUPLICATE_TIME", "同一页含重复时间键")
    for name in RAW_COLUMNS[1:]:
        frame[name] = pd.to_numeric(frame[name], errors="raise").astype(float)
        if name != "amount" and not np.isfinite(frame[name]).all():
            raise TdxError("TDX_RESPONSE_INVALID", f"{name} 有空值或非有限值")
        if name == "amount" and np.isinf(frame[name]).any():
            raise TdxError("TDX_RESPONSE_INVALID", "amount 有非有限值")
    prices = frame[["open", "high", "low", "close"]]
    if (not adjusted and (prices <= 0).any().any()) or (frame.high < prices.max(axis=1)).any() or (frame.low > prices.min(axis=1)).any():
        raise TdxError("TDX_PRICE_INVALID", "原始 OHLC 范围错误或全零占位")
    if (frame.volume < 0).any() or (frame.amount.dropna() < 0).any():
        raise TdxError("TDX_UNIT_INVALID", "量额不能为负")
    # 已按统一单位契约标准化过的帧（重复标准化）不再按源单位核对。
    already_normalized = frame.attrs.get("khquant_unit_contract") is not None
    outliers = []
    if not adjusted and volume_unit == "shares" and not already_normalized:
        outliers = check_unit_consistency(frame)
    result = normalize_kline_units(frame.sort_values("time").reset_index(drop=True),
                                   source_volume_unit=volume_unit, amount_multiplier=10000)
    result.attrs["tdx_time_profile"] = PROFILE
    if outliers:
        result.attrs["tdx_unit_outliers"] = outliers
    return result



# 护栏针对的是整体量级（股↔手是 100 倍、万元↔元是 10000 倍），不是单根精度：
# 早年数据成交额只保留到 0.1 万元甚至更粗（实测平安银行 1991 年 200 股、额记 1.0 万元），
# 个别历史根本身也有源端异常（实测平安银行 1995-11-17 量额差约 100 倍，仅此一根）。
# 规则：成交均价/当根中价 的中位数须在 [0.8, 1.25]，且越出 [1/5, 5] 倍的根不超过 5%。
# 零星越界根按源值保存，不改数，只在结果里列出供核查。
_MEDIAN_BAND = (0.8, 1.25)
_ROW_BAND = (0.2, 5.0)
_MAX_OUTLIER_SHARE = 0.05


def check_unit_consistency(frame):
    """v2 单位护栏：原始价股票/ETF 的成交均价须与价格同一量级。

    返回零星越界根的时间列表（可能为空）；整体量级不符时抛 TDX_UNIT_INVALID。
    输入为换算前的源值：volume 为股/份，amount 为万元。指数与复权价不适用。
    """
    rows = frame[(frame.volume > 0) & frame.amount.notna() & (frame.amount > 0)]
    if rows.empty:
        return []
    ratio = (rows.amount * 10000.0 / rows.volume) / ((rows.low + rows.high) / 2.0)
    median = float(ratio.median())
    bad = (ratio < _ROW_BAND[0]) | (ratio > _ROW_BAND[1])
    share = float(bad.mean())
    if not _MEDIAN_BAND[0] <= median <= _MEDIAN_BAND[1] or share > _MAX_OUTLIER_SHARE:
        first = rows[bad].iloc[0] if bad.any() else rows.iloc[0]
        raise TdxError("TDX_UNIT_INVALID",
                       f"成交均价与价格不在同一量级（均价/中价中位数 {median:.3g}，越界 {int(bad.sum())}/{len(rows)} 根；"
                       f"例 {pd.Timestamp(first.time)}：额 {first.amount} 万元 / 量 {first.volume} 股，"
                       f"价 {first.low}–{first.high}）；SDK 量额单位可能已变化，停止入库")
    return [pd.Timestamp(t).isoformat() for t in rows.time[bad]]


def windows(start, end, period):
    left, right = parse_date(start), parse_date(end)
    # 日线自 1990 年起全历史约 8500 根，远小于单次上限（SDK_ROW_LIMIT），一次取完整个区间；
    # 以前按 365 天一页，2015 年起每只要十几次取数和写库，全市场很慢。真碰到上限时
    # fetch_pages 仍会对半拆分。分钟线不变。
    days = {"1d": 365 * 40, "1m": 20, "5m": 60}[period]
    while left <= right:
        stop = min(right, left + timedelta(days=days - 1))
        yield left.strftime("%Y%m%d"), stop.strftime("%Y%m%d")
        left = stop + timedelta(days=1)


def frame_digest(frame, columns=RAW_COLUMNS):
    rows = []
    for row in frame.sort_values("time")[columns].itertuples(index=False, name=None):
        rows.append([pd.Timestamp(row[0]).isoformat()] + [None if pd.isna(x) else float(x).hex() for x in row[1:]])
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def fetch_pages(client, stock, period, start, end, refresh=False):
    """Yield bounded native pages; split cap hits, never retry an empty result."""
    queue = list(windows(start, end, period))
    first = True
    previous = None
    while queue:
        left, right = queue.pop(0)
        response = client.fetch(stock, period, left, right, refresh=refresh and first)
        first = False
        records = response["records"]
        if len(records) >= SDK_ROW_LIMIT:
            a, b = parse_date(left), parse_date(right)
            if a == b:
                raise TdxError("TDX_PAGE_LIMIT", "单日响应达到上限，不能证明未截断")
            mid = a + (b - a) // 2
            queue[0:0] = [(left, mid.strftime("%Y%m%d")), ((mid + timedelta(days=1)).strftime("%Y%m%d"), right)]
            continue
        frame = normalize_records(records, stock, period, left, right)
        if not frame.empty:
            if previous is not None and frame.time.min() <= previous:
                raise TdxError("TDX_PAGE_NO_PROGRESS", "分页时间未推进")
            previous = frame.time.max()
        yield frame, dict(response, records=None, start=left, end=right)
