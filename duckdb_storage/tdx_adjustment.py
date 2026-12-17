"""Official range-relative adjustments, staged as one indivisible generation.

Never splice adjusted pages: TPyth anchors front to the last returned bar and
back to the first. Daily context begins before the A-share market; minutes use
the union of the requested and stored history, strictly below the official
240,000-row single-call cap (SDK_ROW_LIMIT).
Minute front/back are then mapped onto the daily full-history adjustment of
the same end (one affine k, b per unit), so minute back is cumulative from
listing exactly like daily back.
"""
from __future__ import annotations
import hashlib
import json
import pandas as pd

from .config import resolve_stock_db_path
from .stock_db import StockDB
from .tdx_common import TdxError, RAW_COLUMNS, PROFILE, SDK_ROW_LIMIT, validate_storage_paths
from .tdx_importer import normalize_records, frame_digest

ADJUSTMENT_PROFILE = 'tqcenter-native-single-context-v2'  # v2：分钟复权按日线全历史换算
PRICES = ['open', 'high', 'low', 'close']


def _daily_mapping(minute, daily, stock, period, adjustment):
    """求一组 k、b，使 k × 区间相对分钟复权 + b 等于日线全历史复权。

    tdx复权在除权日之间是同一个仿射变换，区间内除权由官方分钟复权自身处理，
    所以整段只需一组 k、b。用每天分钟最高/最低/末根收盘对日线最高/最低/收盘拟合，
    残差超出两边各自四舍五入可解释的范围就整组不写入。
    """
    import numpy as np
    days = minute.time.dt.normalize()
    grouped = minute.groupby(days)
    keyed = daily.assign(day=daily.time.dt.normalize()).drop_duplicates('day', keep='last').set_index('day')
    high, low, close = grouped.high.max(), grouped.low.min(), grouped.close.last()
    if not high.index.isin(keyed.index).all():
        raise TdxError('TDX_ADJUSTMENT_COVERAGE', f'{stock}/{period} {adjustment}：日线复权缺少分钟线所在交易日，整组不写入')
    # 只用收盘价拟合与校验：通达信个别日线最高/最低与本地分钟极值不一致（实测 513100 差 0.02–0.05），
    # 末根分钟收盘与日线收盘则逐日一致。整段收盘都相同时才退回用最高/最低定系数。
    x = close.values.astype(float)
    y = keyed.loc[close.index, 'close'].values.astype(float)
    if np.ptp(x) == 0:
        x = np.concatenate([high.values, low.values, x]).astype(float)
        y = np.concatenate([keyed.loc[high.index, 'high'].values, keyed.loc[low.index, 'low'].values, y]).astype(float)
    if np.ptp(x) > 0:
        (k, b), *_ = np.linalg.lstsq(np.vstack([x, np.ones_like(x)]).T, y, rcond=None)
    else:  # 整段一价：无法定系数，按平移处理
        k, b = 1.0, float(np.mean(y - x))
    tolerance = 0.006 * max(1.0, abs(k)) + 0.02
    residual = float(np.abs(k * x + b - y).max())
    if not np.isfinite(k) or k <= 0 or residual > tolerance:
        raise TdxError('TDX_ADJUSTMENT_MAPPING', f'{stock}/{period} {adjustment}：分钟复权无法与日线复权对齐'
                       f'（残差 {residual:.4f} > {tolerance:.4f}），整组不写入')
    if abs(k - 1) < 1e-9 and abs(b) < 1e-9:
        return 1.0, 0.0
    return float(k), float(b)


