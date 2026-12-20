"""通达信客户端没有 L2 权限时，分钟线导入要直接说明原因（2026-12-20 本机真客户端实测）。

SDK 1.3.2 对分钟线：refresh_kline 只 print「客户端没有L2权限，盘中无法下载小于日线的数据…」并返回 None；
get_market_data 在诊断里给 ErrorId=5「客户端没有L2权限，无法获取小于日线的数据…」。
以前界面只显示「客户端缓存刷新未成功：请确认客户端已登录后重试」，用户看不到真实原因。
"""
import pytest

from duckdb_storage import tdx_worker
from duckdb_storage.tdx_common import TdxError, friendly_error

NO_L2_REFRESH = "客户端没有L2权限，盘中无法下载小于日线的数据，请获取L2权限后重启客户端再尝试。"
NO_L2_QUERY = "客户端没有L2权限，无法获取小于日线的数据，请获取L2权限后重启客户端再尝试。"


class FakeTq:
    def __init__(self, printed="", result=None, diagnostics=None, diagnostic=None):
        self.printed, self.result = printed, result
        self.diagnostics, self.diagnostic = diagnostics, diagnostic

    def refresh_kline(self, stock_list, period):
        if self.printed:
            print(f"刷新K线缓存失败: {self.printed}")
        return self.result

    def get_market_data(self, **kwargs):
        if self.diagnostic is not None:
            self.diagnostics.append(self.diagnostic)
        return {}


def test_refresh_without_l2_reports_no_l2_with_client_reason(capsys):
    with pytest.raises(TdxError) as info:
        tdx_worker._refresh_kline(FakeTq(printed=NO_L2_REFRESH), ["600036.SH"], "5m", "刷新未明确成功")
    assert info.value.code == "TDX_NO_L2"
    assert "客户端提示" in str(info.value) and "L2权限" in str(info.value)
    # SDK 的打印仍留在 worker.log（stderr），不混进 worker 的 stdout 协议行
    captured = capsys.readouterr()
    assert captured.out == "" and NO_L2_REFRESH in captured.err


def test_refresh_other_failure_stays_cache_not_ready():
    with pytest.raises(TdxError) as info:
        tdx_worker._refresh_kline(FakeTq(printed="返回空指针"), ["600036.SH"], "1m", "批量刷新未明确成功")
    assert info.value.code == "TDX_CACHE_NOT_READY"
    assert "返回空指针" in str(info.value)


def test_refresh_success_returns_result():
    ok = '{"ErrorId": "0"}'
    assert tdx_worker._refresh_kline(FakeTq(result=ok), ["600036.SH"], "1d", "x") == ok


def test_query_error_id_5_reports_no_l2():
    diagnostics = []
    tq = FakeTq(diagnostics=diagnostics, diagnostic={"ErrorId": "5", "Error": NO_L2_QUERY})
    request = dict(stock="600036.SH", period="5m", start="20261110", end="20261117", adjustment="none")
    with pytest.raises(TdxError) as info:
        tdx_worker._query(tq, {}, diagnostics, [], request)
    assert info.value.code == "TDX_NO_L2"


def test_query_other_upstream_error_unchanged():
    diagnostics = []
    tq = FakeTq(diagnostics=diagnostics, diagnostic={"ErrorId": "3", "Error": "其他错误"})
    request = dict(stock="600036.SH", period="1d", start="20261110", end="20261117", adjustment="none")
    with pytest.raises(TdxError) as info:
        tdx_worker._query(tq, {}, diagnostics, [], request)
    assert info.value.code == "TDX_UPSTREAM_ERROR"


def test_friendly_text_names_l2_and_alternatives():
    text = friendly_error("TDX_NO_L2", "")
    assert "没有 L2 权限" in text and "日线不受影响" in text
    assert "BaoStock" in text and "Tushare" in text and text.endswith("（TDX_NO_L2）")


def test_user_facing_copy_mentions_l2_for_minutes():
    from kh_quickstart import QUICKSTART_STEPS
    from duckdb_storage.tdx_dialog import MINUTE_HINT_CLIENT
    import kh_first_run
    import inspect
    assert "L2" in QUICKSTART_STEPS[0][1]
    assert "L2" in MINUTE_HINT_CLIENT
    assert "L2 权限" in inspect.getsource(kh_first_run)
