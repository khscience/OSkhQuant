"""tdx导入「恢复上次进度」只补没做完的“证券×周期”，不再从第一只重新取一遍。"""
import json
from pathlib import Path
from unittest.mock import Mock

from duckdb_storage.tdx_service import completed_units, download, resume_options
from tests.test_tdx_cli import PROFILE, options, raw

STOCKS = ["600309.SH", "600000.SH", "000001.SZ", "601318.SH", "600519.SH"]


def _client(calls, stop_after=None, state=None):
    client = Mock(environment={"profile": PROFILE}, quarantined=False)

    def fetch(stock, period, *a, **k):
        calls.append(stock)
        if stop_after is not None and len(calls) >= stop_after:
            state["stop"] = True
        return {"records": raw(period)}

    client.fetch.side_effect = fetch
    return client


def _resume(manifest_path):
    return resume_options(manifest_path)


def test_resume_skips_units_completed_before_stop(tmp_path, tmp_settings):
    calls, state = [], {"stop": False}
    first = download(options(tmp_path, stocks=STOCKS, workers=1),
                     client_factory=lambda *a, **k: _client(calls, stop_after=2, state=state),
                     cancelled=lambda: state["stop"])
    assert first["status"] == "cancelled"
    manifest = json.loads(Path(first["manifest"]).read_text(encoding="utf-8"))
    done = completed_units(manifest)
    assert done and len(done) < len(STOCKS)

    resumed_options = _resume(first["manifest"])
    assert {tuple(x) for x in resumed_options["resume_done"]} == done
    calls2 = []
    second = download(resumed_options, client_factory=lambda *a, **k: _client(calls2))
    assert second["ok"] and second["resumed_skipped"] == len(done)
    fetched = set(calls2)
    assert not fetched & {s for s, _ in done}          # 已完成的不再取
    assert fetched == set(STOCKS) - {s for s, _ in done}  # 没做完的都补上


def test_resume_chain_keeps_earlier_completions(tmp_path, tmp_settings):
    calls, state = [], {"stop": False}
    first = download(options(tmp_path, stocks=STOCKS, workers=1),
                     client_factory=lambda *a, **k: _client(calls, stop_after=2, state=state),
                     cancelled=lambda: state["stop"])
    opts2 = _resume(first["manifest"])
    calls2, state2 = [], {"stop": False}
    second = download(opts2, client_factory=lambda *a, **k: _client(calls2, stop_after=2, state=state2),
                      cancelled=lambda: state2["stop"])
    assert second["status"] == "cancelled"
    opts3 = _resume(second["manifest"])
    done3 = {tuple(x) for x in opts3["resume_done"]}
    assert {tuple(x) for x in opts2["resume_done"]} <= done3  # 第一次的完成项还在
    calls3 = []
    third = download(opts3, client_factory=lambda *a, **k: _client(calls3))
    assert third["ok"]
    assert set(calls3) == set(STOCKS) - {s for s, _ in done3}


def test_failed_unit_is_redone(tmp_path, tmp_settings):
    manifest = {"tasks": [
        {"stock": "600309.SH", "period": "1d", "status": "completed"},
        {"stock": "600000.SH", "period": "1d", "status": "failed"},
        {"stock": "000001.SZ", "period": "1d", "status": "completed"},
        {"stock": "000001.SZ", "period": "1d", "status": "cancelled"},
    ]}
    assert completed_units(manifest) == {("600309.SH", "1d")}


def test_dialog_task_count_subtracts_resume_done():
    from duckdb_storage.tdx_dialog import plan_task_count
    opts = dict(stocks=["A.SH", "B.SH"], periods=["1d", "5m"], skip_benchmark=False,
                resume_done=[["A.SH", "1d"], ["000300.SH", "1d"]])
    assert plan_task_count(opts) == 3
