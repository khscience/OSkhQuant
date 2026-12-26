# coding: utf-8
"""来源不带停牌标志（通达信、Tushare、BaoStock）时，日线里有成交量的行记 0，不能存成空值被当停牌。"""
from __future__ import annotations

import pandas as pd
import pytest

from duckdb_storage.stock_db import StockDB

STOCK = "600919.SH"


def _frame(rows, **extra):
    """rows: [(时间, 收盘价, 成交量手)]；extra 里可以另带整列（如 suspendFlag）。"""
    frame = pd.DataFrame(
        {
            "time": pd.to_datetime([r[0] for r in rows]),
            "open": [r[1] for r in rows],
            "high": [r[1] for r in rows],
            "low": [r[1] for r in rows],
            "close": [r[1] for r in rows],
            "volume": [r[2] for r in rows],
            "amount": [None if r[2] is None else r[1] * r[2] * 100 for r in rows],
        }
    )
    for key, values in extra.items():
        frame[key] = values
    return frame


@pytest.fixture()
def stock_db(tmp_path):
    db = StockDB(STOCK, str(tmp_path))
    try:
        yield db
    finally:
        db.close(skip_checkpoint=True)


def _flags(db, table="kline_1d"):
    rows = db.conn.execute(
        f"SELECT strftime(time, '%Y%m%d'), suspendFlag FROM {table} ORDER BY time"
    ).fetchall()
    return {day: flag for day, flag in rows}


def test_daily_without_flag_marks_traded_rows_zero(stock_db):
    """有成交量 → 0；成交量为 0 或缺失 → 留空（不能据此认定停牌）。"""
    frame = _frame([
        ("2026-12-02", 13.60, 1020373.28),   # 通达信的股数 ÷ 100，带小数手
        ("2026-12-03", 13.60, 0.0),
        ("2026-12-04", 13.62, 950000.0),
        ("2026-12-07", 13.62, None),
    ])
    assert "suspendFlag" not in frame.columns
    assert stock_db.save_kline(frame, "1d", overwrite=True) == 4
    assert _flags(stock_db) == {"20261202": 0, "20261203": None, "20261204": 0, "20261207": None}


def test_caller_provided_flag_is_kept_as_is(stock_db):
    """QMT 这类自带标志的来源原样保存，包括停牌的 1 和调用方给的空值。"""
    frame = _frame(
        [("2026-12-02", 13.60, 1000.0), ("2026-12-03", 13.60, 0.0), ("2026-12-04", 13.62, 900.0)],
        suspendFlag=[0, 1, None],
    )
    stock_db.save_kline(frame, "1d", overwrite=True)
    assert _flags(stock_db) == {"20261202": 0, "20261203": 1, "20261204": None}


def test_overwrite_without_flag_never_changes_existing_flag(stock_db):
    """已有行的标志不因换来源覆写而改变；同一批里的新日期照常记 0。"""
    stock_db.save_kline(
        _frame([("2026-12-02", 13.60, 1000.0), ("2026-12-03", 13.60, 0.0)], suspendFlag=[0, 1]),
        "1d", overwrite=True,
    )
    stock_db.save_kline(
        _frame([("2026-12-02", 13.61, 1001.5), ("2026-12-03", 13.60, 5.0), ("2026-12-04", 13.62, 900.0)]),
        "1d", overwrite=True,
    )
    assert _flags(stock_db) == {"20261202": 0, "20261203": 1, "20261204": 0}


def test_merge_missing_fills_empty_flag_of_existing_traded_row(stock_db):
    """增量补空值：已有行标志为空、这次来的行有成交量 → 补成 0；已有的 1 不动。"""
    stock_db.save_kline(
        _frame([("2026-12-02", 13.60, 1000.0), ("2026-12-03", 13.60, 0.0)], suspendFlag=[None, 1]),
        "1d", overwrite=True,
    )
    assert _flags(stock_db) == {"20261202": None, "20261203": 1}
    stock_db.save_kline(
        _frame([("2026-12-02", 13.60, 1000.0), ("2026-12-03", 13.60, 7.0)]),
        "1d", overwrite=False, merge_missing=True,
    )
    assert _flags(stock_db) == {"20261202": 0, "20261203": 1}


def test_minute_bars_are_not_touched(stock_db):
    frame = _frame([("2026-12-02 09:31", 13.60, 100.0), ("2026-12-02 09:32", 13.61, 0.0)])
    stock_db.save_kline(frame, "1m", overwrite=True)
    assert set(_flags(stock_db, "kline_1m").values()) == {None}


def test_frame_without_volume_is_not_touched(stock_db):
    """只带时间和价格的局部写入（没有成交量）不推断标志。"""
    frame = _frame([("2026-12-02", 13.60, 1000.0)]).drop(columns=["volume", "amount"])
    stock_db.save_kline(frame, "1d", overwrite=True)
    assert _flags(stock_db) == {"20261202": None}
