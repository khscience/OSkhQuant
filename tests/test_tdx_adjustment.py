import copy
import json
from pathlib import Path

import pandas as pd
import pytest

from duckdb_storage.tdx_adjustment import fetch_adjusted_unit
from duckdb_storage.tdx_common import TdxError
from duckdb_storage.tdx_importer import normalize_records
from duckdb_storage.tdx_storage import commit_page
from duckdb_storage.stock_db import StockDB


class AdjustedClient:
    def __init__(self, period='1d', mode='ok'):
        self.period, self.mode, self.calls = period, mode, []

    def fetch(self, stock, period, start, end, refresh=False, adjustment='none'):
        self.calls.append((start, end, adjustment))
        clock = {'1d': '00:00', '1m': '09:31', '5m': '09:35'}[period]
        rows = [dict(time=f'2026-09-{day} {clock}', open=10., high=12., low=9., close=11., volume=12345., amount=12.345)
                for day in (21, 22, 23) if str(start) <= f'202609{day}' <= str(end)]
        if adjustment != 'none':
            for row in rows:
                for field in ('open', 'high', 'low', 'close'):
                    row[field] += -15 if adjustment == 'front' else 5
            if self.mode == 'missing':
                rows.pop()
            if self.mode == 'units':
                rows[0]['volume'] *= 100
            if self.mode == 'changed' and len(self.calls) > 3:
                rows[0]['close'] += 0.1
        if self.mode == 'cap':
            rows = rows * 80000  # 3 × 80000 = 官方单次上限 240000
        return dict(records=rows, evidence_dir='fixture')


def get_unit(tmp_path, period='1d', client=None, adjustments=('front', 'back'), start='20260921', end='20260923'):
    opts = dict(start=start, end=end, refresh='local')
    return next(fetch_adjusted_unit(client or AdjustedClient(period), tmp_path, '000001.SZ', period, opts, list(adjustments)))


def read(root, period):
    db = StockDB('000001.SZ', str(root), read_only=True)
    try:
        return db.conn.execute(f'SELECT * FROM kline_{period} ORDER BY time').fetchdf()
    finally:
        db.close()


@pytest.mark.parametrize('period', ['1d', '1m', '5m'])
def test_adjustments_atomically_saved_repeat_and_negative_front(tmp_path, period):
    frame, details = get_unit(tmp_path, period)
    assert commit_page(tmp_path, '000001.SZ', period, frame, details)['written'] == 3
    actual = read(tmp_path, period)
    assert actual.close.tolist() == [11.] * 3
    assert actual.close_front.tolist() == [-4.] * 3
    assert actual.close_back.tolist() == [16.] * 3
    assert actual.volume.tolist() == [123.45] * 3
    frame, details = get_unit(tmp_path, period)
    assert commit_page(tmp_path, '000001.SZ', period, frame, details)['unchanged'] == 3
    pd.testing.assert_frame_equal(actual, read(tmp_path, period))


@pytest.mark.parametrize('mode,code', [('missing', 'TDX_ADJUSTMENT_COVERAGE'), ('units', 'TDX_ADJUSTMENT_UNITS'), ('changed', 'TDX_SNAPSHOT_CHANGED'), ('cap', 'TDX_ADJUSTMENT_LIMIT')])
def test_preparation_failure_never_opens_a_writer(tmp_path, mode, code):
    with pytest.raises(TdxError, match=code):
        get_unit(tmp_path, client=AdjustedClient(mode=mode))
    assert not list(tmp_path.rglob('*.db'))


def test_existing_history_expands_requested_range_and_uncovered_old_key_kept(tmp_path):
    frame, details = get_unit(tmp_path)
    commit_page(tmp_path, '000001.SZ', '1d', frame, details)
    client = AdjustedClient()
    prepared, details = get_unit(tmp_path, start='20260923', client=client)
    assert len(prepared) == 3
    # 先取“库里最后一天 → 结束日”判断除权：本夹具前复权≠原始价（视为有除权），转取日线全历史
    assert client.calls[0][:2] == ('20260922', '20260923')
    assert ('19900101', '20260923', 'none') in client.calls
    assert details['adjustment_context']['full_history_reason'] == '区间内有除权'
    # 2026-11-29 起不检测混写：本次没覆盖的旧行保留原复权值，不整组拒绝
    commit_page(tmp_path, '000001.SZ', '1d', prepared.iloc[1:].copy(), details)
    assert read(tmp_path, '1d').close_front.notna().all()


