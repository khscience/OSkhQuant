# coding: utf-8
"""3.5.0 数据写入防护移植。

1. 零价 K 线：有成交但提供的价格全为 0、或收盘价 <=0/无效，即使缺部分价格列也要拒绝写入；
   update_kline_columns 改原始价格列时拒绝 <=0。
2. 缓存包源签名计入 .db.wal：未 checkpoint 的改动不再命中旧包。
"""
import pandas as pd
import pytest

from duckdb_storage.data_quality import (
    MarketDataQualityError,
    invalid_traded_kline_mask,
    validate_kline_quality,
)


def _f(**cols):
    base = {"time": pd.to_datetime(["2024-01-02 09:30", "2024-01-03 09:30"])}
    base.update(cols)
    return pd.DataFrame(base)


def test_all_zero_ohlc_with_volume_still_rejected():
    df = _f(open=[0.0, 10], high=[0.0, 10], low=[0.0, 10], close=[0.0, 10], volume=[5, 5])
    assert invalid_traded_kline_mask(df).tolist() == [True, False]


def test_close_zero_with_other_prices_rejected():
    df = _f(open=[10.0, 10], high=[10.5, 10], low=[9.8, 10], close=[0.0, 10], volume=[5, 5])
    assert invalid_traded_kline_mask(df).tolist() == [True, False]


def test_negative_close_rejected():
    df = _f(open=[10.0, 10], high=[10.5, 10], low=[9.8, 10], close=[-0.25, 10], amount=[100.0, 100.0])
    assert invalid_traded_kline_mask(df).tolist() == [True, False]


def test_partial_columns_zero_close_rejected():
    df = _f(close=[0.0, 10.0], volume=[5, 5])
    with pytest.raises(MarketDataQualityError, match="收盘价"):
        validate_kline_quality(df, stock_code="600421.SH", period="1d")


def test_partial_columns_all_zero_prices_rejected():
    df = _f(open=[0.0, 10.0], high=[0.0, 10.0], volume=[5, 5])
    assert invalid_traded_kline_mask(df).tolist() == [True, False]


def test_partial_columns_valid_close_allowed():
    df = _f(close=[10.25, 10.3], volume=[12, 13])
    validate_kline_quality(df, stock_code="600421.SH", period="1d")


def test_partial_columns_missing_open_value_allowed():
    df = _f(open=[float("nan"), 10.0], close=[10.0, 10.0], volume=[5, 5])
    assert not invalid_traded_kline_mask(df).any()


def test_zero_prices_without_trade_allowed():
    df = _f(open=[0.0, 0.0], high=[0.0, 0.0], low=[0.0, 0.0], close=[0.0, 0.0], volume=[0, 0], amount=[0.0, 0.0])
    assert not invalid_traded_kline_mask(df).any()


def test_no_price_columns_allowed():
    df = _f(volume=[5, 5])
    assert not invalid_traded_kline_mask(df).any()


def test_tick_skipped():
    df = _f(close=[0.0, 0.0], volume=[5, 5])
    validate_kline_quality(df, period="tick")


def test_save_kline_rejects_partial_zero_close(tmp_path):
    from duckdb_storage.stock_db import StockDB

    db = StockDB("600421.SH", str(tmp_path))
    try:
        good = _f(open=[10.0, 10.1], high=[10.2, 10.3], low=[9.9, 10.0], close=[10.1, 10.2], volume=[5, 6])
        assert db.save_kline(good, "1d") == 2
        bad = _f(close=[0.0, 10.2], volume=[5, 6])
        with pytest.raises(MarketDataQualityError):
            db.save_kline(bad, "1d", overwrite=True)
        assert db.get_kline("1d")["close"].tolist() == [10.1, 10.2]
    finally:
        db.close(skip_checkpoint=True)


def test_update_kline_columns_rejects_nonpositive_raw_price(tmp_path):
    from duckdb_storage.stock_db import StockDB

    db = StockDB("600421.SH", str(tmp_path))
    try:
        good = _f(open=[10.0, 10.1], high=[10.2, 10.3], low=[9.9, 10.0], close=[10.1, 10.2], volume=[5, 6])
        db.save_kline(good, "1d")
        with pytest.raises(MarketDataQualityError, match="≤0"):
            db.update_kline_columns(_f(close=[0.0, 10.5]), "1d", ["close"])
        assert db.get_kline("1d")["close"].tolist() == [10.1, 10.2]
        # 复权列更新不受影响
        assert db.update_kline_columns(_f(close_front=[9.0, 9.1]), "1d", ["close_front"]) == 2
        # 原始价为空值时 COALESCE 保留旧值，不算坏值
        assert db.update_kline_columns(_f(close=[float("nan"), 10.4]), "1d", ["close"]) == 1
        assert db.get_kline("1d")["close"].tolist() == [10.1, 10.4]
    finally:
        db.close(skip_checkpoint=True)


def test_wal_only_changes_invalidate_pack_signature(tmp_path):
    """改动只留在 .db.wal 时（.db 大小/时间不变），缓存包签名要变；没有 .wal 时与旧版一致。"""
    from duckdb_storage.parquet_cache_pack import _source_signature, _stock_db_path

    db = _stock_db_path(str(tmp_path), "000001.SZ")
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"x" * 16)
    sig0 = _source_signature(str(tmp_path), ["000001.SZ"])
    wal = db.parent / (db.name + ".wal")
    wal.write_bytes(b"w" * 8)
    sig1 = _source_signature(str(tmp_path), ["000001.SZ"])
    assert sig1 != sig0
    wal.write_bytes(b"w" * 24)
    assert _source_signature(str(tmp_path), ["000001.SZ"]) != sig1
    wal.unlink()
    assert _source_signature(str(tmp_path), ["000001.SZ"]) == sig0
