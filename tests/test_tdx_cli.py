"""通达信客户端导入的服务层与存储约定：真实 DuckDB、假取数端，不依赖通达信客户端。"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from duckdb_storage.stock_db import StockDB
from duckdb_storage.tdx_common import PROFILE, TdxError, exclusive_lock
from duckdb_storage.tdx_importer import fetch_pages, frame_digest, normalize_records
from duckdb_storage.tdx_service import download, validate_options
from duckdb_storage.tdx_storage import commit_page


def raw(period="1d", days=(21, 22, 23), volume=264880.0, amount=1947.1328):
    clock = {"1d": "00:00", "1m": "09:31", "5m": "09:35"}[period]
    return [dict(time=f"2026-09-{day} {clock}", open=73.51, high=74., low=73., close=73.51,
                 volume=volume, amount=amount) for day in days]


def frame(period="1d", **kw):
    return normalize_records(raw(period, **kw), "600309.SH", period, "20260921", "20260923")


def options(tmp_path, **kw):
    value = dict(stocks=["600309.SH"], periods=["1d"], start="20260921", end="20260923",
                 adjustments=["none"], client_path=str(tmp_path / "client"), data_root=str(tmp_path / "data"),
                 skip_benchmark=True, refresh="local", timeout=90, empty_data_policy="skip")
    value.update(kw)
    return value


def read(tmp_path, period):
    db = StockDB("600309.SH", str(tmp_path), read_only=True)
    try:
        return db.conn.execute(f"SELECT * FROM kline_{period} ORDER BY time").fetchdf()
    finally:
        db.close()


@pytest.mark.parametrize("stock", ["000001.SZ", "688981.SH", "510300.SH"])
@pytest.mark.parametrize("period", ["1d", "1m", "5m"])
def test_fractional_units_and_repeat_normalization(stock, period):
    df = normalize_records(raw(period), stock, period, "20260921", "20260923")
    assert df.volume.iloc[0] == pytest.approx(2648.8)
    assert df.amount.iloc[0] == pytest.approx(19471328)
    assert df.attrs["volume_unit"] == "lots"
    again = normalize_records(df, stock, period, "20260921", "20260923")
    pd.testing.assert_frame_equal(df, again)


@pytest.mark.parametrize("period", ["1d", "1m", "5m"])
def test_insert_repeat_middle_hole_and_null_fill_keep_custom(tmp_path, period):
    df = frame(period)
    assert commit_page(tmp_path, "600309.SH", period, df, {})["written"] == 3
    before = read(tmp_path, period)
    assert commit_page(tmp_path, "600309.SH", period, df, {})["unchanged"] == 3
    pd.testing.assert_frame_equal(before, read(tmp_path, period))
    db = StockDB("600309.SH", str(tmp_path))
    try:
        db.conn.execute(f"ALTER TABLE kline_{period} ADD COLUMN custom_value DOUBLE")
        db.conn.execute(f"UPDATE kline_{period} SET custom_value=123")
        db.conn.execute(f"DELETE FROM kline_{period} WHERE CAST(time AS DATE)='2026-09-22'")
        db.conn.execute(f"UPDATE kline_{period} SET amount=NULL WHERE CAST(time AS DATE)='2026-09-21'")
    finally:
        db.close()
    assert commit_page(tmp_path, "600309.SH", period, df, {})["written"] == 2
    after = read(tmp_path, period)
    assert frame_digest(after) == frame_digest(df)
    assert after.custom_value.iloc[[0, 2]].tolist() == [123, 123]
    assert pd.isna(after.custom_value.iloc[1])


@pytest.mark.parametrize("period", ["1d", "1m", "5m"])
def test_force_audits_updates_only_returned_keys_keeps_custom(tmp_path, period):
    df = frame(period)
    commit_page(tmp_path, "600309.SH", period, df, {})
    db = StockDB("600309.SH", str(tmp_path))
    try:
        db.conn.execute(f"ALTER TABLE kline_{period} ADD COLUMN custom_value DOUBLE")
        db.conn.execute(f"UPDATE kline_{period} SET custom_value=123, close_front=73")
    finally:
        db.close()
    changed = df.iloc[[1]].copy()
    changed.close = 73.8
    # 不再要求 force：不同的原始值以 tdx 为准覆盖，旧值存档
    assert commit_page(tmp_path, "600309.SH", period, changed, {})["written"] == 1
    after = read(tmp_path, period)
    assert after.close.tolist() == [73.51, 73.8, 73.51]
    assert after.custom_value.tolist() == [123, 123, 123]
    assert after.close_front.isna().all()
    db = StockDB("600309.SH", str(tmp_path), read_only=True)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM tdx_before_images").fetchone()[0] == 2
    finally:
        db.close()


def test_legacy_daily_midnight_null_fill_without_duplicate(tmp_path):
    df = frame()
    db = StockDB("600309.SH", str(tmp_path))
    try:
        db.save_kline(df, "1d")
        db.conn.execute("UPDATE kline_1d SET time=CAST(time AS DATE),amount=NULL")
    finally:
        db.close()
    assert commit_page(tmp_path, "600309.SH", "1d", df, {})["written"] == 3
    assert len(read(tmp_path, "1d")) == 3


@pytest.mark.parametrize("period", ["1m", "5m"])
def test_other_source_minute_target_is_written(tmp_path, period):
    """2026-11-29 看海定：不检测混写，其他数据源的分钟表也直接写入。"""
    df = frame(period)
    db = StockDB("600309.SH", str(tmp_path))
    try:
        db.save_kline(df, period)
    finally:
        db.close()
    before = read(tmp_path, period)
    assert commit_page(tmp_path, "600309.SH", period, df, {})["unchanged"] == len(df)
    pd.testing.assert_frame_equal(before, read(tmp_path, period))


def test_legacy_daily_units_widen_and_stay_unverified(tmp_path):
    """2026-10-07 兼容口径（3.4.1.9 起）：未标记单位的旧整型表，无论旧值像手还是像股，
    都继续写入、旧值原样保留、成交量列放宽为 DOUBLE，并保持 legacy_units_unverified=1，
    不写入已确认的 volume_unit。"""
    for name, volume in (("lots", 2648), ("shares", 264880)):
        root = tmp_path / name
        db = StockDB("600309.SH", str(root))
        try:
            db._ensure_period_table("1d")
            db.conn.execute("ALTER TABLE kline_1d ALTER COLUMN volume TYPE BIGINT")
            db.conn.execute("INSERT INTO kline_1d(time,open,high,low,close,volume,amount) VALUES ('2026-09-20 09:30',73.51,74,73,73.51,?,19471328)", [volume])
        finally:
            db.close()
        assert commit_page(root, "600309.SH", "1d", frame(), {})["written"] == 3
        db = StockDB("600309.SH", str(root), read_only=True)
        try:
            assert db.conn.execute("SELECT volume FROM kline_1d ORDER BY time LIMIT 1").fetchone()[0] == volume
            kind = db.conn.execute("SELECT data_type FROM information_schema.columns WHERE table_name='kline_1d' AND column_name='volume'").fetchone()[0]
            assert kind == "DOUBLE"
            assert db.conn.execute("SELECT COUNT(*) FROM stock_info WHERE key='kline_1d.volume_unit'").fetchone()[0] == 0
            assert db.conn.execute("SELECT value FROM stock_info WHERE key='kline_1d.legacy_units_unverified'").fetchone()[0] == "1"
        finally:
            db.close()


def test_other_source_values_overwritten_with_before_image(tmp_path):
    db = StockDB("600309.SH", str(tmp_path))
    try:
        db.save_kline(frame(), "1d")
    finally:
        db.close()
    changed = frame()
    changed.close = 73.8
    assert commit_page(tmp_path, "600309.SH", "1d", changed, {})["written"] == 3
    assert read(tmp_path, "1d").close.tolist() == [73.8] * 3
    db = StockDB("600309.SH", str(tmp_path), read_only=True)
    try:
        assert db.conn.execute("SELECT reason FROM tdx_before_images").fetchone()[0] == "revise"
    finally:
        db.close()


def test_write_failure_rolls_back_data_markers_receipts(tmp_path, monkeypatch):
    original = StockDB.save_kline
    def fail(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise RuntimeError("injected write failure")
    monkeypatch.setattr(StockDB, "save_kline", fail)
    with pytest.raises(RuntimeError, match="injected"):
        commit_page(tmp_path, "600309.SH", "1d", frame(), {})
    db = StockDB("600309.SH", str(tmp_path), read_only=True)
    try:
        names = {x[0] for x in db.conn.execute("SHOW TABLES").fetchall()}
        assert "kline_1d" not in names and "tdx_ingest_receipts" not in names
        assert db.conn.execute("SELECT COUNT(*) FROM stock_info WHERE key LIKE 'kline_%'").fetchone()[0] == 0
    finally:
        db.close()


def test_postcommit_read_failure_preserves_receipt_and_can_resume(tmp_path, monkeypatch):
    from duckdb_storage import tdx_storage
    original = tdx_storage.StockDB
    def unavailable_after_commit(*args, **kwargs):
        obj = original(*args, **kwargs)
        if kwargs.get("read_only"):
            obj._conn = None
            class BrokenRead:
                @property
                def conn(self):
                    raise RuntimeError("post-commit read unavailable")
                def close(self):
                    pass
            return BrokenRead()
        return obj
    monkeypatch.setattr(tdx_storage, "StockDB", unavailable_after_commit)
    with pytest.raises(TdxError, match="COMMITTED_VERIFY_FAILED"):
        commit_page(tmp_path, "600309.SH", "1d", frame(), {})
    assert len(read(tmp_path, "1d")) == 3
    db = StockDB("600309.SH", str(tmp_path), read_only=True)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM tdx_ingest_receipts").fetchone()[0] == 1
    finally:
        db.close()
    monkeypatch.setattr(tdx_storage, "StockDB", original)
    assert commit_page(tmp_path, "600309.SH", "1d", frame(), {})["unchanged"] == 3


@pytest.mark.parametrize("mutation,code", [
    ({"time": "2026-09-21 09:30"}, "TDX_TIME_INVALID"),
    ({"time": "2026-09-21 09:31:00.000001"}, "TDX_TIME_INVALID"),
    ({"time": "2026-09-20 09:31"}, "TDX_RANGE_MISMATCH"),
    ({"close": 0}, "TDX_PRICE_INVALID"), ({"high": 73}, "TDX_PRICE_INVALID"),
    ({"volume": -1}, "TDX_UNIT_INVALID"), ({"amount": float("inf")}, "TDX_RESPONSE_INVALID")])
def test_invalid_data_rejected(mutation, code):
    records = raw("1m", days=(21,))
    records[0].update(mutation)
    with pytest.raises(TdxError, match=code):
        normalize_records(records, "600309.SH", "1m", "20260921", "20260923")


def test_missing_amount_remains_null_and_duplicate_fails():
    df = frame(amount=None)
    assert df.amount.isna().all()
    records = raw(days=(21, 21))
    with pytest.raises(TdxError, match="TDX_DUPLICATE_TIME"):
        normalize_records(records, "600309.SH", "1d", "20260921", "20260923")


def test_hs300_daily_native_volume_is_already_lots():
    df = normalize_records(raw(volume=157143824), "000300.SH", "1d", "20260921", "20260923")
    assert df.volume.tolist() == [157143824] * 3
    assert normalize_records(df, "000300.SH", "1d", "20260921", "20260923").volume.tolist() == [157143824] * 3
    with pytest.raises(TdxError, match="TDX_UNIT_UNVERIFIED"):
        normalize_records(raw("1m"), "000300.SH", "1m", "20260921", "20260923")


def test_reject_old_tdx_unit_profile_without_migration(tmp_path):
    commit_page(tmp_path, "600309.SH", "1d", frame(), {})
    before = read(tmp_path, "1d")
    db = StockDB("600309.SH", str(tmp_path))
    try:
        db.conn.execute("DELETE FROM stock_info WHERE key='kline_1d.tdx_unit_profile'")
    finally:
        db.close()
    with pytest.raises(TdxError, match="TDX_UNIT_PROFILE_CONFLICT"):
        commit_page(tmp_path, "600309.SH", "1d", frame(), {}, force=True)
    pd.testing.assert_frame_equal(before, read(tmp_path, "1d"))


def test_empty_no_retry_and_limit_split():
    client = Mock()
    client.fetch.return_value = {"records": []}
    assert len(list(fetch_pages(client, "600309.SH", "1m", "20260921", "20260923"))) == 1
    assert client.fetch.call_count == 1
    client.reset_mock()
    from duckdb_storage.tdx_common import SDK_ROW_LIMIT
    assert SDK_ROW_LIMIT == 240000  # 官方 get_market_data 单次上限
    client.fetch.side_effect = [{"records": [{}] * SDK_ROW_LIMIT}, {"records": raw(days=(21, 22))}, {"records": raw(days=(23,))}]
    result = list(fetch_pages(client, "600309.SH", "1d", "20260921", "20260923", refresh=True))
    assert sum(len(df) for df, detail in result) == 3
    assert [c.kwargs["refresh"] for c in client.fetch.call_args_list] == [True, False, False]


@pytest.mark.parametrize("changes", [{"periods": ["tick"]}, {"stocks": ["920002.BJ"]}, {"adjustments": ["front_ratio"]},
    {"start": "20260925"}, {"start": "bad"}, {"timeout": 0}, {"timeout": float("nan")}, {"workers": 0}])
def test_options_fail_before_client(tmp_path, changes):
    client = Mock()
    with pytest.raises(TdxError):
        download(options(tmp_path, **changes), client_factory=client)
    client.assert_not_called()
    assert not (tmp_path / "data").exists()


def fake_client(records=None, failure=None):
    client = Mock(environment={"profile": PROFILE}, quarantined=False)
    client.fetch.return_value = {"records": raw() if records is None else records}
    client.fetch.side_effect = failure
    return client


@pytest.mark.parametrize("policy", ["skip", "fail"])
def test_empty_policy_manifest_no_db(tmp_path, policy):
    client = fake_client(records=[])
    result = download(options(tmp_path, empty_data_policy=policy), client_factory=lambda *a, **k: client)
    assert result["ok"] == (policy == "skip")
    assert result["tasks"][0]["status"] == ("skipped" if policy == "skip" else "failed")
    assert client.fetch.call_count == 1
    assert not list((tmp_path / "data").glob("*/*.db"))
    assert json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))["ok"] == result["ok"]


def test_real_store_service_repeat_metadata(tmp_path, tmp_settings):
    client = fake_client()
    first = download(options(tmp_path), client_factory=lambda *a, **k: client)
    assert first["ok"] and first["written"] == 3
    # 开源版没有下载记录：同区间再跑按原逻辑重取并逐页回读，已有一致的不重写
    second = download(options(tmp_path), client_factory=lambda *a, **k: client)
    assert second["ok"] and second["written"] == 0 and second["unchanged"] == 3
    assert second["metadata"] == "updated"


def test_blank_exception_has_message_and_no_pending_task(tmp_path):
    client = fake_client()
    result = download(options(tmp_path), client_factory=lambda *a, **k: client, writer=Mock(side_effect=AssertionError()))
    assert not result["ok"] and len(result["tasks"]) == 1
    assert result["tasks"][0]["status"] == "failed"
    assert "AssertionError" in result["tasks"][0]["error"]


def test_sdk_failure_not_empty_and_timeout_stops_remaining(tmp_path):
    client = fake_client(failure=TdxError("TDX_CALL_TIMEOUT", "injected"))
    client.quarantined = True
    result = download(options(tmp_path, periods=["1d", "1m"]), client_factory=lambda *a, **k: client)
    assert not result["ok"] and result["failed"] == 1 and result["skipped"] == 0
    assert client.fetch.call_count == 1


def test_cancel_preserves_summary(tmp_path):
    client = fake_client(failure=KeyboardInterrupt())
    result = download(options(tmp_path), client_factory=lambda *a, **k: client)
    assert not result["ok"] and result["status"] == "cancelled"


def test_metadata_failure_is_reported_after_committed_data(tmp_path, tmp_settings, monkeypatch):
    import duckdb_storage.manager
    monkeypatch.setattr(duckdb_storage.manager.DuckDBManager, "batch_update_metadata", Mock(side_effect=RuntimeError("metadata failed")))
    client = fake_client()
    result = download(options(tmp_path), client_factory=lambda *a, **k: client)
    assert not result["ok"] and result["written"] == 3
    assert result["metadata"]["status"] == "pending"
    assert len(read(tmp_path / "data", "1d")) == 3


def test_benchmark_failure_cannot_claim_success(tmp_path, tmp_settings):
    client = fake_client()
    client.fetch.side_effect = [{"records": raw()}, TdxError("TDX_UPSTREAM_ERROR", "benchmark")]
    result = download(options(tmp_path, skip_benchmark=False), client_factory=lambda *a, **k: client)
    assert not result["ok"] and result["written"] == 3
    assert result["tasks"][-1]["benchmark"]


def test_exclusive_lock_released_after_failure():
    with exclusive_lock("tdx-test-lock"):
        with pytest.raises(TdxError, match="TDX_BUSY"):
            with exclusive_lock("tdx-test-lock"):
                pass
    with exclusive_lock("tdx-test-lock"):
        pass


def test_missing_data_root_everywhere_is_rejected(tmp_path, tmp_settings):
    import kh_settings
    kh_settings.set_value("duckdb_data_path", "")
    client = Mock()
    with pytest.raises(TdxError, match="TDX_DATA_ROOT_REQUIRED"):
        download(options(tmp_path, data_root=""), client_factory=client)
    client.assert_not_called()


def _directory_link(link, target):
    import os
    import subprocess
    if os.name != "nt":
        link.symlink_to(target, target_is_directory=True)
        return
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        f"$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path {quote(link)} -Target {quote(target)} | Out-Null"],
        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("subdir", ["SH", "tdx_imports"])
def test_directory_junction_cannot_escape_data_root(tmp_path, subdir):
    root, protected = tmp_path / "data", tmp_path / "main_quotes"
    root.mkdir()
    protected.mkdir()
    marker = protected / "untouched.txt"
    marker.write_text("original", encoding="utf-8")
    _directory_link(root / subdir, protected)
    client = fake_client(records=[])
    factory = Mock(return_value=client)
    with pytest.raises(TdxError, match="TDX_PATH_ESCAPE"):
        download(options(tmp_path), client_factory=factory)
    factory.assert_not_called()
    assert list(protected.iterdir()) == [marker]


def test_shared_hardlink_database_rejected_before_sdk(tmp_path):
    import os
    root, protected = tmp_path / "data", tmp_path / "main_quotes"
    (root / "SH").mkdir(parents=True)
    protected.mkdir()
    original = protected / "600309.db"
    original.write_bytes(b"untouched database")
    os.link(original, root / "SH" / "600309.db")
    factory = Mock(return_value=fake_client(records=[]))
    with pytest.raises(TdxError, match="TDX_PATH_ESCAPE"):
        download(options(tmp_path), client_factory=factory)
    factory.assert_not_called()
    assert original.read_bytes() == b"untouched database"


def test_owned_summary_can_be_updated_on_repeat(tmp_path):
    target = tmp_path / "last_result.json"
    client = fake_client(records=[])
    for _ in range(2):
        result = download(options(tmp_path, summary_json=str(target)), client_factory=lambda *a, **k: client)
        assert result["ok"]
        assert json.loads(target.read_text(encoding="utf-8"))["task_id"] == result["task_id"]


def test_atomic_json_failure_leaves_original_and_no_temporary_file(tmp_path):
    from duckdb_storage.tdx_common import atomic_json
    target = tmp_path / "report.json"
    target.write_text('{"keep": true}', encoding="utf-8")
    with pytest.raises(ValueError):
        atomic_json(target, {"bad": float("nan")})
    assert target.read_text(encoding="utf-8") == '{"keep": true}'
    assert not list(tmp_path.glob("*.tmp"))


def test_cancel_at_first_progress_callback_is_not_unbound_task(tmp_path):
    client = fake_client()
    result = download(options(tmp_path), client_factory=lambda *a, **k: client,
                      emit=Mock(side_effect=KeyboardInterrupt()))
    assert result["status"] == "cancelled" and not result["ok"]
    client.fetch.assert_not_called()


@pytest.mark.parametrize("failure_stage", ["after_commit", "final_report"])
def test_report_failure_preserves_committed_counts_and_receipts(tmp_path, tmp_settings, monkeypatch, failure_stage):
    from duckdb_storage import tdx_service
    original = tdx_service.atomic_json
    target = tmp_path / "last_result.json"
    def unavailable_report(path, value, **kw):
        after_commit = value["written"] > 0
        final_report = value["status"] != "running"
        if Path(path) == target and (after_commit if failure_stage == "after_commit" else final_report):
            raise OSError("injected report disk error")
        return original(path, value, **kw)
    monkeypatch.setattr(tdx_service, "atomic_json", unavailable_report)
    monkeypatch.setattr(tdx_service, "SAVE_INTERVAL", 0)  # 每次都写，才能在第一只提交后就发现记录写不进
    client = fake_client()
    result = download(options(tmp_path, stocks=["600309.SH", "600310.SH"], summary_json=str(target)),
                      client_factory=lambda *a, **k: client)
    expected_calls = 1 if failure_stage == "after_commit" else 2
    assert client.fetch.call_count == expected_calls
    assert result["written"] == 3 * expected_calls
    assert len(result["tasks"]) == expected_calls
    assert all(task["status"] == "completed" for task in result["tasks"])
    assert not result["ok"] and result["failed"] == 1
    assert "TDX_JOURNAL_FAILED" in result["journal_error"]
    saved = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    assert saved["written"] == result["written"] and not saved["ok"]
    db = StockDB("600309.SH", str(tmp_path / "data"), read_only=True)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM tdx_ingest_receipts").fetchone()[0] == 1
    finally:
        db.close()


class _AdjClient:
    """按复权口径返回不同价位的假客户端（原始 73.51，前复权 -1，后复权 +100）。"""
    environment = {"profile": PROFILE}
    quarantined = False

    def __init__(self):
        self.adjustments = []

    def fetch(self, stock, period, start, end, refresh=False, adjustment="none"):
        self.adjustments.append(adjustment)
        rows = raw(period)
        shift = {"none": 0, "front": -1, "back": 100}[adjustment]
        for row in rows:
            for field in ("open", "high", "low", "close"):
                row[field] += shift
        return {"records": rows, "evidence_dir": "fixture"}


@pytest.mark.parametrize("second", [["front"], ["none"]])
def test_incremental_run_keeps_previously_stored_adjustments(tmp_path, tmp_settings, second):
    """先存前后复权，再只勾前复权（或只补原始价）：之前的后复权不能被清空。"""
    client = _AdjClient()
    first = download(options(tmp_path, adjustments=["none", "front", "back"]), client_factory=lambda *a, **k: client)
    assert first["ok"]
    client.adjustments.clear()
    again = download(options(tmp_path, adjustments=second), client_factory=lambda *a, **k: client)
    assert again["ok"]
    assert {"front", "back"} <= set(client.adjustments)
    stored = read(tmp_path / "data", "1d")
    assert stored.close_back.notna().all() and stored.close_front.notna().all()
    assert stored.close_back.round(2).tolist() == [173.51] * 3


def test_daily_returning_later_than_requested_start_is_noted(tmp_path, tmp_settings):
    """通达信只返回客户端本地已有日线：返回最早日明显晚于请求开始时要在结果里说明。"""
    client = fake_client()
    result = download(options(tmp_path, start="20260801"), client_factory=lambda *a, **k: client)
    noted = [t for t in result["tasks"] if t.get("coverage_note")]
    assert noted and "2026-09-21" in noted[0]["coverage_note"]


class _RefreshClient:
    """带批量刷新的假客户端：记录 refresh 批次和每次 fetch 的 refresh 标志。"""
    environment = {"profile": PROFILE}
    quarantined = False

    def __init__(self, fail=False):
        self.batches, self.fetch_refresh, self.fail = [], [], fail

    def refresh(self, stocks, period):
        self.batches.append((list(stocks), period))
        if self.fail:
            raise TdxError("TDX_CACHE_NOT_READY", "批量刷新不支持")
        return {"records": []}

    def fetch(self, stock, period, start, end, refresh=False, adjustment="none"):
        self.fetch_refresh.append(refresh)
        return {"records": raw(period), "evidence_dir": "fixture"}


@pytest.mark.parametrize("fail", [False, True])
def test_batch_refresh_once_then_fetch_without_per_stock_refresh(tmp_path, tmp_settings, fail):
    client = _RefreshClient(fail=fail)
    stocks = ["600309.SH", "600310.SH", "000001.SZ"]
    result = download(options(tmp_path, stocks=stocks, refresh="auto"), client_factory=lambda *a, **k: client)
    assert result["ok"]
    assert client.batches[0] == (stocks, "1d")
    if fail:  # 批量失败：退回逐只刷新，且不再尝试批量
        assert len(client.batches) == 1 and client.fetch_refresh == [True, True, True]
    else:
        assert client.fetch_refresh == [False, False, False]


def test_local_cache_policy_never_refreshes(tmp_path, tmp_settings):
    client = _RefreshClient()
    download(options(tmp_path, stocks=["600309.SH"], refresh="local"), client_factory=lambda *a, **k: client)
    assert client.batches == [] and client.fetch_refresh == [False]


def test_manifest_writes_are_throttled_but_final_is_complete(tmp_path, tmp_settings, monkeypatch):
    """2026-12-01：全市场 5000 只时任务记录约 5MB，每只写一次会越跑越慢；过程中按间隔写，收尾完整写。"""
    from duckdb_storage import tdx_service
    original, writes = tdx_service.atomic_json, []
    def counting(path, value, **kw):
        writes.append(value["status"])
        return original(path, value, **kw)
    monkeypatch.setattr(tdx_service, "atomic_json", counting)
    monkeypatch.setattr(tdx_service, "SAVE_INTERVAL", 3600)
    client = fake_client()
    stocks = ["600309.SH", "600310.SH", "600311.SH", "600312.SH"]
    result = download(options(tmp_path, stocks=stocks), client_factory=lambda *a, **k: client)
    assert result["ok"], result
    assert len(writes) == 2 and writes[-1] != "running"  # 开头一次 + 收尾一次
    saved = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    assert len(saved["tasks"]) == len(result["tasks"]) and saved["written"] == result["written"]


def test_daily_full_range_is_one_page_minutes_unchanged():
    """日线一次取完整个区间，不再按年拆十几次；分钟线仍按原来的短区间分页。"""
    from duckdb_storage.tdx_importer import windows

    assert list(windows("20150101", "20260930", "1d")) == [("20150101", "20260930")]
    assert list(windows("19900101", "20261231", "1d")) == [("19900101", "20261231")]
    assert list(windows("20260101", "20260215", "1m")) == [
        ("20260101", "20260120"), ("20260121", "20260209"), ("20260210", "20260215")]
    assert len(list(windows("20260101", "20260930", "5m"))) == 5
