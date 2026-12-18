"""Atomic TDX supplement with unit guards, receipts and reopened read-back."""
from __future__ import annotations
import hashlib
import json

import pandas as pd

from .stock_db import StockDB
from .tdx_common import PROFILE, RAW_COLUMNS, TdxError, is_index, validate_storage_paths
from .tdx_importer import frame_digest
from .units import ensure_kline_storage_units


def _scope(conn, table, frame):
    left = frame.time.min().normalize().to_pydatetime()
    right = (frame.time.max().normalize() + pd.Timedelta(days=1)).to_pydatetime()
    return conn.execute(f"SELECT * FROM {table} WHERE time >= ? AND time < ? ORDER BY time", [left, right]).fetchdf()


def _keyed(frame, period):
    result = frame.copy()
    # DuckDB returns microseconds; pandas input usually uses nanoseconds.
    # Use one resolution before label alignment (pandas 2.x can reject mixed units).
    result["time"] = pd.to_datetime(result.time).astype("datetime64[ns]")
    if period == "1d":
        result.time = result.time.dt.normalize() + pd.Timedelta(hours=9, minutes=30)
    if result.time.duplicated().any():
        raise TdxError("TDX_TARGET_DUPLICATE", "目标库同一逻辑时间含多行，先独立核验")
    return result.set_index("time")


def _json_rows(frame):
    def value(x):
        if pd.isna(x):
            return None
        if isinstance(x, pd.Timestamp):
            return x.isoformat()
        return x.item() if hasattr(x, "item") else x
    return json.dumps([{k: value(v) for k, v in row.items()} for row in frame.to_dict("records")], ensure_ascii=False, allow_nan=False)


def _verify_adjustment_context(conn, table, context, cleared, code):
    if not context:
        return
    saved = conn.execute("SELECT value FROM stock_info WHERE key=?", [table + ".tdx_adjustment_context"]).fetchone()
    if not saved or json.loads(saved[0]) != context:
        raise TdxError(code, "复权基准记录回读不符")
    if cleared and conn.execute(f"SELECT COUNT(*) FROM {table} WHERE " +
                               " OR ".join(f"{c} IS NOT NULL" for c in cleared)).fetchone()[0]:
        raise TdxError(code, "已失效复权列仍含旧值")


