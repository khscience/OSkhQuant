"""v2（2026-11-13）：tqcenter 版本范围/接口能力校验、官方 240000 条上限、单位护栏与模式预留。"""
import sys
from types import ModuleType
from unittest.mock import Mock

import pandas as pd
import pytest

from duckdb_storage import tdx_client, tdx_worker
from duckdb_storage.tdx_common import (SDK_ROW_LIMIT, TdxError, check_sdk_capabilities, check_sdk_version,
                                       client_environment, sdk_version, validate_mode)
from duckdb_storage.tdx_importer import check_unit_consistency, normalize_records
from tests.test_tdx_transport import environment, install_sdk, request


def fake_client(root, version_line="    Version: 1.3.2\n"):
    sdk = root / "PYPlugins" / "user" / "tqcenter.py"
    sdk.parent.mkdir(parents=True)
    sdk.write_text("import ctypes\n'''\n" + version_line + "    2026-10-30\n'''\n", encoding="utf-8")
    (root / "PYPlugins" / "TPythClient.dll").write_bytes(b"dll")
    return root


def test_official_row_limit_is_240000():
    assert SDK_ROW_LIMIT == 240000


@pytest.mark.skipif(sys.platform != "win32", reason="tqcenter 客户端模式仅 Windows")
def test_client_environment_reads_version_and_marks_unverified(tmp_path):
    env = client_environment(fake_client(tmp_path))
    assert env["sdk_version"] == "1.3.2"
    assert env["sdk_verified"] is False
    assert env["mode"] == "client"
    assert check_sdk_version(env) == "1.3.2"


def test_sdk_version_reads_module_variable_of_official_1_3_2(tmp_path):
    """官方 1.3.2 实物（2026-11-12 金融终端）只有 __version__ 变量，没有 Version: 注释。"""
    sdk = tmp_path / "tqcenter.py"
    sdk.write_text('import json' + chr(10) + '__version__ = "1.3.2"' + chr(10) + '__version_date__ = "2026-10-30"' + chr(10),
                   encoding="utf-8")
    assert sdk_version(sdk) == "1.3.2"
    assert check_sdk_version({"sdk_version": sdk_version(sdk)}) == "1.3.2"


def test_sdk_version_missing_header(tmp_path):
    fake_client(tmp_path, version_line="")
    assert sdk_version(tmp_path / "PYPlugins" / "user" / "tqcenter.py") is None


@pytest.mark.parametrize("version,ok", [("1.1.0", True), ("1.3.2", True), ("1.9.99", True),
                                        ("1.0.9", False), ("2.0.0", False), (None, False)])
def test_version_range(version, ok):
    if ok:
        assert check_sdk_version({"sdk_version": version}) == version
    else:
        with pytest.raises(TdxError, match="TDX_SDK_UNSUPPORTED"):
            check_sdk_version({"sdk_version": version})


@pytest.mark.parametrize("version,ok", [("1.3.2", True), ("2.0.0", False)])
def test_parent_accepts_new_minor_version_without_fingerprint(monkeypatch, tmp_path, version, ok):
    env = dict(environment(tmp_path, version), sdk_sha256="new-sdk-hash", dll_sha256="new-dll-hash")
    monkeypatch.setattr(tdx_client, "client_environment", lambda root: env)
    if ok:
        assert tdx_client.TdxClient(tmp_path, tmp_path / "w").environment["sdk_version"] == version
    else:
        with pytest.raises(TdxError, match="TDX_SDK_UNSUPPORTED"):
            tdx_client.TdxClient(tmp_path, tmp_path / "w")


class _Tq:
    def initialize(self, path): pass
    def close(self): pass
    def refresh_kline(self, stock_list, period): pass
    def get_market_data(self, field_list=[], stock_list=[], period="", start_time="", end_time="",
                        count=-1, dividend_type=None, fill_data=True): return {}


def test_capabilities_accept_official_signature():
    check_sdk_capabilities(_Tq())


def test_capabilities_reject_missing_method_or_renamed_parameter():
    tq = _Tq()
    tq.refresh_kline = None
    with pytest.raises(TdxError, match="TDX_SDK_INCOMPATIBLE"):
        check_sdk_capabilities(tq)

    class Renamed(_Tq):
        def get_market_data(self, field_list=[], stock_list=[], period="", start_time="", end_time="",
                            count=-1, adjust_type=None, fill_data=True): return {}
    with pytest.raises(TdxError, match="TDX_SDK_INCOMPATIBLE"):
        check_sdk_capabilities(Renamed())


def test_worker_rejects_incompatible_sdk_before_query(monkeypatch, tmp_path):
    sdk = install_sdk(monkeypatch, tmp_path)

    class NoRefresh:
        initialize = close = get_market_data = Mock()
    sdk.tq = NoRefresh()
    with pytest.raises(TdxError, match="TDX_SDK_INCOMPATIBLE"):
        tdx_worker.execute(request(tmp_path))
    NoRefresh.get_market_data.assert_not_called()