def stored_adjustments(root, stock, period):
    """目标表里已经存有值的复权（front / back）。

    本次增量没勾选的已有复权也要一并重取：否则换代时它会被整列清空（勾选只前复权
    就丢掉之前的后复权），或只补原始价时新行缺复权、旧行有复权，形成混合表。
    """
    from pathlib import Path
    path = Path(resolve_stock_db_path(str(root), stock))
    if not path.exists():
        return []
    db = StockDB(stock, str(root), read_only=True)
    try:
        table = db.PERIOD_TABLE_MAP[period]
        if table not in {row[0] for row in db.conn.execute('SHOW TABLES').fetchall()}:
            return []
        columns = {row[0] for row in db.conn.execute(f'DESCRIBE {table}').fetchall()}
        found = []
        for adjustment in ('front', 'back'):
            column = f'close_{adjustment}'
            # 只问“有没有”，不数全表（分钟表几十万行时 COUNT 很慢）
            if column in columns and db.conn.execute(
                    f'SELECT 1 FROM {table} WHERE {column} IS NOT NULL LIMIT 1').fetchone():
                found.append(adjustment)
        return found
    finally:
        db.close()


# 日线增量的除权快速判断（3.4.2，2026-11-30 看海定）：
# 库里已有前/后复权时，只补一天也要取日线全历史整列重算，全市场要两小时、后台要十几万积分。
# 改为先取“库里最后一天 → 本次结束”的原始价和前复权（两次小请求）：区间内前复权与原始价逐根相同，
# 说明没有除权，新行的复权价按库里尾部已存的“复权价 = k × 原始价 + b”续算，旧行不动；
# 有除权、库里尾部拟合不上、或库里在本次结束之后还有数据时，照旧取全历史重算。
INCREMENT_TAIL = (20, 10, 5, 2, 1)  # 拟合库里尾部复权映射时依次尝试的行数（最近一次除权后的行）
WINDOW_TOLERANCE = 0.001  # 区间内前复权与原始价的允许差（tdx 无除权时两者逐根相同）


def _rounding_step(values):
    """复权价按几位小数存：返回 0.01 / 0.001 / … / 1e-6（更细的一律按 1e-6）。"""
    import numpy as np
    for digits in range(2, 6):
        scaled = values * 10 ** digits
        if np.all(np.abs(scaled - np.round(scaled)) < 1e-4):
            return 10.0 ** -digits
    return 1e-6


def _fit_tail(tail, adjustment):
    """库里尾部若干行：复权价 = k × 原始价 + b（除权日之间是同一个仿射变换）。拟合不上返回 None。"""
    import numpy as np
    for rows in INCREMENT_TAIL:
        part = tail.tail(rows)
        if len(part) < rows and rows != 1:
            continue
        x = np.concatenate([part[name].to_numpy(float) for name in PRICES])
        y = np.concatenate([part[f'{name}_{adjustment}'].to_numpy(float) for name in PRICES])
        if not (np.isfinite(x).all() and np.isfinite(y).all()) or np.ptp(x) == 0:
            continue
        (k, b), *_ = np.linalg.lstsq(np.vstack([x, np.ones_like(x)]).T, y, rcond=None)
        # 只允许复权价自身小数位四舍五入能解释的残差（3/5 位小数的库按 0.0005/0.000005 卡）。
        # 原先统一放宽到约 0.012，601228.SH 11-18 分红 0.015 落在尾部 20 行里，被当成同一比例拟合，
        # 新行前复权差了 0.3%（2026-11-30 全市场实测发现）。
        tolerance = _rounding_step(y) / 2 + 2e-6 * max(1.0, float(np.abs(y).max()))
        if np.isfinite(k) and k > 0 and float(np.abs(k * x + b - y).max()) <= tolerance:
            if abs(k - 1) < 1e-9 and abs(b) < 1e-9:
                return 1.0, 0.0, len(part)
            return float(k), float(b), len(part)
    return None


def _dividend_events(client, stock, start, end):
    """官方除权除息日（YYYYMMDD 集合）；客户端不支持时返回 None（改用区间前复权比对）。"""
    method = getattr(client, 'dividends', None)
    if not callable(method):
        return None
    try:
        events = method(stock, start, end)
    except TdxError as exc:
        if exc.code in ('INVALID_REQUEST', 'UNSUPPORTED_REQUEST'):
            return None  # 旧 worker 不认识这种请求
        raise
    return {str(e.get('date', '')).replace('-', '')[:8] for e in events}


