import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
import subprocess
import sys

import pandas as pd
import pytest

from duckdb_storage import tdx_client, tdx_worker
from duckdb_storage.tdx_common import VERIFIED_DLL_HASHES, VERIFIED_SDK_HASHES, TdxError


def environment(tmp_path, version="1.1.0"):
    return dict(client_path=str(tmp_path), sdk_path=str(tmp_path / "tqcenter.py"),
                sdk_sha256=next(iter(VERIFIED_SDK_HASHES)), dll_sha256=next(iter(VERIFIED_DLL_HASHES)),
                sdk_version=version)


def request(tmp_path):
    return dict(environment(tmp_path), stock="000001.SZ", period="1m", start="20260923", end="20260923", refresh=False)


def install_sdk(monkeypatch, tmp_path, *, diagnostic=None, empty=False, transpose=False, no_amount=False,
                stamp="2026-09-23 09:31"):
    env = environment(tmp_path)
    monkeypatch.setattr(tdx_worker, "client_environment", lambda root: env)
    sdk = ModuleType("tqcenter")
    sdk.__file__ = env["sdk_path"]
    sdk._call_kline_json_all_pages = lambda: {"ErrorId": 0} if diagnostic is None else diagnostic
    sdk.tq = Mock()
    fields = dict(Open=10, High=11, Low=9, Close=10, Volume=1050, Amount=1.05)
    raw = {} if empty else {key: pd.DataFrame({"000001.SZ": [value]}, index=pd.to_datetime([stamp]))
                          for key, value in fields.items() if not (no_amount and key == "Amount")}
    if transpose:
        raw = {key: value.T for key, value in raw.items()}
    def get(**kwargs):
        sdk._call_kline_json_all_pages()
        return raw
    sdk.tq.get_market_data.side_effect = get
    sdk.tq.refresh_kline.return_value = '{"ErrorId": 0}'
    monkeypatch.setitem(sys.modules, "tqcenter", sdk)
    return sdk


@pytest.mark.parametrize("transpose", [False, True])
def test_worker_axes_raw_units_no_trade(monkeypatch, tmp_path, transpose):
    sdk = install_sdk(monkeypatch, tmp_path, transpose=transpose)
    result = tdx_worker.execute(request(tmp_path))
    assert result["records"][0]["volume"] == 1050
    assert result["records"][0]["amount"] == 1.05
    assert sdk.tq.get_market_data.call_args.kwargs["fill_data"] is False
    assert sdk.tq.get_market_data.call_args.kwargs["dividend_type"] == "none"
    assert {call[0] for call in sdk.tq.method_calls} == {"initialize", "get_market_data", "close"}


def test_worker_amount_null(monkeypatch, tmp_path):
    install_sdk(monkeypatch, tmp_path, no_amount=True)
    assert tdx_worker.execute(request(tmp_path))["records"][0]["amount"] is None


@pytest.mark.parametrize("diagnostic", [{"ErrorId": 5}, {"ErrorId": 0, "Errors": ["page failed"]},
    {"ErrorId": 0, "Value": {"000001.SZ": {"ErrorId": 8}}}])
def test_hidden_sdk_errors_are_not_empty(monkeypatch, tmp_path, diagnostic):
    sdk = install_sdk(monkeypatch, tmp_path, empty=True, diagnostic=diagnostic)
    with pytest.raises(TdxError, match="TDX_UPSTREAM_ERROR"):
        tdx_worker.execute(request(tmp_path))
    sdk.tq.close.assert_called_once()


def test_empty_requires_positive_success_code(monkeypatch, tmp_path):
    install_sdk(monkeypatch, tmp_path, empty=True, diagnostic={})
    with pytest.raises(TdxError, match="TDX_EMPTY_UNCLASSIFIED"):
        tdx_worker.execute(request(tmp_path))
    install_sdk(monkeypatch, tmp_path, empty=True)
    assert tdx_worker.execute(request(tmp_path))["records"] == []


def test_refresh_once_failure_not_retried(monkeypatch, tmp_path):
    sdk = install_sdk(monkeypatch, tmp_path)
    sdk.tq.refresh_kline.return_value = '{"ErrorId": 9}'
    with pytest.raises(TdxError, match="TDX_CACHE_NOT_READY"):
        tdx_worker.execute(dict(request(tmp_path), refresh=True))
    sdk.tq.refresh_kline.assert_called_once()
    sdk.tq.get_market_data.assert_not_called()


def test_hash_change_rejected_before_initialize(monkeypatch, tmp_path):
    sdk = install_sdk(monkeypatch, tmp_path)
    with pytest.raises(TdxError, match="TDX_SDK_CHANGED"):
        tdx_worker.execute(dict(request(tmp_path), sdk_sha256="changed"))
    sdk.tq.initialize.assert_not_called()


def test_non_windows_fails_before_loading_sdk(monkeypatch, tmp_path):
    from duckdb_storage.tdx_common import client_environment
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(TdxError, match="TDX_UNSUPPORTED_PLATFORM"):
        client_environment(tmp_path)


@pytest.mark.parametrize("stamp", ["2026-09-23 09:31:00.000001", "2026-09-23 09:31:00+00:00"])
def test_worker_must_not_strip_invalid_time_precision_or_timezone(monkeypatch, tmp_path, stamp):
    from duckdb_storage.tdx_importer import normalize_records
    install_sdk(monkeypatch, tmp_path, stamp=stamp)
    result = tdx_worker.execute(request(tmp_path))
    with pytest.raises(TdxError, match="TDX_TIME_INVALID"):
        normalize_records(result["records"], "000001.SZ", "1m", "20260923", "20260923")