def test_worker_without_internal_hook_still_reads_but_empty_is_unclassified(monkeypatch, tmp_path):
    sdk = install_sdk(monkeypatch, tmp_path)
    # 新版 SDK 若没有内部分页函数 _call_kline_json_all_pages：照常读行情，但不再能分类空返回。
    del sdk._call_kline_json_all_pages
    frame = lambda value: pd.DataFrame({"000001.SZ": [value]}, index=pd.to_datetime(["2026-09-23 09:31"]))
    raw = {k: frame(v) for k, v in dict(Open=10, High=11, Low=9, Close=10, Volume=1050, Amount=1.05).items()}
    sdk.tq.get_market_data.side_effect = lambda **kw: raw
    result = tdx_worker.execute(request(tmp_path))
    assert result["diagnostics_observed"] is False
    assert len(result["records"]) == 1
    sdk.tq.get_market_data.side_effect = lambda **kw: {}
    with pytest.raises(TdxError, match="TDX_EMPTY_UNCLASSIFIED"):
        tdx_worker.execute(request(tmp_path))


def bars(volume, amount, low=9.8, high=10.2):
    return pd.DataFrame(dict(time=pd.to_datetime(["2026-09-23 09:31"]), open=[10.0], high=[high], low=[low],
                             close=[10.0], volume=[float(volume)], amount=[amount]))


@pytest.mark.parametrize("volume,amount", [(105000, 105.0), (100, 0.1), (100, 0.11), (100, 0.09), (0, 0.0),
                                           (105000, None)])
def test_unit_guard_accepts_shares_and_wan_yuan(volume, amount):
    check_unit_consistency(bars(volume, amount))


def test_unit_guard_tolerates_coarse_early_amounts():
    # 实测：平安银行 1991-04-05 量 200 股、价 48.52、额 1.0 万元
    check_unit_consistency(bars(200, 1.0, low=48.52, high=48.52))


@pytest.mark.parametrize("volume,amount", [(1050, 105.0),           # 成交量变成手（应为股）
                                           (105000, 1050000.0),     # 成交额变成元（应为万元）
                                           (105000, 1.05)])         # 成交额缩小 100 倍
def test_unit_guard_rejects_scale_changes(volume, amount):
    with pytest.raises(TdxError, match="TDX_UNIT_INVALID"):
        check_unit_consistency(bars(volume, amount))


def test_unit_guard_runs_inside_normalize_but_not_for_index_or_adjusted():
    rows = [dict(time="2026-09-23 09:31", open=10., high=10.2, low=9.8, close=10., volume=1050., amount=10.5)]
    with pytest.raises(TdxError, match="TDX_UNIT_INVALID"):
        normalize_records(rows, "000001.SZ", "1m", "20260923", "20260923")
    normalize_records(rows, "000001.SZ", "1m", "20260923", "20260923", adjusted=True)
    daily = [dict(time="2026-09-23", open=4000., high=4010., low=3990., close=4000., volume=157143824., amount=33000000.)]
    assert len(normalize_records(daily, "000300.SH", "1d", "20260923", "20260923")) == 1


def test_unit_guard_keeps_isolated_source_anomaly_but_reports_it():
    # 实测：平安银行 1995-11-17 量 4600 股、额 334 万元（约 100 倍），全史 8490 根中仅此一根
    good = bars(105000, 105.0)
    rows = pd.concat([good] * 40 + [bars(4600, 334.0, low=7.15, high=7.2)], ignore_index=True)
    rows["time"] = pd.date_range("2026-01-01", periods=len(rows), freq="D")
    assert check_unit_consistency(rows) == [rows.time.iloc[-1].isoformat()]
    many = pd.concat([good] * 10 + [bars(1050, 105.0)] * 2, ignore_index=True)
    with pytest.raises(TdxError, match="TDX_UNIT_INVALID"):
        check_unit_consistency(many)


def test_only_client_mode_is_available():
    # 开源版只有通达信客户端模式；后台 Key（tdxaidata）等其他名称一律拒绝
    assert validate_mode(None) == "client"
    assert validate_mode("CLIENT") == "client"
    for name in ("cloud", "pytdx"):
        with pytest.raises(TdxError, match="INVALID_REQUEST"):
            validate_mode(name)


def test_empty_client_dir_asks_to_start_client():
    """沙盒验收：没装/没开通达信、目录也没填时，提示先启动客户端，而不是“目录无效”。"""
    import struct
    import sys
    import pytest
    from duckdb_storage import tdx_common
    if sys.platform != "win32" or struct.calcsize("P") != 8:
        pytest.skip("只在 Windows 64 位检查")
    with pytest.raises(tdx_common.TdxError) as exc:
        tdx_common.client_environment("")
    assert exc.value.code == "TDX_CLIENT_NOT_FOUND"
    text = tdx_common.friendly_error(exc.value.code, str(exc.value))
    assert "请先启动并登录通达信客户端" in text and "目录无效" not in text


def test_busy_client_is_connected_again(monkeypatch):
    """客户端正忙时新连接会报 timeout：隔一会儿再连；别的错误不重试，一直连不上才说明客户端没应答。"""
    monkeypatch.setattr(tdx_worker.time, "sleep", lambda _seconds: None)
    busy = RuntimeError("timeout or deferred")
    tq = Mock()
    tq.initialize.side_effect = [busy, busy, None]
    tdx_worker._connect(tq)
    assert tq.initialize.call_count == 3
    tq.initialize.side_effect = busy
    with pytest.raises(TdxError, match="TDX_CLIENT_BUSY"):
        tdx_worker._connect(tq)
    tq.initialize.reset_mock(side_effect=True)
    tq.initialize.side_effect = RuntimeError("初始化应答 JSON 格式错误")
    with pytest.raises(RuntimeError, match="JSON"):
        tdx_worker._connect(tq)
    assert tq.initialize.call_count == 1
