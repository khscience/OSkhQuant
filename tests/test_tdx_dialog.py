import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import json
import time
import pytest
from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt, QSettings
from PyQt5.QtTest import QTest
from duckdb_storage.tdx_dialog import TdxImportDialog, split_supported, latest_unfinished_manifest
from duckdb_storage.tdx_common import TdxError


# 模块级持有 QApplication，防止局部变量回收后后续用例在无应用对象时建窗口崩溃。
APP = QApplication.instance() or QApplication([])


def prefs(tmp_path):
    return QSettings(str(tmp_path / 'tdx_import.ini'), QSettings.IniFormat)


@pytest.fixture
def dialog(tmp_path, tmp_settings, monkeypatch):
    app = APP
    # 客户端预检在单元测试里视为通过；真实检查由 test_tdx_sdk_compat 与实测覆盖。
    monkeypatch.setattr('duckdb_storage.tdx_common.client_preflight',
                        lambda root: dict(sdk_version='1.1.0', sdk_verified=True, client_running=True))
    import kh_settings
    kh_settings.set_value('tdx_client_path', str(tmp_path / 'client'))
    item = TdxImportDialog(str(tmp_path / 'isolated'), preferences=prefs(tmp_path))
    item.manual_radio.setChecked(True)
    item.manual_edit.setPlainText('000001.SZ\n688981.SH\n510300.SH')
    for check in item.period_checks.values():
        check.setChecked(True)
    item.show()
    app.processEvents()
    yield item
    from PyQt5 import sip
    if not sip.isdeleted(item):
        item.close()
    app.processEvents()


def until(predicate):
    limit = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < limit
        QTest.qWait(20)


def test_ui_defaults_and_data_root_from_manager(dialog, tmp_path):
    opts = dialog.build_options()
    assert set(opts['periods']) <= {'1d', '1m', '5m'}
    assert opts['adjustments'] == ['none', 'front']  # 前复权默认勾上（回测默认用前复权）
    assert opts['mode'] == 'client'
    # 写入数据管理器当前目录（软件设置里的数据目录）；客户端目录取自软件设置，也可以在窗口里改
    assert opts['data_root'] == str(tmp_path / 'isolated')
    assert opts['client_path'] == str(tmp_path / 'client')
    assert dialog.root_edit.isReadOnly() and not dialog.client_edit.isReadOnly()


def test_any_configured_data_root_is_accepted_including_khdata(tmp_path, tmp_settings):
    """写哪个库由用户在设置里决定（2026-11-14），不再拦 khData。"""
    item = TdxImportDialog(str(tmp_path / 'khData'), preferences=prefs(tmp_path))
    item.manual_edit.setPlainText('000001.SZ')
    item.manual_radio.setChecked(True)
    assert item.build_options()['data_root'] == str(tmp_path / 'khData')
    item.close()


def test_missing_data_root_is_reported(tmp_path, tmp_settings):
    item = TdxImportDialog('', preferences=prefs(tmp_path))
    item.manual_radio.setChecked(True)
    with pytest.raises(TdxError, match='TDX_DATA_ROOT_REQUIRED'):
        item.build_options()
    item.close()


def test_fresh_dialog_defaults(tmp_path, tmp_settings):
    item = TdxImportDialog(str(tmp_path / 'main'), preferences=prefs(tmp_path))
    assert item.period_checks['1d'].isChecked()
    assert not item.period_checks['1m'].isChecked() and not item.period_checks['5m'].isChecked()
    assert item.benchmark_check.isChecked() and item.refresh_combo.currentData() == 'auto'
    # 2026-12-18 沙盒验收：只导原始价时，默认前复权回测会被完整性检查拦下，所以前复权默认勾上
    assert item.adjustment_checks['front'].isChecked() and not item.adjustment_checks['back'].isChecked()
    assert item.root_edit.text() == str(tmp_path / 'main')  # 数据管理器当前目录
    item.close()