def commit_page(root, stock, period, frame, details, *, force=False):
    if frame.empty:
        return {"written": 0, "unchanged": 0}
    root = validate_storage_paths(root, [stock])
    db = StockDB(stock, data_root=str(root))
    table = db.PERIOD_TABLE_MAP[period]
    index = is_index(stock)
    context = details.get("adjustment_context")
    adj_columns = [f"{field}_{adj}" for adj in context["adjustments"] for field in ("open", "high", "low", "close")] if context else []
    verify_columns = RAW_COLUMNS + adj_columns
    try:
        conn = db.conn
        conn.execute("BEGIN TRANSACTION")
        try:
            db._ensure_period_table(period)
            ensure_kline_storage_units(conn, table, frame, stock)
            count_before = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            marker = conn.execute("SELECT value FROM stock_info WHERE key=?", [table + ".tdx_time_profile"]).fetchone()
            # 2026-11-29 看海定：tdx 写入不再检测混写（其他数据源的表、分钟时间口径、复权来源都直接写），
            # 与其他数据源一样按时间键写入；不同的原始值以 tdx 为准覆盖，覆盖前的旧值存 tdx_before_images。
            before = _scope(conn, table, frame)
            existing, incoming = _keyed(before, period), _keyed(frame, period)
            overlap = existing.index.intersection(incoming.index)
            source_marker = conn.execute("SELECT value FROM stock_info WHERE key=?", [table + ".tdx_owned"]).fetchone()
            unit_profile = conn.execute("SELECT value FROM stock_info WHERE key=?", [table + ".tdx_unit_profile"]).fetchone()
            if source_marker and source_marker[0] == "true" and (not unit_profile or unit_profile[0] != PROFILE):
                raise TdxError("TDX_UNIT_PROFILE_CONFLICT", "tdx旧试验库的单位口径未验收，请使用新目录；不自动缩放旧值")
            clear_columns = []
            if context:
                # 本次未覆盖的旧行（tdx 取不到的时间键）保留原复权值，不整组拒绝
                old_context = conn.execute("SELECT value FROM stock_info WHERE key=?", [table + ".tdx_adjustment_context"]).fetchone()
                if not old_context or json.loads(old_context[0]).get("generation") != context["generation"]:
                    # 等比复权（*_ratio）tdx 不提供，可能是其他数据源写的，换代时保留不清空
                    clear_columns = [c for c in db.ADJUSTMENT_COLUMNS if c not in adj_columns and not c.endswith("_ratio")]
            different = pd.Series(False, index=overlap)
            missing = pd.Series(False, index=overlap)
            for field in RAW_COLUMNS[1:]:
                old, new = existing.loc[overlap, field], incoming.loc[overlap, field]
                different |= old.notna() & new.notna() & old.ne(new)
                missing |= old.isna() & new.notna()
            revise = bool(different.any())  # 原始值与已有不同：以 tdx 为准覆盖（旧值存档）
            changed_keys = list(incoming.index.difference(existing.index)) + list(overlap[missing | different])
            if context:
                adj_changed = pd.Series(False, index=overlap)
                for column in adj_columns:
                    adj_changed |= existing.loc[overlap, column].ne(incoming.loc[overlap, column])
                if clear_columns:
                    adj_changed |= existing.loc[overlap, clear_columns].notna().any(axis=1)
                changed_keys = list(dict.fromkeys(changed_keys + list(overlap[adj_changed])))
            expected = incoming.copy()
            if len(overlap):
                for field in RAW_COLUMNS[1:]:
                    old, new = existing.loc[overlap, field], incoming.loc[overlap, field]
                    expected.loc[overlap, field] = new.combine_first(old)
            expected = expected.reset_index()[verify_columns]
            digest = frame_digest(expected, verify_columns)
            generation = context["generation"] if context else "raw"
            unit_id = hashlib.sha256(f"{stock}|{period}|{PROFILE}|{force}|{generation}|{digest}".encode()).hexdigest()
            conn.execute("""CREATE TABLE IF NOT EXISTS tdx_ingest_receipts (
                unit_id VARCHAR PRIMARY KEY, stock VARCHAR, period VARCHAR, data_digest VARCHAR,
                rows_written BIGINT, details VARCHAR, committed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS tdx_before_images (
                audit_id VARCHAR PRIMARY KEY, unit_id VARCHAR, period VARCHAR, previous_rows VARCHAR,
                reason VARCHAR, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            # Keep pre-images for the actual changed overlap, not a whole database copy.
            old_changed = existing.loc[existing.index.intersection(changed_keys)].reset_index()
            if not old_changed.empty:
                import uuid
                conn.execute("INSERT INTO tdx_before_images(audit_id,unit_id,period,previous_rows,reason) VALUES (?,?,?,?,?)",
                             [uuid.uuid4().hex, unit_id, period, _json_rows(old_changed), "revise" if revise else "fill_null"])
            # Never use range overwrite: missing upstream keys must not delete old rows.
            db.save_kline(frame[RAW_COLUMNS], period, overwrite=False, merge_missing=True, manage_transaction=False)
            if revise:
                source_frame = frame
                match = "CAST(target.time AS DATE)=CAST(source.time AS DATE)" if period == "1d" else "target.time=source.time"
                assignments = ",".join(f'"{name}"=COALESCE(source."{name}",target."{name}")' for name in RAW_COLUMNS[1:])
                conn.execute(f"UPDATE {table} AS target SET {assignments} FROM source_frame AS source WHERE {match}")
                # Existing adjusted prices cannot remain silently valid after raw revisions.
                # 本次带复权时复权列随后按新原始价整组重写，tdx 没覆盖的旧行保留原复权，不整表清空
                # 指数没有除权，复权列始终等于原始价（下面统一重写），不清空
                adj = [name for name in db.ADJUSTMENT_COLUMNS if name in before.columns] if not context and not index else []
                if adj:
                    old_adjusted = conn.execute(f"SELECT time,{','.join(adj)} FROM {table} WHERE " +
                                                " OR ".join(f"{c} IS NOT NULL" for c in adj)).fetchdf()
                    if not old_adjusted.empty:
                        import uuid
                        conn.execute("INSERT INTO tdx_before_images(audit_id,unit_id,period,previous_rows,reason) VALUES (?,?,?,?,?)",
                                     [uuid.uuid4().hex, unit_id, period, _json_rows(old_adjusted), "invalidate_adjustments"])
                        conn.execute(f"UPDATE {table} SET " + ",".join(f"{c}=NULL" for c in adj))
            if index:
                # 2026-12-18 沙盒验收：指数没有除权，复权列与 BaoStock 一样直接等于原始价。
                # 之前 tdx 写指数只写原始价、原始值一有改动就整表清空复权列，
                # 首次启动下好的沪深300基准随之失去前复权，前复权回测被完整性检查拦下。
                present = {r[0] for r in conn.execute(f"DESCRIBE {table}").fetchall()}
                mirror = [c for c in db.ADJUSTMENT_COLUMNS if c in present]
                if mirror:
                    conn.execute(f"UPDATE {table} SET " + ",".join(f'"{c}"="{c.split("_")[0]}"' for c in mirror))
            if context:
                source_adjusted = frame
                match = "CAST(target.time AS DATE)=CAST(source.time AS DATE)" if period == "1d" else "target.time=source.time"
                conn.execute(f"UPDATE {table} AS target SET " + ",".join(f'"{c}"=source."{c}"' for c in adj_columns) +
                             f" FROM source_adjusted AS source WHERE {match}")
                if clear_columns:
                    conn.execute(f"UPDATE {table} SET " + ",".join(f'"{c}"=NULL' for c in clear_columns))
                conn.execute("INSERT INTO stock_info(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             [table + ".tdx_adjustment_context", json.dumps(context, ensure_ascii=False)])
            if force and "update_time" in {r[0] for r in conn.execute(f"DESCRIBE {table}").fetchall()}:
                # 2026-12-09：强制覆写＝用 tdx 重新确认这些日子；值相同也刷新 update_time，
                # 统一补充据此判断本源已重写，不再把已确认的日子顺延给下一数据源覆盖
                source_touch = frame[["time"]]
                match = "CAST(target.time AS DATE)=CAST(source.time AS DATE)" if period == "1d" else "target.time=source.time"
                conn.execute(f"UPDATE {table} AS target SET update_time=CURRENT_TIMESTAMP FROM source_touch AS source WHERE {match}")
            if not count_before or marker:
                conn.execute("INSERT INTO stock_info(key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
                             [table + ".tdx_time_profile", PROFILE])
            if not count_before:
                conn.execute("INSERT INTO stock_info(key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
                             [table + ".tdx_owned", "true"])
                conn.execute("INSERT INTO stock_info(key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
                             [table + ".tdx_unit_profile", PROFILE])
            after = _keyed(_scope(conn, table, frame), period).loc[incoming.index].reset_index()[verify_columns]
            if frame_digest(after, verify_columns) != digest:
                raise TdxError("WRITE_VERIFY_FAILED", "事务内回读值与预期不符，回滚")
            _verify_adjustment_context(conn, table, context, clear_columns, "WRITE_VERIFY_FAILED")
            conn.execute("INSERT INTO tdx_ingest_receipts(unit_id,stock,period,data_digest,rows_written,details) VALUES (?,?,?,?,?,?) ON CONFLICT(unit_id) DO NOTHING",
                         [unit_id, stock, period, digest, len(changed_keys), json.dumps(details, ensure_ascii=False)])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        db.close()
    # A post-commit failure is not reported as a rolled-back transaction.
    read = None
    try:
        read = StockDB(stock, data_root=str(root), read_only=True)
        actual = _keyed(_scope(read.conn, table, frame), period).loc[incoming.index].reset_index()[verify_columns]
        if frame_digest(actual, verify_columns) != digest:
            raise TdxError("COMMITTED_VERIFY_FAILED", "数据已提交但重新开库回读不符，保留提交收据，不自动覆写")
        _verify_adjustment_context(read.conn, table, context, clear_columns, "COMMITTED_VERIFY_FAILED")
        receipt = read.conn.execute("SELECT data_digest FROM tdx_ingest_receipts WHERE unit_id=?", [unit_id]).fetchone()
        if not receipt or receipt[0] != digest:
            raise TdxError("COMMITTED_VERIFY_FAILED", "提交收据无法回读")
    except TdxError:
        raise
    except Exception as exc:
        raise TdxError("COMMITTED_VERIFY_FAILED", f"数据已提交，回读未完成：{exc}") from exc
    finally:
        if read is not None:
            read.close()
    return {"written": len(changed_keys), "unchanged": len(frame) - len(changed_keys), "unit_id": unit_id, "digest": digest}