# ---------------------------------------------------------------- 常驻 worker 传输（真实子进程）
FAKE_WORKER = r"""
import json, sys, time
from pathlib import Path
mode = sys.argv[1]
for line in sys.stdin:
    line = line.strip()
    if line == "exit":
        break
    req = json.loads(Path(line).read_text(encoding="utf-8"))
    print("SDK noise to stdout", flush=True)          # 非协议行必须被忽略
    if mode == "hang":
        time.sleep(60)
    if mode == "crash":
        sys.exit(3)
    ok = mode != "upstream_error"
    rid = "other" if mode == "wrong_id" else req["request_id"]
    resp = {"protocol": 1, "request_id": rid, "ok": ok, "records": [{"pid": __import__("os").getpid()}],
            "error": {"code": "TDX_UPSTREAM_ERROR", "message": "error"}}
    Path(line).with_name("response.json").write_text(json.dumps(resp), encoding="utf-8")
    print("@@TDX_WORKER_DONE@@ %s %s" % (req["request_id"], "ok" if ok else "error"), flush=True)
    if not ok:
        break
"""


def fake_client(monkeypatch, tmp_path, mode, timeout=90):
    monkeypatch.setattr(tdx_client, "client_environment", lambda root: environment(tmp_path))
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER, encoding="utf-8")
    monkeypatch.setattr(tdx_client.TdxClient, "_command", lambda self: [sys.executable, str(script), mode])
    return tdx_client.TdxClient(tmp_path, tmp_path / "responses", timeout=timeout)


def test_persistent_worker_serves_many_requests_in_one_process(monkeypatch, tmp_path):
    with fake_client(monkeypatch, tmp_path, "ok") as client:
        pids = {client.fetch(code, "1d", "20260923", "20260923")["records"][0]["pid"]
                for code in ("000001.SZ", "600000.SH", "510300.SH")}
        assert len(pids) == 1 and client.workers_started == 1
        proc = client._proc
    assert proc.poll() is not None  # close() 让 worker 退出


@pytest.mark.parametrize("case", ["wrong_id", "upstream_error", "crash"])
def test_persistent_worker_protocol_errors(monkeypatch, tmp_path, case):
    client = fake_client(monkeypatch, tmp_path, case, timeout=10)
    expected = "TDX_UPSTREAM_ERROR" if case == "upstream_error" else "TDX_PROTOCOL_ERROR"
    with pytest.raises(TdxError, match=expected):
        client.fetch("000001.SZ", "1m", "20260923", "20260923")
    client.close()


def test_worker_restarts_after_error_response(monkeypatch, tmp_path):
    client = fake_client(monkeypatch, tmp_path, "upstream_error", timeout=10)
    for _ in range(2):
        with pytest.raises(TdxError, match="TDX_UPSTREAM_ERROR"):
            client.fetch("000001.SZ", "1d", "20260923", "20260923")
    assert client.workers_started == 2 and not client.quarantined
    client.close()


def test_timeout_kills_worker_and_quarantines(monkeypatch, tmp_path):
    client = fake_client(monkeypatch, tmp_path, "hang", timeout=1)
    with pytest.raises(TdxError, match="TDX_CALL_TIMEOUT"):
        client.fetch("000001.SZ", "1m", "20260923", "20260923")
    assert client.quarantined and client._proc is None
    with pytest.raises(TdxError, match="TDX_CALL_TIMEOUT"):
        client.fetch("000001.SZ", "5m", "20260923", "20260923")
    assert client.workers_started == 1


def test_cancel_kills_worker_promptly(monkeypatch, tmp_path):
    import time
    client = fake_client(monkeypatch, tmp_path, "hang", timeout=60)
    began = time.monotonic()
    client.cancelled = lambda: time.monotonic() - began > 0.5
    with pytest.raises(KeyboardInterrupt):
        client.fetch("000001.SZ", "1m", "20260923", "20260923")
    assert time.monotonic() - began < 5 and client.quarantined and client._proc is None


def test_session_initializes_once_and_detects_sdk_change(monkeypatch, tmp_path):
    sdk = install_sdk(monkeypatch, tmp_path)
    stamps = iter([("a",), ("a",), ("b",)])
    monkeypatch.setattr(tdx_worker, "_file_stamp", lambda env: next(stamps))
    session = tdx_worker._Session()
    assert session.handle(request(tmp_path))["records"]
    assert session.handle(request(tmp_path))["records"]
    sdk.tq.initialize.assert_called_once()
    changed = dict(environment(tmp_path), sdk_sha256="changed")
    monkeypatch.setattr(tdx_worker, "client_environment", lambda root: changed)
    with pytest.raises(TdxError, match="TDX_SDK_CHANGED"):
        session.handle(request(tmp_path))
    session.close()
    sdk.tq.close.assert_called_once()


def test_session_batch_refresh(monkeypatch, tmp_path):
    sdk = install_sdk(monkeypatch, tmp_path)
    monkeypatch.setattr(tdx_worker, "_file_stamp", lambda env: ("a",))
    session = tdx_worker._Session()
    out = session.handle(dict(environment(tmp_path), kind="refresh", stock_list=["000001.SZ", "600000.SH"], period="1d"))
    assert out["refreshed"] == ["000001.SZ", "600000.SH"]
    sdk.tq.refresh_kline.assert_called_once_with(stock_list=["000001.SZ", "600000.SH"], period="1d")
    with pytest.raises(TdxError, match="TDX_UNSUPPORTED_SYMBOL"):
        session.handle(dict(environment(tmp_path), kind="refresh", stock_list=["830799.BJ"], period="1d"))
    session.close()