def test_periods_with_different_ranges_become_separate_plans_with_one_benchmark(dialog):
    from PyQt5.QtCore import QDate
    dialog.period_widgets['1d'][1].setDate(QDate(2026, 1, 5))
    dialog.period_widgets['1d'][2].setDate(QDate(2026, 9, 23))
    for period in ('1m', '5m'):
        dialog.period_widgets[period][1].setDate(QDate(2026, 9, 21))
        dialog.period_widgets[period][2].setDate(QDate(2026, 9, 23))
    plans = dialog.build_plans()
    assert [p[0]['periods'] for p in plans] == [['1d'], ['1m', '5m']]
    assert [p[0]['skip_benchmark'] for p in plans] == [False, True]
    assert plans[0][0]['start'] == '20260105' and plans[1][0]['start'] == '20260921'


def test_ui_requires_at_least_one_period_and_passes_adjustments(dialog):
    dialog.adjustment_checks['front'].setChecked(False)
    assert dialog.build_options()['adjustments'] == ['none']
    dialog.adjustment_checks['front'].setChecked(True)
    assert dialog.build_options()['adjustments'] == ['none', 'front']
    for check in dialog.period_checks.values():
        check.setChecked(False)
    with pytest.raises(TdxError, match='INVALID_REQUEST'):
        dialog.build_options()


def test_unsupported_codes_are_listed_not_fatal(dialog):
    dialog.manual_edit.setPlainText('000001.SZ\n920002.BJ\n113050.SH')
    plans = dialog.build_plans()
    assert plans[0][0]['stocks'] == ['000001.SZ']
    assert [c for c, _, _ in dialog._unsupported] == ['920002.BJ', '113050.SH']
    supported, unsupported = split_supported(['000300.SH'], ['1m'])
    assert not supported and unsupported


def test_gui_runs_shared_service_progress_results_and_failures(dialog, monkeypatch):
    from duckdb_storage import tdx_service
    seen = []

    def fake(options, emit, cancelled, progress=None):
        seen.append(options)
        emit('test progress')
        tasks = [dict(stock='000001.SZ', period='1d', status='completed', written=3, unchanged=0,
                      start='20260921', end='20260923'),
                 dict(stock='688981.SH', period='1m', status='skipped', code='NO_DATA'),
                 dict(stock='510300.SH', period='5m', status='failed', code='TDX_CALL_TIMEOUT', error='x')]
        for i, task in enumerate(tasks):
            progress(dict(index=i, total=3, stock=task['stock'], period=task['period'], phase='start', task=None))
            progress(dict(index=i + 1, total=3, stock=task['stock'], period=task['period'], phase='done', task=task))
        return dict(ok=False, status='partial_failure', written=3, unchanged=0, skipped=1, failed=1,
                    tasks=tasks, manifest=str(dialog.root_edit.text()) + '/tdx_imports/x/manifest.json')
    monkeypatch.setattr(tdx_service, 'download', fake)
    from PyQt5.QtCore import QDate
    for _, start, end in dialog.period_widgets.values():  # 同一区间 → 一次服务调用
        start.setDate(QDate(2026, 9, 21))
        end.setDate(QDate(2026, 9, 23))
    dialog.manual_edit.setPlainText('000001.SZ\n920002.BJ')
    QTest.mouseClick(dialog.start_btn, Qt.LeftButton)
    until(lambda: dialog.last_result is not None and not dialog.is_import_running())
    assert len(seen) == 1 and seen[0]['data_root'] == dialog.root_edit.text()
    assert dialog.start_btn.isEnabled()
    assert '写入/补齐 3' in dialog.status_label.text()
    assert 'test progress' in dialog.log_edit.toPlainText()
    statuses = [dialog.results.item(r, 1).text() for r in range(dialog.results.rowCount())]
    assert statuses == ['不支持', '完成', '空返回', '失败']
    assert '盘后数据下载' in dialog.results.item(2, 5).text()
    assert '无响应' in dialog.results.item(3, 5).text()
    assert dialog.failed_items()[0][:2] == ('510300.SH', '5m')
    assert dialog.retry_btn.isVisibleTo(dialog) and dialog.copy_failed_btn.isVisibleTo(dialog)
    dialog.only_problem_check.setChecked(True)
    assert dialog.results.isRowHidden(1) and not dialog.results.isRowHidden(3)
    assert dialog.progress_bar.value() == dialog.progress_bar.maximum() == 4  # 3 个周期 + 基准


