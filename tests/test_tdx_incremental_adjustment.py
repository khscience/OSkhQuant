"""日线增量的除权快速判断（2026-11-30）：库里已有复权时，没除权就只取区间、按已存比例续算复权。"""
import pandas as pd
import pytest

from duckdb_storage.stock_db import StockDB
from duckdb_storage.tdx_adjustment import fetch_adjusted_unit
from duckdb_storage.tdx_storage import commit_page

CODE = '000001.SZ'
DAYS = ['20260914', '20260915', '20260916', '20260917', '20260918', '20260921', '20260922', '20260923']


def raw_row(day):
    base = 10 + DAYS.index(day) * 0.1
    return dict(time=f'{day[:4]}-{day[4:6]}-{day[6:]} 00:00', open=base, high=base + 1, low=base - 1,
                close=base + 0.5, volume=12345., amount=12.345)


class Client:
    """前复权以本次区间末根为基准；exdiv 日之前的行减去 0.3（模拟分红）。后复权 = 原始 × 2。"""

    def __init__(self, exdiv=None):
        self.exdiv, self.calls = exdiv, []

    def fetch(self, stock, period, start, end, refresh=False, adjustment='none'):
        self.calls.append((start, end, adjustment))
        rows = [raw_row(d) for d in DAYS if str(start) <= d <= str(end)]
        for row in rows:
            day = row['time'][:10].replace('-', '')
            for f in ('open', 'high', 'low', 'close'):
                if adjustment == 'front' and self.exdiv and day < self.exdiv <= str(end):
                    row[f] = round(row[f] - 0.3, 2)
                if adjustment == 'back':
                    row[f] = round(row[f] * 2, 2)
        return dict(records=rows, evidence_dir='fixture')


def seed(root, upto='20260918'):
    """库里先有一段带前/后复权的日线（前复权 = 原始 - 1，后复权 = 原始 × 2，模拟其他数据源）。"""
    db = StockDB(CODE, str(root))
    try:
        db._ensure_period_table('1d')
        for day in DAYS:
            if day > upto:
                break
            r = raw_row(day)
            values = [r[f] for f in ('open', 'high', 'low', 'close')]
            db.conn.execute(
                'INSERT INTO kline_1d(time,open,high,low,close,volume,amount,'
                'open_front,high_front,low_front,close_front,open_back,high_back,low_back,close_back) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                [pd.Timestamp(day) + pd.Timedelta(hours=9, minutes=30), *values, 123.45, 12345.0,
                 *[round(v - 1, 2) for v in values], *[round(v * 2, 2) for v in values]])
    finally:
        db.close()


def run(root, client, start='20260921', end='20260923', adjustments=('front', 'back')):
    opts = dict(start=start, end=end, refresh='local')
    return next(fetch_adjusted_unit(client, root, CODE, '1d', opts, list(adjustments)))


def read(root):
    db = StockDB(CODE, str(root), read_only=True)
    try:
        return db.conn.execute('SELECT * FROM kline_1d ORDER BY time').fetchdf()
    finally:
        db.close()


def test_no_exdiv_only_fetches_window_and_extends_stored_mapping(tmp_path):
    seed(tmp_path)
    client = Client()
    frame, details = run(tmp_path, client)
    assert {c[:2] for c in client.calls} == {('20260918', '20260923')}  # 只取库里最后一天起的区间
    assert not any(c[0] == '19900101' for c in client.calls)
    assert details['adjustment_context']['method'] == 'incremental_no_exdiv'
    assert len(frame) == 3
    assert frame.close_front.tolist() == pytest.approx([c - 1 for c in frame.close])
    assert frame.close_back.tolist() == pytest.approx([c * 2 for c in frame.close])
    before = read(tmp_path)
    commit_page(tmp_path, CODE, '1d', frame, details)
    after = read(tmp_path)
    assert len(after) == 8
    # 旧行的原始价与复权价都不动
    pd.testing.assert_frame_equal(after.iloc[:5].reset_index(drop=True), before.reset_index(drop=True),
                                  check_dtype=False)
    assert after.close_front.iloc[5:].tolist() == pytest.approx([c - 1 for c in after.close.iloc[5:]])


def test_exdiv_in_window_falls_back_to_full_history(tmp_path):
    seed(tmp_path)
    client = Client(exdiv='20260922')
    frame, details = run(tmp_path, client)
    assert ('19900101', '20260923', 'none') in client.calls
    assert details['adjustment_context']['full_history_reason'] == '区间内有除权'
    assert len(frame) == 8  # 全历史重算：库里已有的旧行一起更新


def test_stored_data_after_end_falls_back(tmp_path):
    seed(tmp_path, upto='20260923')
    client = Client()
    frame, details = run(tmp_path, client, start='20260921', end='20260922')
    assert details['adjustment_context']['full_history_reason'] == '库里在本次结束日之后还有数据'


def test_inconsistent_stored_tail_falls_back(tmp_path):
    seed(tmp_path)
    db = StockDB(CODE, str(tmp_path))
    try:  # 尾部复权价与原始价不成同一比例（例如库里复权本身就乱了）
        db.conn.execute("UPDATE kline_1d SET close_front = close_front + 0.5 WHERE time > '2026-09-16'")
        db.conn.execute("UPDATE kline_1d SET close_front = close_front - 0.9 WHERE time > '2026-09-17'")
    finally:
        db.close()
    frame, details = run(tmp_path, Client(), adjustments=('front',))
    assert details['adjustment_context']['full_history_reason'] == '库里尾部复权价与原始价对不上同一比例'


