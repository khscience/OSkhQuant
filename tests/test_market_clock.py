# coding: utf-8
"""「今天是哪天、收盘没有」按北京时间判断，与本机时区无关。

原来用本机时间：在北京以东的时区，还没收盘就会被当成已收盘，盘中的半根日线被存成完整日线。
"""
from datetime import datetime

import pytest

DAYS = ["20261222", "20261223", "20261224"]


def _set_clock(monkeypatch, module, text):
    monkeypatch.setattr(module, "cn_now", lambda: datetime.strptime(text, "%Y-%m-%d %H:%M"))


def test_expected_trade_dates_uses_beijing_close(monkeypatch):
    from duckdb_storage import incremental

    _set_clock(monkeypatch, incremental, "2026-12-24 14:50")
    expected, open_days = incremental.expected_trade_dates("20261222", "20261224", trade_days=DAYS)
    assert list(expected) == DAYS[:2] and list(open_days) == ["20261224"]
    _set_clock(monkeypatch, incremental, "2026-12-24 16:30")
    assert list(incremental.expected_trade_dates("20261222", "20261224", trade_days=DAYS)[0]) == DAYS


def test_default_end_date_uses_beijing_close(monkeypatch):
    pytest.importorskip("PyQt5")
    from duckdb_storage import import_dialog_common as common

    _set_clock(monkeypatch, common, "2026-12-24 15:50")
    assert common.last_closed_qdate().toString("yyyyMMdd") == "20261223"
    _set_clock(monkeypatch, common, "2026-12-24 16:00")
    assert common.last_closed_qdate().toString("yyyyMMdd") == "20261224"


def test_tdx_last_closed_day_uses_beijing_close(monkeypatch):
    import khTz
    from duckdb_storage import tdx_service

    _set_clock(monkeypatch, khTz, "2026-12-24 15:50")
    assert tdx_service.last_closed_day().strftime("%Y%m%d") == "20261223"
    _set_clock(monkeypatch, khTz, "2026-12-24 16:00")
    assert tdx_service.last_closed_day().strftime("%Y%m%d") == "20261224"


def test_trade_calendar_covers_2027():
    from khQTTools import get_trade_days_set_checked

    assert len(get_trade_days_set_checked("20270101", "20271231")) == 243