def test_client_not_running_is_reported_before_download(dialog, monkeypatch):
    from duckdb_storage import tdx_service

    def not_running(root):
        raise TdxError('TDX_CLIENT_NOT_RUNNING', 'x')
    monkeypatch.setattr('duckdb_storage.tdx_common.client_preflight', not_running)
    called = []
    monkeypatch.setattr(tdx_service, 'download', lambda *a, **k: called.append(1))
    QTest.mouseClick(dialog.start_btn, Qt.LeftButton)
    until(lambda: dialog.last_result is not None and not dialog.is_import_running())
    assert not called
    assert '客户端未启动' in dialog.status_label.text()
    assert '客户端未启动' in dialog.client_state_label.text()


def test_probe_reports_sdk_incompatible(dialog, monkeypatch):
    def incompatible(root):
        raise TdxError('TDX_SDK_UNSUPPORTED', 'tqcenter 2.0.0')
    monkeypatch.setattr('duckdb_storage.tdx_common.client_preflight', incompatible)
    QTest.mouseClick(dialog.test_btn, Qt.LeftButton)
    until(lambda: dialog.last_result is not None and not dialog.is_import_running())
    assert 'SDK 版本不在支持范围' in dialog.client_state_label.text()


def test_close_requests_cooperative_cancel_before_destroy(dialog, monkeypatch):
    from duckdb_storage import tdx_service

    def fake(options, emit, cancelled, progress=None):
        while not cancelled():
            time.sleep(.01)
        return dict(ok=False, status='cancelled')
    monkeypatch.setattr(tdx_service, 'download', fake)
    destroyed = []
    dialog.destroyed.connect(lambda: destroyed.append(True))
    from PyQt5.QtWidgets import QMessageBox
    asked = []
    # 2026-12-09 第六轮：运行中点 × 先确认（与 BaoStock / 统一下载一致），这里答“是”
    monkeypatch.setattr(QMessageBox, 'question', staticmethod(lambda *a, **k: (asked.append(a[1]), QMessageBox.Yes)[1]))
    QTest.mouseClick(dialog.start_btn, Qt.LeftButton)
    dialog.close()
    assert asked == ['确认关闭']
    assert not destroyed
    until(lambda: bool(destroyed))


def test_preferences_remember_selection_but_not_directories(tmp_path, tmp_settings, monkeypatch):
    import kh_settings
    monkeypatch.setattr('duckdb_storage.tdx_common.detect_running_tdx_client_dir', lambda: '')
    old = prefs(tmp_path)
    old.setValue('client_path', str(tmp_path / 'stale'))  # 窗口偏好里不再保存目录
    old.setValue('data_root', str(tmp_path / 'isolated'))
    old.sync()
    first = TdxImportDialog(str(tmp_path / 'main'), preferences=prefs(tmp_path))
    assert first.client_edit.text() == ''
    # 窗口里填写的客户端目录保存到软件设置
    first.client_edit.setText(str(tmp_path / 'client'))
    assert first.root_edit.text() == str(tmp_path / 'main')
    first.preset_radio.setChecked(True)
    first.preset_checks['hs300'].setChecked(True)
    first._save_preferences()
    first.close()
    assert kh_settings.get('tdx_client_path') == str(tmp_path / 'client')
    saved = prefs(tmp_path)
    assert saved.value('client_path') is None and saved.value('data_root') is None
    second = TdxImportDialog(str(tmp_path / 'other'), preferences=prefs(tmp_path))
    assert second.root_edit.text() == str(tmp_path / 'other')
    assert second.preset_radio.isChecked() and second.preset_checks['hs300'].isChecked()
    second.close()


