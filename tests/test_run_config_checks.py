"""2026-12-25 界面排查：运行前检查、配置读写、出错提示、取消与停止后的收尾（不需要窗口的部分）。"""
import json
import os
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from backtest_runtime_config import carry_unmanaged_config, normalize_loaded_config
from BacktestHistoryManager import BacktestHistoryManager
from khConfig import check_backtest_inputs, effective_data_period, parse_trigger_time
from khFrame import CustomTimeTrigger, KhQuantFramework, describe_strategy_error


def _config(kind="1d", times=None, period="1d"):
    return {"backtest": {"trigger": {"type": kind, "custom_times": times or []}}, "data": {"kline_period": period}}


# ───────────── 触发时间点与实际读取的周期 ─────────────

@pytest.mark.parametrize("text,seconds", [("09:30:00", 34200), ("9:30", 34200), ("14：55：03", 53703)])
def test_trigger_time_accepts_common_spellings(text, seconds):
    assert parse_trigger_time(text) == seconds


@pytest.mark.parametrize("text", ["930", "25:00:00", "9:61", "abc", "", "09:30:00:00"])
def test_bad_trigger_time_is_reported_with_the_text(text):
    with pytest.raises(ValueError, match="写法不对"):
        parse_trigger_time(text)


def test_custom_trigger_accepts_short_times_and_sorts():
    trigger = CustomTimeTrigger(None, ["14:55", "9:30", "09:30:00"])
    assert trigger.trigger_seconds == [34200, 53700]


@pytest.mark.parametrize("config,period", [
    (_config("1d"), "1d"), (_config("5m", period="1d"), "5m"), (_config("tick"), "tick"),
    (_config("custom", ["09:30:00", "10:00"]), "1m"), (_config("custom", ["09:30:03"]), "tick"),
])
def test_effective_period_follows_trigger_not_period_box(config, period):
    assert effective_data_period(config) == period


# ───────────── 运行前检查 ─────────────

GOOD = {"init_capital": 1000000, "trade_cost": {"min_commission": 5, "commission_rate": 0.0003, "stamp_tax_rate": 0.0005, "flow_fee": 0}}


def test_normal_inputs_pass():
    check_backtest_inputs(GOOD)
    check_backtest_inputs({"init_capital": "1000000.0"})  # 没写费用时用默认值


@pytest.mark.parametrize("change,words", [
    ({"init_capital": ""}, "初始资金"), ({"init_capital": 0}, "大于 0"), ({"init_capital": float("nan")}, "初始资金"),
    ({"trade_cost": {"commission_rate": 5}}, "0.0003"), ({"trade_cost": {"min_commission": -1}}, "负数"),
    ({"trade_cost": {"stamp_tax_rate": "千五"}}, "不是数字"),
    ({"trigger": {"type": "custom", "custom_times": []}}, "还没有填时间点"),
    ({"trigger": {"type": "custom", "custom_times": ["9点半"]}}, "写法不对"),
])
def test_bad_inputs_are_explained(change, words):
    with pytest.raises(ValueError, match=words):
        check_backtest_inputs({**GOOD, **change})


# ───────────── .kh 读写 ─────────────

def test_saving_keeps_keys_the_window_does_not_manage():
    old = {"metadata": {"author": "a"}, "strategy_params": {"n": 5}, "account": {"account_id": "88"},
           "backtest": {"match_engine": {"mode": "x"}, "init_capital": 1, "pre_trigger": "old"},
           "data": {"stock_list_file": "x.txt", "extra": 1}}
    new = {"account": {"account_id": ""}, "backtest": {"init_capital": 2}, "data": {"stock_list": []}}
    saved = carry_unmanaged_config(new, old)
    assert saved["metadata"] == {"author": "a"} and saved["strategy_params"] == {"n": 5}
    assert saved["backtest"] == {"init_capital": 2, "match_engine": {"mode": "x"}}
    assert saved["data"] == {"stock_list": [], "extra": 1}
    assert saved["account"]["account_id"] == "88"
    assert new == {"account": {"account_id": ""}, "backtest": {"init_capital": 2}, "data": {"stock_list": []}}


def test_loading_accepts_hand_written_variants():
    cfg = normalize_loaded_config({
        "backtest": {"start_time": "2025-01-02", "end_time": "2025/06/01 15:00",
                     "trigger": {"type": "custom", "custom_times": "9:30, 14:55"}},
        "data": {"stock_list": "000001.SZ，600000.SH"}, "market_callback": {"pre_market_enabled": "false"},
    })
    assert (cfg["backtest"]["start_time"], cfg["backtest"]["end_time"]) == ("20250102", "20250601")
    assert cfg["backtest"]["trigger"]["custom_times"] == ["9:30", "14:55"]
    assert cfg["data"]["stock_list"] == ["000001.SZ", "600000.SH"]
    assert cfg["market_callback"]["pre_market_enabled"] is False
    with pytest.raises(ValueError, match="不是看海配置"):
        normalize_loaded_config([1, 2])


