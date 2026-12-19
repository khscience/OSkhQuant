# -*- coding: utf-8 -*-
"""BaoStock 网络错误重试：主进程不结束报错的进程，由进程自己重登。

结束空闲在 task_queue.get() 上的进程会让队列读锁永远不释放，
补位的新进程取不到任务，重试会一直排队到超时。
"""
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from duckdb_storage import baostock_import_worker as W  # noqa: E402


def _importer():
    imp = W.MultiProcessBaoStockImporter(num_workers=1, max_task_retries=2, retry_backoff=[1.0])
    payload = {"task_id": 1, "stock_code": "600000.SH", "period": "1d", "task_kind": "kline", "attempt": 0}
    imp._task_meta[1] = {"payload": payload, "attempt": 0, "stage": "running", "pid": 4321}
    return imp


def test_transient_error_does_not_terminate_worker():
    imp = _importer()
    killed = []
    imp._terminate_worker_pid = lambda pid: killed.append(pid)
    result = {"task_id": 1, "success": False, "attempt": 0, "worker_pid": 4321,
              "error": "网络接收错误：连接被远程主机断开"}
    assert imp._retry_or_discard_result(result) is True
    assert killed == []
    meta = imp._task_meta[1]
    assert meta["stage"] == "retry_wait"
    assert meta["attempt"] == 1


class _FakeBs:
    def __init__(self, codes):
        self.codes = list(codes)
        self.logouts = 0

    def logout(self):
        self.logouts += 1

    def login(self):
        code = self.codes.pop(0)
        return SimpleNamespace(error_code=code, error_msg="网络接收错误" if code != "0" else "")


class _Q:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


def test_relogin_after_transient_error_success(monkeypatch):
    monkeypatch.setattr(W, "_login_with_backoff",
                        lambda bs, q: bs.login())
    bs = _FakeBs(["0"])
    assert W._relogin_after_transient_error(bs, _Q()) is True
    assert bs.logouts == 1


def test_relogin_failure_tells_worker_to_exit(monkeypatch):
    monkeypatch.setattr(W, "_login_with_backoff",
                        lambda bs, q: bs.login())
    bs = _FakeBs(["10002007"])
    q = _Q()
    assert W._relogin_after_transient_error(bs, q) is False
    assert any("重新登录失败" in item.get("msg", "") for item in q.items)