def test_resume_detects_unfinished_manifest_and_restarts_same_task(dialog, tmp_path, monkeypatch):
    root = tmp_path / 'isolated'
    task = root / 'tdx_imports' / 'abc123'
    task.mkdir(parents=True)
    options = dict(stocks=['000001.SZ'], periods=['1d'], adjustments=['none'], start='20260921', end='20260923',
                   client_path=str(tmp_path / 'client'), data_root=str(root), mode='client', refresh='auto',
                   timeout=90, workers=1, empty_data_policy='skip', skip_benchmark=True, force=False)
    (task / 'manifest.json').write_text(json.dumps(dict(source='tdx', schema_version=1, status='cancelled',
                                                        options=options, tasks=[])), encoding='utf-8')
    assert latest_unfinished_manifest(str(root))[0].endswith('manifest.json')
    dialog._check_resume()
    assert dialog.resume_row.isVisibleTo(dialog)
    from duckdb_storage import tdx_service
    seen = []
    monkeypatch.setattr(tdx_service, 'download',
                        lambda options, emit, cancelled, progress=None: seen.append(options) or
                        dict(ok=True, status='completed', written=0, unchanged=3, skipped=0, failed=0, tasks=[]))
    QTest.mouseClick(dialog.resume_btn, Qt.LeftButton)
    until(lambda: dialog.last_result is not None and not dialog.is_import_running())
    assert seen[0]['stocks'] == ['000001.SZ'] and seen[0]['start'] == '20260921'


def test_stop_keeps_unstarted_period_groups_and_resume_runs_them(dialog, tmp_path, monkeypatch):
    """日线和分钟日期不同会拆成两组；第一组中途停止后，恢复必须把第二组也跑完。"""
    from duckdb_storage import tdx_service
    from duckdb_storage.tdx_dialog import load_pending_plans
    from PyQt5.QtCore import QDate
    dialog.period_widgets['1d'][1].setDate(QDate(2026, 1, 5))
    dialog.period_widgets['1d'][2].setDate(QDate(2026, 9, 23))
    for period in ('1m', '5m'):
        dialog.period_widgets[period][1].setDate(QDate(2026, 9, 21))
        dialog.period_widgets[period][2].setDate(QDate(2026, 9, 23))
    plans = dialog.build_plans()
    assert len(plans) >= 2
    seen = []

    def first_run(options, emit, cancelled, progress=None):
        seen.append(options['periods'])
        dialog.thread.cancel_event.set()  # 模拟第一组进行中点了停止
        return dict(ok=False, status='cancelled', written=0, unchanged=0, skipped=0, failed=0, tasks=[])

    monkeypatch.setattr(tdx_service, 'download', first_run)
    dialog.start()
    until(lambda: dialog.last_result is not None and not dialog.is_import_running())
    assert len(seen) == 1
    root = str(tmp_path / 'isolated')
    pending = load_pending_plans(root)
    assert [o['periods'] for o, _ in pending] == [o['periods'] for o, _ in plans[1:]]
    dialog._check_resume()
    assert dialog.resume_row.isVisibleTo(dialog) and '尚未开始' in dialog.resume_label.text()

    resumed = []
    monkeypatch.setattr(tdx_service, 'download', lambda options, emit, cancelled, progress=None: resumed.append(
        options['periods']) or dict(ok=True, status='completed', written=1, unchanged=0, skipped=0, failed=0, tasks=[]))
    dialog.last_result = None
    QTest.mouseClick(dialog.resume_btn, Qt.LeftButton)
    until(lambda: dialog.last_result is not None and not dialog.is_import_running())
    assert resumed == [o['periods'] for o, _ in plans[1:]]
    assert load_pending_plans(root) == []


def test_enter_does_not_trigger_browse_buttons(dialog):
    """在输入框按回车不能弹出“浏览…”选目录（按钮默认 autoDefault）。"""
    from PyQt5.QtWidgets import QPushButton
    assert not any(b.autoDefault() or b.isDefault() for b in dialog.findChildren(QPushButton))


