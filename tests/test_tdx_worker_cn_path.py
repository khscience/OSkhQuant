# coding: utf-8
"""数据目录名带中文时，通达信取数进程要能读到请求文件；意外出错写日志，不弹窗卡住。

打包版不认 PYTHONIOENCODING，按系统编码（GBK）读管道，源码版遇不到。
"""
import io
import json
import os
import subprocess
import sys

import pytest

from duckdb_storage import tdx_client, tdx_worker
from duckdb_storage.tdx_common import TdxError


@pytest.mark.parametrize("module", [tdx_worker])
@pytest.mark.parametrize("folder", ["khData_行情库", "khData_行情"])  # 奇数、偶数个汉字乱码的样子不同
def test_worker_reads_chinese_folder_when_system_encoding_is_gbk(tmp_path, module, folder):
    """打包版的真实情形：父进程按 UTF-8 写路径，子进程默认按 GBK 读。"""
    request = tmp_path / folder / "tdx_imports" / "request.json"
    request.parent.mkdir(parents=True)
    request.write_text(json.dumps({"request_id": "r1", "kind": "none", "stock": "1"}), encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "gbk", "PYTHONUTF8": "0"}
    proc = subprocess.run([sys.executable, module.__file__, "--serve"], input=f"{request}\n".encode("utf-8"),
                          capture_output=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-800:]
    assert b"@@TDX_WORKER_DONE@@ r1 error" in proc.stdout
    assert json.loads(request.with_name("response.json").read_text(encoding="utf-8"))["request_id"] == "r1"


@pytest.mark.parametrize("module", [tdx_worker])
def test_unexpected_error_is_logged_not_raised(tmp_path, monkeypatch, module):
    """外抛的话打包版会弹窗，没人点掉任务就一直卡着；写进日志、返回 1，父进程马上能报出来。"""
    log = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(str(tmp_path / "没有这个文件" / "request.json") + "\n"))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", log)
    assert module.serve() == 1
    assert "FileNotFoundError" in log.getvalue()


def test_crashed_worker_is_asked_once_more(tmp_path, monkeypatch):
    """取数进程意外退出时换个新进程再问一次；接口报错不重试。"""
    monkeypatch.setattr(tdx_client, "client_environment", lambda path: {})
    monkeypatch.setattr(tdx_client, "check_sdk_version", lambda env: None)
    client = tdx_client.TdxClient(str(tmp_path), tmp_path / "work")
    calls = []

    def once(fields, limit, code="TDX_PROTOCOL_ERROR"):
        calls.append(1)
        if len(calls) == 1:
            raise TdxError(code, "x")
        return {"ok": True}

    monkeypatch.setattr(client, "_request_once", once)
    assert client._request({}, 1) == {"ok": True} and len(calls) == 2
    calls.clear()
    monkeypatch.setattr(client, "_request_once", lambda f, l: once(f, l, "TDX_SDK_ERROR"))
    with pytest.raises(TdxError):
        client._request({}, 1)
    assert len(calls) == 1