def _incremental_daily(client, root, stock, options, adjustments, evidence):
    """日线增量的快速路径；返回 (frame, details)，不适用返回 (None, 原因)。"""
    from pathlib import Path
    start, end = str(options['start']).replace('-', ''), str(options['end']).replace('-', '')
    path = Path(resolve_stock_db_path(str(root), stock))
    if not path.exists():
        return None, None
    columns = list(RAW_COLUMNS) + [f'{n}_{a}' for a in adjustments for n in PRICES]
    db = StockDB(stock, str(root), read_only=True)
    try:
        if 'kline_1d' not in {row[0] for row in db.conn.execute('SHOW TABLES').fetchall()}:
            return None, None
        present = {row[0] for row in db.conn.execute('DESCRIBE kline_1d').fetchall()}
        if not set(columns) <= present:
            return None, None
        last = db.conn.execute('SELECT MAX(time) FROM kline_1d').fetchone()[0]
        tail = db.conn.execute(f'SELECT {",".join(columns)} FROM kline_1d WHERE time < ? ORDER BY time DESC LIMIT ?',
                               [pd.Timestamp(start).to_pydatetime(), max(INCREMENT_TAIL)]).fetchdf()
    finally:
        db.close()
    if tail.empty or last is None:
        return None, None
    if pd.Timestamp(last).normalize() > pd.Timestamp(end):
        return None, '库里在本次结束日之后还有数据'
    tail = tail.iloc[::-1].reset_index(drop=True)
    tail = tail.dropna(subset=columns[1:5] + columns[len(RAW_COLUMNS):])
    if tail.empty:
        return None, '库里尾部复权价不全'
    fits = {}
    for adjustment in adjustments:
        fit = _fit_tail(tail, adjustment)
        if fit is None:
            return None, '库里尾部复权价与原始价对不上同一比例'
        fits[adjustment] = dict(k=fit[0], b=fit[1], rows=fit[2])
    anchor = pd.Timestamp(tail.time.iloc[-1]).strftime('%Y%m%d')

    def window(adjustment, refresh=False):
        response = client.fetch(stock, '1d', anchor, end, refresh=refresh, adjustment=adjustment)
        evidence.append(dict(adjustment=adjustment, evidence_dir=response.get('evidence_dir'), window='incremental'))
        if len(response['records']) >= SDK_ROW_LIMIT:
            raise TdxError('TDX_ADJUSTMENT_LIMIT', f'复权共同区间达到官方单次 {SDK_ROW_LIMIT} 条上限；本项不写入')
        return normalize_records(response['records'], stock, '1d', anchor, end, adjusted=adjustment != 'none')

    raw = window('none', options.get('refresh', 'auto') != 'local')
    if raw.empty:
        # 连库里最后一天都没返回：退市证券，或客户端本地日线还没更新到这里。直接按“返回 0 条”跳过，
        # 不再转全历史：2026-12-01 客户端实测，本地日线只从 2021-08 起且没更新的股票转全历史后，
        # 用截断的历史重算并覆盖了库里的后复权（600282 后复权 18.26 → 3.55）
        return raw, dict(start=start, end=end, evidence=list(evidence))
    # 区间内有没有除权：优先查官方除权除息记录（get_divid_factors，单次约 0.1 秒、不按 K 线计），
    # 比再取一遍区间前复权 K 线少一次 K 线请求；取不到除权记录的客户端（测试替身等）照旧比前复权。
    check = None
    events = _dividend_events(client, stock, anchor, end)
    if events is not None:
        if any(anchor < day <= end for day in events):
            return None, '区间内有除权'
        check = dict(exdiv_check='dividend_events', dividend_events=sorted(events))
    else:
        front = window('front')
        if len(front) != len(raw) or not front.time.equals(raw.time):
            return None, '区间复权与原始时间键不一致'
        gap = max(float((front[n] - raw[n]).abs().max()) for n in PRICES)
        if not (gap <= WINDOW_TOLERANCE):
            return None, '区间内有除权'
        check = dict(exdiv_check='window_front', window_front_digest=frame_digest(front))
    # 第二次观察：准备期间客户端本地行情被“盘后数据下载”改写时整组不写入
    if frame_digest(window('none')) != frame_digest(raw):
        raise TdxError('TDX_SNAPSHOT_CHANGED', '准备期间原始行情改变，整组不写入')
    if check['exdiv_check'] == 'window_front' and frame_digest(window('front')) != check['window_front_digest']:
        raise TdxError('TDX_SNAPSHOT_CHANGED', '准备期间复权基准改变，整组不写入')
    combined = raw[raw.time >= pd.Timestamp(start)].reset_index(drop=True)
    if combined.empty:
        # 区间里只有库里已有的那天（停牌等）：没有新行可写，按“返回 0 条”处理，不转全历史
        return combined, dict(start=start, end=end, evidence=list(evidence))
    for adjustment, fit in fits.items():
        for name in PRICES:
            combined[f'{name}_{adjustment}'] = (combined[name].astype(float) * fit['k'] + fit['b']).round(6)
    context = dict(profile=ADJUSTMENT_PROFILE, unit_profile=PROFILE, method='incremental_no_exdiv',
                   anchor=anchor, context_end=end, first=combined.time.min().isoformat(),
                   last=combined.time.max().isoformat(), raw_digest=frame_digest(raw), **check, tail_fits=fits,
                   adjustments=list(adjustments), stored_start=start, stored_end=end,
                   existing_rows_from_daily_ratio=0)
    context['generation'] = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    combined.attrs = raw.attrs.copy()
    return combined, dict(start=start, end=end, evidence=evidence, adjustment_context=context)