def test_retry_failed_does_not_rerun_benchmark(dialog):
    dialog._add_row('600000.SH', '1d', 'failed', '', '', '', 'x')
    dialog.results.item(0, 0).setData(Qt.UserRole, dict(stock='600000.SH', period='1d', status='failed'))
    plans = []
    dialog.start = lambda plans=None, **k: captured.extend(plans)
    captured = plans
    dialog.retry_failed()
    assert plans and all(o['skip_benchmark'] for o, _ in plans)
    assert plans[0][0]['stocks'] == ['600000.SH']


def test_resume_label_and_lock_error_are_chinese():
    from duckdb_storage.tdx_dialog import STATUS_TEXT
    from duckdb_storage.tdx_common import friendly_error
    assert STATUS_TEXT['partial_failure'] == '部分失败'
    text = friendly_error('TDX_IMPORT_FAILED', 'IOException: IO Error: Cannot open file "i:/x/sh/600000.db": '
                          'File is already open in python.exe (PID 1)')
    assert '被其他程序占用' in text and '600000.db' in text


def test_preferences_remember_periods_dates_and_adjustments_not_force(tmp_path, tmp_settings):
    from PyQt5.QtCore import QDate
    first = TdxImportDialog(str(tmp_path / 'main'), preferences=prefs(tmp_path))
    first.period_widgets['5m'][0].setChecked(True)
    first.period_widgets['1d'][1].setDate(QDate(2020, 1, 2))
    first.adjustment_checks['back'].setChecked(True)
    first.adjustment_checks['front'].setChecked(False)  # 取消默认勾选也要记住
    first.benchmark_check.setChecked(False)
    first.force_check.setChecked(True)
    end_before = first.period_widgets['1d'][2].date()
    first._save_preferences()
    first.close()
    second = TdxImportDialog(str(tmp_path / 'main'), preferences=prefs(tmp_path))
    assert second.period_widgets['5m'][0].isChecked() and second.period_widgets['1d'][0].isChecked()
    assert second.period_widgets['1d'][1].date() == QDate(2020, 1, 2)
    assert second.period_widgets['1d'][2].date() == end_before  # 结束日期不记忆
    assert second.adjustment_checks['back'].isChecked() and not second.adjustment_checks['front'].isChecked()
    assert not second.benchmark_check.isChecked()
    assert not second.force_check.isChecked()  # 强制覆写不记忆
    second.close()


def test_workers_spin_reaches_import_options_and_is_remembered(dialog, tmp_path):
    """3.4.1.16：并发进程数（默认 4）传入导入参数，并在下次打开时沿用。"""
    from duckdb_storage.tdx_common import DEFAULT_WORKERS
    assert dialog.workers_spin.value() == DEFAULT_WORKERS
    dialog.workers_spin.setValue(3)
    assert all(options['workers'] == 3 for options, _ in dialog.build_plans())
    dialog._save_preferences()
    reopened = TdxImportDialog(str(tmp_path / 'isolated'), preferences=prefs(tmp_path))
    assert reopened.workers_spin.value() == 3


def test_client_only_ui_has_no_key_mode_or_tick(dialog):
    """开源版只有通达信客户端模式：没有取数模式下拉框、后台 Key 提醒和 Tick 周期。"""
    assert dialog.build_options()['mode'] == 'client'
    assert not hasattr(dialog, 'mode_combo') and not hasattr(dialog, 'key_hint_widget')
    assert set(dialog.period_widgets) == {'1d', '1m', '5m'}
    assert 'tdx客户端' in dialog.windowTitle()


def test_client_dir_is_detected_from_running_client(tmp_path, tmp_settings, monkeypatch):
    monkeypatch.setattr('duckdb_storage.tdx_common.detect_running_tdx_client_dir', lambda: str(tmp_path / 'tdx'))
    item = TdxImportDialog(str(tmp_path / 'isolated'), preferences=prefs(tmp_path))
    try:
        assert item.client_edit.text() == str(tmp_path / 'tdx')
        assert '自动识别' in item.client_state_label.text()
    finally:
        item.close()