@pytest.mark.parametrize('period', ['1m', '5m'])
def test_minute_old_rows_outside_request_adjusted_by_daily_ratio(tmp_path, period):
    """tdx 本次取不到的已有分钟（如其他数据源单独的 09:30 集合竞价根）按当日日线复权比例更新。"""
    clock = '09:30'
    db = StockDB('000001.SZ', str(tmp_path))
    try:
        db._ensure_period_table(period)
        db.conn.execute(f"INSERT INTO kline_{period}(time,open,high,low,close,volume,amount,close_front) VALUES "
                        f"('2026-09-21 {clock}',22,22,22,22,1,1,99)")
    finally:
        db.close()
    client = AdjustedClient(period)
    frame, details = get_unit(tmp_path, period, client=client)
    raw_calls = [c for c in client.calls if c[2] == 'none']
    assert raw_calls[0][0] == '20260921'  # 分钟原始价只取请求区间
    assert details['adjustment_context']['existing_rows_from_daily_ratio'] == 1
    commit_page(tmp_path, '000001.SZ', period, frame, details)
    old = read(tmp_path, period).iloc[0]
    assert old.close == 22 and old.close_front == pytest.approx(22 * (-4 / 11))
    assert old.close_back == pytest.approx(22 * (16 / 11))


def test_new_generation_clears_unselected_columns_preserves_custom_and_audits(tmp_path):
    frame, details = get_unit(tmp_path)
    commit_page(tmp_path, '000001.SZ', '1d', frame, details)
    db = StockDB('000001.SZ', str(tmp_path))
    db.conn.execute('ALTER TABLE kline_1d ADD COLUMN custom DOUBLE')
    db.conn.execute('UPDATE kline_1d SET custom=42')
    db.close()
    frame, details = get_unit(tmp_path, adjustments=['front'])
    commit_page(tmp_path, '000001.SZ', '1d', frame, details)
    actual = read(tmp_path, '1d')
    assert actual.close_back.isna().all()
    assert actual.close_front.tolist() == [-4.] * 3
    assert actual.custom.tolist() == [42.] * 3
    db = StockDB('000001.SZ', str(tmp_path), read_only=True)
    try:
        old = json.loads(db.conn.execute('SELECT previous_rows FROM tdx_before_images').fetchone()[0])
        assert old[0]['close_back'] == 16.
    finally:
        db.close()


def test_corrupted_adjustment_write_rolls_back_raw_prices_and_metadata(tmp_path, monkeypatch):
    from duckdb_storage import tdx_storage
    frame, details = get_unit(tmp_path)
    original = tdx_storage._scope
    def corrupt(conn, table, incoming):
        result = original(conn, table, incoming)
        if not result.empty:
            result['close_front'] = 999
        return result
    monkeypatch.setattr(tdx_storage, '_scope', corrupt)
    with pytest.raises(TdxError, match='WRITE_VERIFY_FAILED'):
        commit_page(tmp_path, '000001.SZ', '1d', frame, details)
    db = StockDB('000001.SZ', str(tmp_path), read_only=True)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM stock_info WHERE key LIKE '%.tdx_adjustment_context'").fetchone()[0] == 0
    finally:
        db.close()


