# coding: utf-8
"""数据管理导入窗口的手动输入代码：补全后缀后逐个校验，格式不对整批不开始（移植 V3.5.0）。"""
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from duckdb_storage import import_dialog_common as common
from duckdb_storage.viewer import BaoStockImportDialog, TushareImportDialog, _normalize_market_security_code


def test_prefix_style_codes_are_recognised():
    assert _normalize_market_security_code("sh600000") == "600000.SH"
    assert _normalize_market_security_code("SZ.000001") == "000001.SZ"
    assert _normalize_market_security_code("600000") == "600000.SH"


def _fake(text, *, indicator=False):
    edit = SimpleNamespace(toPlainText=lambda: text)
    off = SimpleNamespace(isChecked=lambda: False)
    on = SimpleNamespace(isChecked=lambda: True)
    return SimpleNamespace(
        preset_radio=off, file_radio=off, manual_radio=on, manual_edit=edit,
        indicator_preset_radio=off, indicator_file_radio=off,
        indicator_manual_radio=on if indicator else off, indicator_manual_edit=edit,
        _normalize_stock_code_with_market=_normalize_market_security_code,
    )


@pytest.mark.parametrize("cls", [BaoStockImportDialog, TushareImportDialog])
def test_manual_codes_split_on_spaces_and_commas(cls):
    got = cls.get_stock_list(_fake("000001.SZ, 600000\nsh510300；000001.SZ"))
    assert sorted(got) == ["000001.SZ", "510300.SH", "600000.SH"]


@pytest.mark.parametrize("cls", [BaoStockImportDialog, TushareImportDialog])
def test_glued_codes_are_rejected(cls):
    with pytest.raises(common.InvalidManualCodes) as info:
        cls.get_stock_list(_fake("000001.SZ000002\n600000"))
    assert "000001.SZ000002" in str(info.value)


def test_indicator_manual_codes_are_checked():
    with pytest.raises(common.InvalidManualCodes):
        BaoStockImportDialog.get_indicator_stock_list(_fake("12345", indicator=True))