def test_new_stock_without_history_uses_full_path(tmp_path):
    client = Client()
    frame, details = run(tmp_path, client)
    assert client.calls[0][0] == '19900101'
    assert 'full_history_reason' not in details['adjustment_context']


def test_small_dividend_inside_stored_tail_is_not_fitted_as_one_ratio():
    """601228.SH 实测：尾部 20 行里有 0.015 元分红（前复权 3 位小数），不能拟合成同一比例。"""
    from duckdb_storage.tdx_adjustment import _fit_tail
    closes = [3.08, 3.07, 3.04, 3.04, 3.08, 3.05, 3.06, 3.07, 3.08, 3.11,
              3.13, 3.14, 3.12, 3.13, 3.14, 3.11, 3.15, 3.12, 3.09, 3.13]
    tail = pd.DataFrame({f: closes for f in ('open', 'high', 'low', 'close')})
    for f in ('open', 'high', 'low', 'close'):
        tail[f] = tail[f] + {'open': 0.01, 'high': 0.03, 'low': -0.02, 'close': 0}[f]
        tail[f'{f}_front'] = [round(v - (0.015 if i < 16 else 0), 3) for i, v in enumerate(tail[f])]
    k, b, rows = _fit_tail(tail, 'front')
    assert rows <= 4 and k == pytest.approx(1) and b == pytest.approx(0, abs=1e-6)


class StaleClient(Client):
    """客户端本地日线不全：只有 since 之后、upto 之前的日子（模拟“盘后数据”没下全/没更新）。"""

    def __init__(self, since='00000000', upto='99999999', **kw):
        super().__init__(**kw)
        self.since, self.upto = since, upto

    def fetch(self, stock, period, start, end, refresh=False, adjustment='none'):
        response = super().fetch(stock, period, start, end, refresh, adjustment)
        response['records'] = [r for r in response['records']
                               if self.since <= r['time'][:10].replace('-', '') <= self.upto]
        return response


def test_window_without_any_bar_is_skipped_not_recomputed(tmp_path):
    """2026-12-01 客户端实测：本地日线没更新到库里最后一天时，不能转全历史（会用截断历史覆盖复权）。"""
    seed(tmp_path)
    client = StaleClient(upto='20260917')
    frame, details = run(tmp_path, client)
    assert frame.empty
    assert not any(c[0] == '19900101' for c in client.calls)


def test_full_path_refuses_history_shorter_than_stored(tmp_path):
    from duckdb_storage.tdx_common import TdxError
    seed(tmp_path)
    client = StaleClient(since='20260916', exdiv='20260922')  # 区间有除权 → 全历史，但源只从 09-16 起
    with pytest.raises(TdxError) as err:
        run(tmp_path, client)
    assert err.value.code == 'TDX_HISTORY_SHORT'
    assert read(tmp_path).close_back.tolist()[:5] == pytest.approx([round(c * 2, 2) for c in read(tmp_path).close[:5]])


class DividendClient(Client):
    """支持官方除权除息记录的客户端（后台 get_cw_data / 客户端 get_divid_factors）。"""

    def dividends(self, stock, start, end):
        self.calls.append((start, end, 'dividends'))
        if self.exdiv and str(start) <= self.exdiv <= str(end):
            return [dict(date=self.exdiv, type='1', bonus=3.0)]
        return [dict(date='20200101', type='1')] if str(start) <= '20200101' <= str(end) else []


def test_dividend_records_replace_window_front_request(tmp_path):
    seed(tmp_path)
    client = DividendClient()
    frame, details = run(tmp_path, client)
    kinds = [c[2] for c in client.calls]
    assert 'front' not in kinds and 'dividends' in kinds  # 不再取区间前复权 K 线
    context = details['adjustment_context']
    assert context['method'] == 'incremental_no_exdiv' and context['exdiv_check'] == 'dividend_events'
    assert frame.close_front.tolist() == pytest.approx([c - 1 for c in frame.close])


def test_dividend_record_in_window_falls_back(tmp_path):
    seed(tmp_path)
    client = DividendClient(exdiv='20260922')
    frame, details = run(tmp_path, client)
    assert details['adjustment_context']['full_history_reason'] == '区间内有除权'


def test_dividend_on_anchor_day_is_not_counted(tmp_path):
    seed(tmp_path)
    client = DividendClient(exdiv='20260918')  # 库里最后一天当天除权：已在库里，不影响新行
    frame, details = run(tmp_path, client)
    assert details['adjustment_context']['method'] == 'incremental_no_exdiv'


def test_suspended_window_returns_empty_without_full_history(tmp_path):
    seed(tmp_path)
    client = StaleClient(upto='20260918')  # 区间里只有库里已有的那天（停牌）
    frame, details = run(tmp_path, client)
    assert frame.empty and not any(c[0] == '19900101' for c in client.calls)


def test_dividend_events_parser_filters_range():
    from datetime import date
    from duckdb_storage.tdx_common import dividend_events
    value = {'Date': ['20260716', '20261130', 'bad'], 'Type': ['1', '11', '1'],
             'Value': [['2.1', '0', '0', '0'], ['', '', '0.3', None], []]}
    events = dividend_events(value, date(2026, 11, 1), date(2026, 12, 31))
    assert events == [dict(date='20261130', type='11', bonus=0.0, allot_price=0.0, share_bonus=0.3, allotment=0.0)]