# ───────────── 策略出错的提示 ─────────────

def test_strategy_error_names_the_line(tmp_path):
    path = tmp_path / "bad.py"
    path.write_text("def khHandlebar(data):\n    return 1/0\n", encoding="utf-8")
    scope = {}
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), scope)
    try:
        scope["khHandlebar"]({})
    except ZeroDivisionError as error:
        text = describe_strategy_error(error, str(path))
    assert "ZeroDivisionError" in text and "bad.py 第 2 行" in text


# ───────────── 取消、停止后的收尾 ─────────────

def _framework(**extra):
    fw = KhQuantFramework.__new__(KhQuantFramework)
    fw.is_running, fw.cancelled_by_user, fw._new_result_dir = True, False, None
    for name, value in extra.items():
        setattr(fw, name, value)
    return fw


@pytest.mark.parametrize("answer", [True, False])
def test_choosing_stop_in_the_period_prompt_marks_the_run_cancelled(answer):
    config = SimpleNamespace(kline_period="1d", config_dict=_config("1m"))
    fw = _framework(config=config, ui_settings={"confirm_callback": lambda title, text: answer})
    fw._check_period_consistency()
    assert fw.cancelled_by_user is (not answer) and fw.is_running is answer


def test_only_the_empty_result_folder_of_this_run_is_removed(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "benchmark.csv").write_text("x")
    fw = _framework(_new_result_dir=str(empty))
    fw._remove_empty_result_dir()
    assert not empty.exists() and fw._new_result_dir is None

    kept = tmp_path / "kept"
    kept.mkdir()
    for name in ("benchmark.csv", "summary.csv"):
        (kept / name).write_text("x")
    _framework(_new_result_dir=str(kept))._remove_empty_result_dir()
    assert sorted(os.listdir(kept)) == ["benchmark.csv", "summary.csv"]
    _framework()._remove_empty_result_dir()  # 没建过目录


# ───────────── 历史还原 ─────────────

def _result(tmp_path, **columns):
    folder = tmp_path / "result"
    folder.mkdir()
    pd.DataFrame([{"start_time": "20250101", "end_time": "20250601", **columns}]).to_csv(folder / "config.csv", index=False, encoding="utf-8-sig")
    (folder / "mine.py").write_text("old = 1\n", encoding="utf-8")
    (folder / "full_temp_running_config.kh").write_text(json.dumps({"strategy_file": "mine.py", "data": {}}), encoding="utf-8")
    return folder


def _restore(folder):
    got = {}
    parent = SimpleNamespace(restore_config_from_history=lambda config, run_config=None, run_config_path=None: got.update(config=config, run=run_config))
    message = BacktestHistoryManager.restore_strategy_config(SimpleNamespace(parent=parent), {"path": str(folder)})
    return got, message


def test_restore_uses_recorded_location_and_keeps_later_edits(tmp_path):
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    target = strategies / "mine.py"
    target.write_text("edited = 2\n", encoding="utf-8")
    got, message = _restore(_result(tmp_path, strategy_file="mine.py", strategy_path=str(target)))
    assert target.read_text(encoding="utf-8") == "old = 1\n"
    backups = [p for p in strategies.iterdir() if ".bak_" in p.name]
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "edited = 2\n"
    assert got["config"]["strategy_file"] == got["run"]["strategy_file"] == str(target)
    assert "警告" not in message


def test_restore_of_relative_path_runs_the_saved_copy(tmp_path, monkeypatch):
    """旧结果只记了 mine.py：不去覆盖别处的同名文件，直接用结果目录里的那一份。"""
    monkeypatch.chdir(tmp_path)
    other = tmp_path / "mine.py"
    other.write_text("someone else's\n", encoding="utf-8")
    folder = _result(tmp_path, strategy_file="mine.py")
    got, message = _restore(folder)
    assert got["config"]["strategy_file"] == got["run"]["strategy_file"] == str(folder / "mine.py")
    assert other.read_text(encoding="utf-8") == "someone else's\n"
    assert "警告" not in message


def test_restore_of_unchanged_strategy_leaves_no_backup(tmp_path):
    target = tmp_path / "mine.py"
    target.write_text("old = 1\n", encoding="utf-8")
    _restore(_result(tmp_path, strategy_file=str(target)))
    assert not [p for p in tmp_path.iterdir() if ".bak_" in p.name]
