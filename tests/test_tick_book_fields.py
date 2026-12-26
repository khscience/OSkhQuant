"""tick 回测：勾选的五档盘口要能读到；tick 没有复权价，选了复权也按原始价读。"""
import pandas as pd
import pytest

from duckdb_storage import xtdata_adapter
from duckdb_storage.manager import DuckDBManager
from duckdb_storage.stock_db import StockDB, expand_tick_book_fields

CODE = "000001.SZ"
BOOK = [f"askPrice{level}" for level in range(1, 6)]


def _make_root(root, *, drop=()):
    (root / "SZ").mkdir(parents=True)
    DuckDBManager(str(root)).close_all()
    DuckDBManager.close_instances(data_root=str(root))
    frame = pd.DataFrame({"time": pd.date_range("2025-01-06 09:30:00", periods=20, freq="3s")})
    frame["lastPrice"], frame["open"] = 10.0, 9.9
    for level in range(1, 6):
        frame[f"askPrice{level}"] = 10 + level / 100
    db = StockDB(CODE, str(root))
    try:
        db.save_tick(frame)
        for name in drop:
            db.conn.execute(f"ALTER TABLE tick DROP COLUMN {name}")
    finally:
        db.close()
    return root


@pytest.fixture(autouse=True)
def _reset():
    xtdata_adapter.reset_manager()
    yield
    xtdata_adapter.reset_manager()


def test_expand_only_touches_book_fields():
    assert expand_tick_book_fields(["time", "askPrice", "askPrice1", "lastPrice"]) == ["time", *BOOK, "lastPrice"]
    assert expand_tick_book_fields(None) is None


@pytest.mark.parametrize("requested", [["askPrice"], BOOK])
def test_book_levels_are_returned(tmp_path, requested):
    db = StockDB(CODE, str(_make_root(tmp_path / "data")))
    try:
        frame = db.get_tick("20250106", "20250106", ["time", "lastPrice", *requested, "没有的字段"])
    finally:
        db.close()
    assert list(frame.columns) == ["time", "lastPrice", *BOOK]
    assert frame["askPrice3"].iloc[0] == pytest.approx(10.03) and len(frame) == 20


def test_missing_level_only_drops_that_column(tmp_path):
    db = StockDB(CODE, str(_make_root(tmp_path / "data", drop=("askPrice5",))), read_only=True)
    try:
        frame = db.get_tick("20250106", "20250106", ["lastPrice", "askPrice"])
    finally:
        db.close()
    assert list(frame.columns) == ["time", "lastPrice", *BOOK[:4]] and len(frame) == 20


@pytest.mark.parametrize("adjust", ["none", "front", "back_ratio"])
@pytest.mark.parametrize("reader", ["get_market_data_ex", "get_market_data_ex_framework_raw"])
def test_backtest_readers_return_raw_tick_whatever_the_adjustment(tmp_path, reader, adjust):
    xtdata_adapter.set_data_root(str(_make_root(tmp_path / "data")))
    frame = getattr(xtdata_adapter, reader)(["lastPrice", "open", "askPrice"], [CODE], "tick", "20250106", "20250106", dividend_type=adjust)[CODE]
    assert set(frame.columns) >= {"lastPrice", "open", *BOOK}
    assert len(frame) == 20 and (frame["open"] == 9.9).all()