def fetch_adjusted_unit(client, root, stock, period, options, adjustments):
    from pathlib import Path
    validate_storage_paths(root, [stock])
    full_reason = None
    fast_evidence = []
    if period == '1d' and adjustments and not options.get('full_adjustment'):
        frame, info = _incremental_daily(client, root, stock, options, adjustments, fast_evidence)
        if frame is not None:
            yield frame, info
            return
        full_reason = info
    start, end = options['start'], options['end']
    existing = pd.DataFrame(columns=RAW_COLUMNS)
    path = Path(resolve_stock_db_path(str(root), stock))
    if path.exists():
        db = StockDB(stock, str(root), read_only=True)
        try:
            table = db.PERIOD_TABLE_MAP[period]
            tables = {row[0] for row in db.conn.execute('SHOW TABLES').fetchall()}
            if table in tables:
                existing = db.conn.execute(f'SELECT {",".join(RAW_COLUMNS)} FROM {table} ORDER BY time').fetchdf()
                if not existing.empty:
                    # 日线复权上下文本来就从 1990 年取，已有历史全部一起更新；分钟线只取请求区间，
                    # 区间外的已有行用已存原始价 × 当日日线复权比例更新（不再整段重取，省积分，
                    # 也能更新 tdx 取不到的旧分钟，例如其他数据源导入的更早历史）
                    if period == '1d':
                        start = min(start, existing.time.min().strftime('%Y%m%d'))
                    end = max(end, existing.time.max().strftime('%Y%m%d'))
        finally:
            db.close()
    context_start = '19900101' if period == '1d' else start
    evidence = list(fast_evidence)  # 快速判断用过的区间请求也留证

    def fetch(adjustment, refresh=False):
        response = client.fetch(stock, period, context_start, end, refresh=refresh, adjustment=adjustment)
        evidence.append(dict(adjustment=adjustment, evidence_dir=response.get('evidence_dir')))
        if len(response['records']) >= SDK_ROW_LIMIT:
            raise TdxError('TDX_ADJUSTMENT_LIMIT', f'复权共同区间达到官方单次 {SDK_ROW_LIMIT} 条上限；本项不写入。长分钟历史请用 --adj none')
        return normalize_records(response['records'], stock, period, context_start, end, adjusted=adjustment != 'none')

    daily_first = [None]  # 库里日线第一天（分钟复权换算用的日线全历史不能比它短）

    def fetch_daily(adjustment):
        response = client.fetch(stock, '1d', '19900101', end, refresh=False, adjustment=adjustment)
        evidence.append(dict(adjustment=adjustment, period='1d', evidence_dir=response.get('evidence_dir')))
        daily = normalize_records(response['records'], stock, '1d', '19900101', end, adjusted=True)
        if daily_first[0] is None:
            daily_first[0] = pd.NaT
            if path.exists():
                db = StockDB(stock, str(root), read_only=True)
                try:
                    if 'kline_1d' in {row[0] for row in db.conn.execute('SHOW TABLES').fetchall()}:
                        first = db.conn.execute('SELECT MIN(time) FROM kline_1d').fetchone()[0]
                        daily_first[0] = pd.Timestamp(first).normalize() if first is not None else pd.NaT
                finally:
                    db.close()
        if pd.notna(daily_first[0]) and (daily.empty or daily.time.min().normalize() > daily_first[0]):
            # 与日线的 TDX_HISTORY_SHORT 同理：客户端本地日线不全时，分钟后复权会从截断处起算
            got = '空' if daily.empty else f'从 {daily.time.min():%Y-%m-%d} 起'
            raise TdxError('TDX_HISTORY_SHORT',
                           f'tdx返回的日线{got}，比库里日线（{daily_first[0]:%Y-%m-%d} 起）短；按不全的日线换算分钟复权会写错，本只不写入。'
                           '请先在通达信客户端“盘后数据下载”补全日线')
        return daily

    raw = fetch('none', options.get('refresh', 'auto') != 'local')
    if raw.empty:
        yield raw, dict(start=start, end=end, evidence=evidence)
        return
    if period == '1d' and not existing.empty:
        # 重算会整列覆盖库里已有的复权价：tdx 返回的历史比库里短（客户端本地日线不全/没更新）时，
        # 后复权从截断处起算、前复权基准日不对，覆盖后就错了。宁可不写，说明原因。
        src_first, src_last = raw.time.min().normalize(), raw.time.max().normalize()
        db_first, db_last = (pd.Timestamp(existing.time.min()).normalize(),
                             pd.Timestamp(existing.time.max()).normalize())
        if src_first > db_first or src_last < db_last:
            raise TdxError('TDX_HISTORY_SHORT',
                           f'tdx返回的日线是 {src_first:%Y-%m-%d}–{src_last:%Y-%m-%d}，没覆盖库里已有的 '
                           f'{db_first:%Y-%m-%d}–{db_last:%Y-%m-%d}；按不全的历史重算复权会把库里的复权价改错，本只不写入。'
                           '请先在通达信客户端“盘后数据下载”补全日线')
    combined = raw.copy()
    digests = {}
    daily_digests = {}
    mappings = {}
    daily_raw = None
    for adjustment in adjustments:
        adjusted = fetch(adjustment)
        if len(adjusted) != len(raw) or not adjusted.time.equals(raw.time):
            raise TdxError('TDX_ADJUSTMENT_COVERAGE', '官方复权与原始时间键不一致，整组不写入')
        if not raw[['volume', 'amount']].equals(adjusted[['volume', 'amount']]):
            raise TdxError('TDX_ADJUSTMENT_UNITS', '官方复权改变了量额，停止本组写入')
        digests[adjustment] = frame_digest(adjusted)
        if period != '1d':
            # 分钟复权的官方基准落在本次区间首/末根；用同一 end 的日线全历史复权换算，
            # 使分钟后复权与日线一样从上市起累计（前复权换算系数实测为 1、0）。
            daily = fetch_daily(adjustment)
            daily_digests[adjustment] = frame_digest(daily)
            k, b = _daily_mapping(adjusted, daily, stock, period, adjustment)
            mappings[adjustment] = dict(k=k, b=b)
            adjusted = adjusted.copy()
            for name in PRICES:  # 去掉浮点噪声；k、b 为 1、0 时原值不变
                adjusted[name] = (adjusted[name] * k + b).round(6)
        for name in PRICES:
            combined[f'{name}_{adjustment}'] = adjusted[name]
    # 第二次完整观察：准备期间源数据改变时整组不写入
    if frame_digest(fetch('none')) != frame_digest(raw):
        raise TdxError('TDX_SNAPSHOT_CHANGED', '准备期间原始行情改变，整组不写入')
    for adjustment in adjustments:
        if frame_digest(fetch(adjustment)) != digests[adjustment]:
            raise TdxError('TDX_SNAPSHOT_CHANGED', '准备期间复权基准改变，整组不写入')
        if adjustment in daily_digests and frame_digest(fetch_daily(adjustment)) != daily_digests[adjustment]:
            raise TdxError('TDX_SNAPSHOT_CHANGED', '准备期间日线复权基准改变，整组不写入')
    combined = combined[combined.time >= pd.Timestamp(start)].reset_index(drop=True)
    extended = 0
    if period != '1d' and not existing.empty:
        # 本次没取到的已有分钟行：原始价不动，复权价 = 原始价 × 当日（日线复权收盘 / 原始收盘）
        old = existing.copy()
        old['time'] = pd.to_datetime(old.time).astype(combined.time.dtype)
        old = old[~old.time.isin(combined.time)]
        if not old.empty:
            if daily_raw is None:
                daily_raw = fetch_daily('none')
            raw_close = daily_raw.assign(day=daily_raw.time.dt.normalize()).drop_duplicates('day', keep='last').set_index('day').close
            days = old.time.dt.normalize()
            keep = days.isin(raw_close.index).to_numpy().copy()  # to_numpy 可能是只读视图
            for adjustment in adjustments:
                daily = fetch_daily(adjustment)
                adj_close = daily.assign(day=daily.time.dt.normalize()).drop_duplicates('day', keep='last').set_index('day').close
                keep &= days.isin(adj_close.index).to_numpy()
                ratio = (adj_close / raw_close).reindex(days).to_numpy()
                keep &= pd.notna(ratio) & (ratio != 0)  # 前复权可以为负（高分红老股），只排除缺失
                for name in PRICES:
                    old[f'{name}_{adjustment}'] = (old[name].astype(float).to_numpy() * ratio).round(6)
            old = old[keep]  # 日线里找不到当天的旧行保留原复权值
            if not old.empty:
                extended = len(old)
                combined = pd.concat([combined, old.reindex(columns=combined.columns)], ignore_index=True)
                combined = combined.sort_values('time').reset_index(drop=True)
    context = dict(profile=ADJUSTMENT_PROFILE, unit_profile=PROFILE, context_start=context_start,
                   context_end=end, first=raw.time.min().isoformat(), last=raw.time.max().isoformat(),
                   raw_digest=frame_digest(raw), adjustment_digests=digests,
                   adjustments=adjustments, stored_start=start, stored_end=end,
                   existing_rows_from_daily_ratio=extended)
    if full_reason:
        context['full_history_reason'] = full_reason
    if mappings:
        context.update(daily_context_start='19900101', daily_adjustment_digests=daily_digests,
                       minute_daily_mapping=mappings)
    context['generation'] = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    combined.attrs = raw.attrs.copy()
    yield combined, dict(start=start, end=end, evidence=evidence, adjustment_context=context)
