# coding: utf-8
"""行情时间统一按北京时间换算，结果与本机时区无关（由 V3 3.5.0 移植）。

在子进程里切换 TZ，断言框架的时间换算结果完全相同。
"""
import datetime as dt
import json
import os
import subprocess
import sys

import pandas as pd

import khTz

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_PROBE = r"""
import json, sys, datetime as dt
import numpy as np
sys.path.insert(0, sys.argv[1])
import khTz, khFrame, khDynamicLoader
ts = 1748223000  # 2025-05-26 09:30:00 北京时间
day, sec = khFrame._local_seconds_of_day(np.array([ts], dtype="float64"))
out = {
    "wall": khTz.cn_fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
    "back": khTz.cn_timestamp(dt.datetime(2025, 5, 26, 9, 30)),
    "sec_of_day": float(sec[0]),
    "daily": khFrame._normalize_daily_time_values([ts * 1000]).tolist(),
    "axis": int(khFrame._cn_ts(dt.datetime(2025, 5, 26, 13, 0))),
    "idx": khFrame._index_strings_to_local_epoch_seconds(["20250526093000"]).tolist(),
    "cb": khFrame._callback_time_info({}, "2025-05-26", "09:30:00", False)["timestamp"],
    "loader_date": khDynamicLoader.DynamicDataLoader._time_to_date_str(None, 1748210400),
    "adapter_offset": __import__("duckdb_storage.xtdata_adapter", fromlist=["x"])._LOCAL_TZ_OFFSET_SECONDS,
}
print(json.dumps(out))
"""


def _probe(tz_value):
    env = dict(os.environ)
    env["TZ"] = tz_value
    env["PYTHONIOENCODING"] = "utf-8"
    res = subprocess.run([sys.executable, "-c", _PROBE, ROOT], env=env, capture_output=True,
                         text=True, encoding="utf-8", timeout=300)
    assert res.returncode == 0, res.stderr[-2000:]
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_conversions_independent_of_machine_timezone():
    results = {tz: _probe(tz) for tz in ("CST-8", "ICT-7", "UTC0", "EST5")}
    base = results["CST-8"]
    assert base["wall"] == "2025-05-26 09:30:00"
    assert base["back"] == 1748223000
    assert base["sec_of_day"] == 9.5 * 3600
    assert base["idx"] == [1748223000]
    assert base["cb"] == 1748223000
    assert base["daily"] == [(1748223000 - 9.5 * 3600) * 1000]
    assert base["loader_date"] == "20250526"   # 北京时间 05-26 06:00，UTC 仍是 05-25
    assert base["adapter_offset"] == 8 * 3600
    for tz, got in results.items():
        assert got == base, (tz, got, base)


def test_fixed_utc8_and_matches_pandas_after_1991():
    naive = dt.datetime(1991, 6, 1)
    assert khTz.cn_timestamp(naive) == (naive - dt.datetime(1970, 1, 1)).total_seconds() - 8 * 3600
    from duckdb_storage import xtdata_adapter
    assert xtdata_adapter._LOCAL_TZ_OFFSET_SECONDS == 8 * 3600
    for text in ("1992-06-01 00:00:00", "2025-05-26 09:30:00", "2026-12-13 14:59:59"):
        naive = dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        pandas_ts = pd.Timestamp(naive).tz_localize("Asia/Shanghai").value / 1e9
        assert khTz.cn_timestamp(naive) == pandas_ts
        assert khTz.cn_fromtimestamp(pandas_ts) == naive


def test_is_trade_time_uses_beijing_clock(monkeypatch):
    import khQTTools
    monkeypatch.setattr(khQTTools, "_cn_now", lambda: dt.datetime(2025, 5, 26, 9, 45))
    assert khQTTools.is_trade_time() is True
    monkeypatch.setattr(khQTTools, "_cn_now", lambda: dt.datetime(2025, 5, 26, 8, 45))
    assert khQTTools.is_trade_time() is False
