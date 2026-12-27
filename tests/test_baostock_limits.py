# -*- coding: utf-8 -*-
"""BaoStock 不允许并发访问；被列入黑名单时要停下整批并说明原因。"""
import queue
from types import SimpleNamespace

import pytest

from duckdb_storage import baostock_guard as guard
from duckdb_storage import baostock_import_worker as worker

BLACK = "黑名单用户，请与管理员联系"


@pytest.fixture(autouse=True)
def _free_session():
    guard._active = ""
    yield
    guard._active = ""


def test_only_one_session_at_a_time():
    assert guard.acquire_session("行情下载") == ""
    assert "行情下载" in guard.acquire_session("指标下载")
    guard.release_session("指标下载")
    assert guard.acquire_session("指标下载")
    guard.release_session("行情下载")
    assert guard.acquire_session("指标下载") == ""


def test_blacklist_detection():
    assert guard.is_blacklist_error("10001011", "")
    assert guard.is_blacklist_error(RuntimeError(BLACK))
    assert not guard.is_blacklist_error("10001001", "用户未登录")


@pytest.mark.parametrize("blocked_flag", ["3", "2"])
def test_worker_stops_at_first_blacklist_reply(monkeypatch, blocked_flag):
    import baostock as bs

    calls = []

    def fetch(_bs, stock, period, start, end, flag):
        calls.append((stock, flag))
        if flag == blocked_flag:
            raise RuntimeError(f"{BLACK}（10001011）")
        import pandas as pd
        return pd.DataFrame({"time": pd.to_datetime(["2025-01-02"]), "close": [1.0]})

    monkeypatch.setattr(bs, "login", lambda: SimpleNamespace(error_code="0", error_msg=""))
    monkeypatch.setattr(bs, "logout", lambda: None)
    monkeypatch.setattr(worker, "_fetch_kline_once", fetch)
    monkeypatch.setattr(worker, "_prepare_base_df", lambda df: df)
    tasks, results, progress = queue.Queue(), queue.Queue(), queue.Queue()
    for i in range(3):
        tasks.put({"stock_code": f"60000{i}.SH", "bs_code": f"sh.60000{i}", "period": "1d",
                   "start_date": "2025-01-02", "end_date": "2025-01-02", "task_id": i})
    tasks.put(None)
    worker._baostock_download_worker(tasks, results, progress)
    assert {stock for stock, _ in calls} == {"sh.600000"}
    assert results.get_nowait()["success"] is False and results.empty()
    fatal = [e for e in list(progress.queue) if e["type"] == "fatal"]
    assert len(fatal) == 1 and guard.is_blacklist_error(fatal[0]["msg"])


class _Importer:
    """第一只成功取不到，进程报告黑名单。"""
    submitted = 0

    def __init__(self, **kwargs):
        assert "num_workers" not in kwargs

    def start(self):
        pass

    def add_task(self, *args, **kwargs):
        type(self).submitted += 1
        return type(self).submitted

    add_adjustment_task = add_task

    def get_result(self, timeout=0):
        return {"task_id": 1, "success": False, "error": BLACK}

    def get_all_progress(self):
        return [{"type": "fatal", "msg": f"BaoStock登录失败: {BLACK}（10001011）"}]

    def stop(self, *args, **kwargs):
        pass

    force_stop = stop


def _thread(tmp_path, stocks):
    from duckdb_storage import viewer
    from duckdb_storage.manager import DuckDBManager

    manager = DuckDBManager(data_root=str(tmp_path), read_only=False)
    thread = viewer.BaoStockImportThread(
        manager, stocks, {"1d": {"start": "20250102", "end": "20250110"}}, None)
    seen = SimpleNamespace(done=[], status=[], errors=[])
    thread.finished.connect(seen.done.append)
    thread.status.connect(seen.status.append)
    thread.error.connect(seen.errors.append)
    return manager, thread, seen


def test_download_thread_stops_whole_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "MultiProcessBaoStockImporter", _Importer)
    _Importer.submitted = 0
    manager, thread, seen = _thread(tmp_path, ["600000.SH", "600001.SH", "600002.SH"])
    monkeypatch.setattr(thread, "_ensure_benchmark_incremental", lambda *args: None)
    try:
        thread.run()
    finally:
        manager.close_all()
    assert not seen.errors and seen.done[0]["blacklisted"] is True
    assert seen.done[0]["cancelled"] is False
    assert _Importer.submitted == 1
    assert guard.BLACKLIST_MESSAGE in seen.status
    assert guard.acquire_session("下一次") == ""


def test_benchmark_login_blacklisted_skips_download(tmp_path, monkeypatch):
    import baostock as bs

    monkeypatch.setattr(bs, "login", lambda: SimpleNamespace(error_code="10001011", error_msg=BLACK))
    monkeypatch.setattr(worker, "MultiProcessBaoStockImporter", _Importer)
    _Importer.submitted = 0
    manager, thread, seen = _thread(tmp_path, ["600000.SH"])
    try:
        thread.run()
    finally:
        manager.close_all()
    assert seen.done[0]["blacklisted"] is True and seen.done[0]["benchmark_error"] == guard.BLACKLIST_MESSAGE
    assert _Importer.submitted == 0


def test_thread_refuses_when_another_task_is_active(tmp_path):
    guard.acquire_session("指标下载")
    manager, thread, seen = _thread(tmp_path, ["600000.SH"])
    try:
        thread.run()
    finally:
        manager.close_all()
    assert not seen.done and "指标下载" in seen.errors[0]
    assert guard._active == "指标下载"


def test_stock_info_tells_missing_from_unreadable(tmp_path):
    from duckdb_storage.manager import DuckDBManager

    manager = DuckDBManager(data_root=str(tmp_path), read_only=False)
    assert manager.get_stock_info("000001.SH") == {}
    manager.close_all()
    manager._metadata_conn = None
    (tmp_path / "metadata.db").write_bytes(b"not a duckdb file" * 100)
    assert manager.get_stock_info("000001.SH") is None