class MappedClient:
    """分钟官方复权以区间首根为基准；日线复权为上市以来累计（3 × 原始 + 7，9-23 分红后 +3）。"""

    def __init__(self, broken=False):
        self.broken, self.calls = broken, []

    @staticmethod
    def _raw(day, minute):
        base = 10. + day / 10 + minute / 100
        return dict(open=base, high=base + 0.05, low=base - 0.05, close=base + 0.02)

    def fetch(self, stock, period, start, end, refresh=False, adjustment='none'):
        self.calls.append((period, start, end, adjustment))
        rows = []
        for day in (21, 22, 23):
            bars = [(f'2026-09-{day} 00:00', self._raw(day, 0))] if period == '1d' else \
                [(f'2026-09-{day} 09:{(30 + m * (1 if period == "1m" else 5)):02d}', self._raw(day, m)) for m in (1, 2, 3)]
            if period == '1d':  # 日线 OHLC 由分钟汇总
                mins = [self._raw(day, m) for m in (1, 2, 3)]
                bars = [(bars[0][0], dict(open=mins[0]['open'], high=max(x['high'] for x in mins),
                                          low=min(x['low'] for x in mins), close=mins[-1]['close']))]
            for when, price in bars:
                row = dict(time=when, volume=12345., amount=12.345, **price)
                if adjustment == 'back':
                    shift = 1. if day == 23 else 0.
                    for f in ('open', 'high', 'low', 'close'):
                        row[f] = 3 * (row[f] + shift) + 7 if period == '1d' else row[f] + shift
                    if self.broken and period == '1d' and day == 22:
                        for f in ('open', 'high', 'low', 'close'):
                            row[f] += 5
                rows.append(row)
        return dict(records=rows, evidence_dir='fixture')


@pytest.mark.parametrize('period', ['1m', '5m'])
def test_minute_back_is_mapped_to_daily_full_history(tmp_path, period):
    client = MappedClient()
    frame, details = get_unit(tmp_path, period, client=client, adjustments=('back',))
    expected = [3 * (MappedClient._raw(d, m)['close'] + (1. if d == 23 else 0.)) + 7 for d in (21, 22, 23) for m in (1, 2, 3)]
    assert frame.close_back.round(6).tolist() == pytest.approx(expected)
    mapping = details['adjustment_context']['minute_daily_mapping']['back']
    assert mapping['k'] == pytest.approx(3) and mapping['b'] == pytest.approx(7)
    assert ('1d', '19900101', '20260923', 'back') in client.calls
    assert commit_page(tmp_path, '000001.SZ', period, frame, details)['written'] == 9


def test_minute_daily_mismatch_rejects_whole_unit(tmp_path):
    with pytest.raises(TdxError, match='TDX_ADJUSTMENT_MAPPING'):
        get_unit(tmp_path, '1m', client=MappedClient(broken=True), adjustments=('back',))
    assert not list(tmp_path.rglob('*.db'))


def test_minute_mapping_tolerates_daily_high_low_not_matching_minute_extremes():
    """实测 513100：个别日线最高/最低与本地分钟极值差 0.02–0.05，收盘逐日一致，换算系数应仍为 5。"""
    from duckdb_storage.tdx_adjustment import _daily_mapping
    times = pd.to_datetime([f'2026-11-{d:02d} {t}' for d in (2, 3, 4) for t in ('10:00', '15:00')])
    closes = [1.80, 1.81, 1.82, 1.84, 1.83, 1.86]
    minute = pd.DataFrame(dict(time=times, high=[c + 0.01 for c in closes], low=[c - 0.01 for c in closes], close=closes))
    daily_raw = minute.groupby(minute.time.dt.normalize()).agg(high=('high', 'max'), low=('low', 'min'), close=('close', 'last'))
    daily_raw.loc[daily_raw.index[1], 'high'] += 0.05  # 日线最高比分钟极值高
    daily = (daily_raw * 5).reset_index().rename(columns={'index': 'time'})
    daily['time'] = daily_raw.index + pd.Timedelta(hours=9, minutes=30)
    k, b = _daily_mapping(minute, daily, '513100.SH', '5m', 'back')
    assert abs(k - 5) < 1e-9 and abs(b) < 1e-9


def test_new_generation_keeps_ratio_columns_from_other_source(tmp_path):
    """tdx 不提供等比复权：其他数据源写的 *_ratio 列换代时保留（2026-11-30）。"""
    frame, details = get_unit(tmp_path)
    commit_page(tmp_path, '000001.SZ', '1d', frame, details)
    db = StockDB('000001.SZ', str(tmp_path))
    try:
        db.conn.execute("UPDATE kline_1d SET close_front_ratio=7.5")
    finally:
        db.close()
    frame, details = get_unit(tmp_path, adjustments=('front',))
    commit_page(tmp_path, '000001.SZ', '1d', frame, details)
    after = read(tmp_path, '1d')
    assert after.close_front_ratio.tolist() == [7.5] * 3
    assert after.close_back.isna().all()  # 本次没写的 tdx 可生成列仍按换代清空


def test_minute_refuses_when_client_daily_is_shorter_than_stored_daily(tmp_path):
    """客户端本地日线不全：分钟后复权按截断的日线换算会从截断处起算，整只拒绝（3.4.2）。"""
    db = StockDB('000001.SZ', str(tmp_path))
    try:
        db._ensure_period_table('1d')
        db.conn.execute('INSERT INTO kline_1d(time,open,high,low,close,volume,amount) VALUES (?,?,?,?,?,?,?)',
                        [pd.Timestamp('2026-09-18 09:30'), 10., 11., 9., 10.5, 123.45, 12345.])
    finally:
        db.close()
    with pytest.raises(TdxError, match='TDX_HISTORY_SHORT'):
        get_unit(tmp_path, '1m', client=MappedClient(), adjustments=('back',))
    db = StockDB('000001.SZ', str(tmp_path), read_only=True)
    try:
        assert 'kline_1m' not in {r[0] for r in db.conn.execute('SHOW TABLES').fetchall()} or \
            db.conn.execute('SELECT COUNT(*) FROM kline_1m').fetchone()[0] == 0
    finally:
        db.close()


def _index_frame(closes, days=(21, 22, 23)):
    rows = [dict(time=f'2026-09-{day} 00:00', open=c, high=c + 1, low=c - 1, close=c, volume=1000., amount=50.)
            for day, c in zip(days, closes)]
    return normalize_records(rows, '000300.SH', '1d', '20260901', '20260930')


def _read_index(root):
    db = StockDB('000300.SH', str(root), read_only=True)
    try:
        return db.conn.execute('SELECT * FROM kline_1d ORDER BY time').fetchdf()
    finally:
        db.close()


def test_index_raw_write_fills_adjusted_columns_with_raw(tmp_path):
    """2026-12-18 沙盒验收：指数没有除权，tdx 写入后复权列等于原始价（与 BaoStock 一致），前复权回测不再因基准缺列被拦。"""
    commit_page(tmp_path, '000300.SH', '1d', _index_frame([4000., 4010., 4020.]), {})
    actual = _read_index(tmp_path)
    for kind in ('front', 'back', 'front_ratio', 'back_ratio'):
        for field in ('open', 'high', 'low', 'close'):
            assert actual[f'{field}_{kind}'].tolist() == actual[field].tolist()


def test_index_raw_revision_keeps_adjusted_columns_for_untouched_history(tmp_path):
    """已有 BaoStock 指数（复权列=原始价）时，tdx 改写个别原始值不再整表清空复权列。"""
    db = StockDB('000300.SH', str(tmp_path))
    try:
        db._ensure_period_table('1d')
        for day, c in ((10, 3900.), (21, 4000.), (22, 4010.)):
            db.conn.execute("INSERT INTO kline_1d(time,open,high,low,close,volume,amount,open_front,high_front,low_front,"
                            "close_front,open_back,high_back,low_back,close_back) VALUES "
                            f"('2026-09-{day} 09:30',{c},{c + 1},{c - 1},{c},1000,500000,{c},{c + 1},{c - 1},{c},{c},{c + 1},{c - 1},{c})")
    finally:
        db.close()
    commit_page(tmp_path, '000300.SH', '1d', _index_frame([4000., 4011., 4020.]), {})
    actual = _read_index(tmp_path)
    assert len(actual) == 4
    assert actual.close.tolist() == [3900., 4000., 4011., 4020.]
    assert actual.close_front.tolist() == actual.close.tolist()  # 含 tdx 没覆盖的 9 月 10 日
    assert actual.open_back.tolist() == actual.open.tolist()
