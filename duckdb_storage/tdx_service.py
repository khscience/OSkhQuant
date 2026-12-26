"""通达信本地客户端（TQ 接口）历史行情导入：逐页事务写入并留收据。

开源版只保留客户端模式；后台 Key、Tick、下载记录（续传登记）都不移植。
"""
from __future__ import annotations
from pathlib import Path
import threading
import time
import traceback

import pandas as pd
import uuid

from .tdx_client import TdxClient
from .tdx_common import (DEFAULT_WORKERS, friendly_error, is_index, MAX_WORKERS, PERIODS, TdxError, atomic_json, exclusive_lock, parse_date, source_volume_unit,
                         validate_mode, validate_symbol, validate_storage_paths, validate_owned_path,
                         validate_summary_path)
from .tdx_importer import fetch_pages
from .tdx_storage import commit_page

def _close_clients_parallel(clients, emit, closed_ids=None):
    """并行关闭多个常驻 worker 客户端（避免 N × 1.7s 串行 tq.close 等待）。"""
    seen = closed_ids if closed_ids is not None else set()
    targets = []
    for c in clients or ():
        cid = id(c)
        if cid in seen:
            continue
        close_fn = getattr(c, "close", None)
        if callable(close_fn):
            seen.add(cid)
            targets.append(c)
    if not targets:
        return
    if len(targets) == 1:
        try:
            targets[0].close()
        except Exception as exc:
            emit(f"tdx取数进程退出时出错（不影响已提交数据）：{exc}")
        return
    errors = []
    err_lock = threading.Lock()

    def _one(c):
        try:
            c.close()
        except Exception as exc:
            with err_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_one, args=(c,), name=f"tdx-close-{i}", daemon=True)
               for i, c in enumerate(targets)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    for exc in errors:
        emit(f"tdx取数进程退出时出错（不影响已提交数据）：{exc}")


def _unit_date_range(stock, period, options):
    unit_ranges = options.get("unit_ranges")
    if isinstance(unit_ranges, dict):
        pair = unit_ranges.get((stock, period))
        if pair and len(pair) == 2:
            return pair[0], pair[1]
    return options["start"], options["end"]


TRANSPORTS = {"client": "tqcenter"}


def make_client(options, work_dir):
    validate_mode(options.get("mode", "client"))
    return TdxClient(options["client_path"], work_dir, timeout=options.get("timeout", 90))


def client_identity(options):
    """锁与任务记录用的取数端身份：客户端安装目录。"""
    return str(Path(options["client_path"]).resolve())


def validate_options(options):
    mode = validate_mode(options.get("mode", "client"))
    stocks = list(dict.fromkeys(validate_symbol(s) for s in options["stocks"]))
    periods = list(dict.fromkeys(options["periods"]))
    if "tick" in periods:
        raise TdxError("INVALID_REQUEST", "通达信客户端没有历史分笔，开源版不支持导入 Tick")
    if not stocks or not periods or any(p not in PERIODS for p in periods):
        raise TdxError("INVALID_REQUEST", "需要有效证券及 1d/1m/5m 周期")
    for stock in stocks:
        for period in periods:
            source_volume_unit(stock, period)
    start, end = parse_date(options["start"]), parse_date(options["end"])
    if start > end:
        raise TdxError("INVALID_RANGE", "开始日期晚于有效结束日期")
    adjustments = list(dict.fromkeys(options.get("adjustments", ["none"])))
    if not adjustments or set(adjustments) - {"none", "front", "back"}:
        raise TdxError("UNSUPPORTED_ADJUSTMENT", "tdx仅支持 none/front/back，不提供比例复权")
    if any(s.endswith(".BJ") for s in stocks):
        raise TdxError("TDX_UNSUPPORTED_SYMBOL", "通达信客户端模式暂不支持北交所证券")
    # 指数只存原始日线：勾了复权也只写原始价（run_unit 里跳过复权），不让整批失败
    target_stocks = stocks + ([] if options.get("skip_benchmark") else ["000300.SH"])
    root = validate_storage_paths(options.get("data_root"), target_stocks)
    summary = options.get("summary_json")
    if options.get("summary_json"):
        summary = str(validate_summary_path(options["summary_json"]))
    if options.get("refresh", "auto") not in {"auto", "local", "always"}:
        raise TdxError("INVALID_REQUEST", "tdx-refresh 必须为 auto/local/always")
    if options.get("empty_data_policy", "skip") not in {"skip", "fail"}:
        raise TdxError("INVALID_REQUEST", "empty-data-policy 必须为 skip/fail")
    if not 1 <= float(options.get("timeout", 90)) <= 660:
        raise TdxError("INVALID_REQUEST", "tdx-timeout 须为 1–660 秒")
    if int(options.get("workers", 1)) < 1:
        raise TdxError("INVALID_REQUEST", "workers 须为正整数")
    raw_unit_ranges = options.get("unit_ranges")
    norm_unit_ranges = None
    if raw_unit_ranges:
        if not isinstance(raw_unit_ranges, dict):
            raise TdxError("INVALID_REQUEST", "unit_ranges 须为 {(证券, 周期): (开始日, 结束日)} 映射")
        norm_unit_ranges = {}
        for key, pair in raw_unit_ranges.items():
            if not (isinstance(key, (tuple, list)) and len(key) == 2 and isinstance(pair, (tuple, list)) and len(pair) == 2):
                raise TdxError("INVALID_REQUEST", "unit_ranges 条目格式无效")
            u_stock = validate_symbol(key[0])
            u_period = str(key[1]).strip().lower()
            if u_period not in PERIODS:
                raise TdxError("INVALID_REQUEST", f"unit_ranges 含无效周期：{u_period}")
            us_dt, ue_dt = parse_date(pair[0]), parse_date(pair[1])
            if us_dt > ue_dt:
                raise TdxError("INVALID_RANGE", f"{u_stock}/{u_period} 开始日期晚于结束日期")
            norm_unit_ranges[(u_stock, u_period)] = (us_dt.strftime("%Y%m%d"), ue_dt.strftime("%Y%m%d"))
    out = dict(options, mode=mode, stocks=stocks, periods=periods, adjustments=adjustments,
               data_root=str(root), summary_json=summary)
    if norm_unit_ranges is not None:
        out["unit_ranges"] = norm_unit_ranges
    return out


SAVE_INTERVAL = 5.0  # 秒：过程中任务记录的最短写入间隔（收尾必写）


def download(options, *, emit=print, client_factory=None, writer=commit_page, cancelled=None, progress=None):
    """K 线导入入口（1d/1m/5m）。"""
    return _download_kline(options, emit=emit, client_factory=client_factory, writer=writer,
                           cancelled=cancelled, progress=progress)


def _download_kline(options, *, emit=print, client_factory=None, writer=commit_page, cancelled=None, progress=None):
    """progress（可选）：每个“证券×周期”开始与结束时回调 dict(index, total, stock, period, phase, task)。"""
    options = validate_options(options)
    root = Path(options["data_root"])
    task_id = uuid.uuid4().hex
    work = root / "tdx_imports" / task_id
    # SDK/platform checks precede creation of the target data directory.
    if client_factory is None:
        client = make_client(options, work / "responses")
    else:
        client = client_factory(options.get("client_path"), work / "responses", timeout=options.get("timeout", 90))
    client.cancelled = cancelled
    all_clients = [client]
    workers_requested = int(options.get("workers", 1) or 1)
    persisted_options = {k: v for k, v in options.items() if k not in ("unit_ranges", "trade_days")}
    if options.get("unit_ranges"):
        persisted_options["unit_ranges_count"] = len(options["unit_ranges"])
    result = {"schema_version": 1, "source": "tdx", "transport": TRANSPORTS[options["mode"]], "task_id": task_id,
              "options": persisted_options, "environment": client.environment, "tasks": [], "status": "running",
              "written": 0, "unchanged": 0, "skipped": 0, "failed": 0, "ok": False,
              "workers_effective": 1, "workers_requested": workers_requested,
              "coverage": "returned_bars_only", "manifest": str(work / "manifest.json")}
    metadata_pairs = set()
    began = time.monotonic()
    shared_trade_days = set(options["trade_days"]) if options.get("trade_days") else None
    closed_client_ids = set()
    last_save = [0.0]

    def save(final=False):
        # 过程中的任务记录只做原子替换（续跑以库内收据为准，丢最后一次记录不会重复写）；收尾时落盘同步。
        # 2026-12-01 全市场实测：记录里有每只证券的明细，5000 只时约 5MB，原来每只写一次（且在共享锁内），
        # 越跑越慢、并发也没用，还偶发 WinError 5。过程中最多每 SAVE_INTERVAL 秒写一次，收尾照旧完整落盘；
        # 中途被强杀最多重做这几秒内的证券（库内已有一致，不会重复写）。
        import time as _time
        now = _time.monotonic()
        if not final and last_save[0] and now - last_save[0] < SAVE_INTERVAL:
            return
        last_save[0] = now
        try:
            validate_owned_path(root, work / "manifest.json")
            atomic_json(work / "manifest.json", result, durable=final)
            if options.get("summary_json"):
                path = validate_summary_path(options["summary_json"])
                atomic_json(path, result, durable=final)
        except Exception as exc:
            raise TdxError("TDX_JOURNAL_FAILED", f"任务记录写入失败：{exc}；已提交行情以库内收据为准") from exc

    def journal_failed(exc):
        if "journal_error" not in result:
            result["failed"] += 1
        result["journal_error"] = str(exc)
        result["ok"] = False
        if result["status"] != "cancelled":
            result["status"] = "partial_failure"
        emit(str(exc))

    with exclusive_lock("tdx-target:" + str(root)), exclusive_lock("tdx-client:" + client_identity(options)):
        save()
        tasks = [(s, p, False) for s in options["stocks"] for p in options["periods"]]
        if not options.get("skip_benchmark") and ("000300.SH", "1d", False) not in tasks:
            tasks.append(("000300.SH", "1d", True))
        # 续跑：上次已完整完成的“证券×周期”不再重新取数（3.4.1.17；以前续跑会从第一只重新取一遍）
        resume_done = {tuple(x) for x in options.get("resume_done") or []}
        if resume_done:
            before = len(tasks)
            tasks = [t for t in tasks if (t[0], t[1]) not in resume_done]
            result["resumed_skipped"] = before - len(tasks)
            emit(f"续跑：跳过上次已完成的 {before - len(tasks)} 项，剩余 {len(tasks)} 项")
        result["total_tasks"] = len(tasks)
        task = None

        def report(index, stock, period, phase, item=None, **extra):
            if progress is not None:
                try:
                    progress(dict(index=index, total=len(tasks), stock=stock, period=period, phase=phase,
                                  task=dict(item) if item else None, **extra))
                except Exception:
                    pass  # 界面回调失败不影响下载与事务

        seen_data = set()  # 已返回过数据的（证券, 周期）：只对第一段有数据的页提示“返回晚于请求开始”
        # 批量刷新客户端缓存：逐只 refresh_kline 每次 0.1–0.4 秒，50 只一批约 0.3 秒。
        # 只对真实客户端（类上有 refresh 方法）启用；批量失败就退回原来的逐只刷新。
        want_refresh = options.get("refresh", "auto") != "local"
        batch_refresh = want_refresh and callable(getattr(type(client), "refresh", None))
        refreshed = set()
        # 共享状态（result/任务记录/进度/刷新集合）一律在 state 锁内改；取数与写库在锁外。
        state = threading.RLock()
        stop = threading.Event()
        finished = [0]
        fatal = []  # 线程里的 TDX_JOURNAL_FAILED / 其他必须中止整个任务的异常
        current = {}  # 线程 → 正在处理的 task 记录（停止时标记 cancelled）

        refresh_lock = threading.Lock()

        def ensure_refreshed(index, period, use_client):
            nonlocal batch_refresh
            # 刷新可能很慢（最长 refresh_timeout），用单独的锁串行，不挡其他线程记账。
            with refresh_lock:
                with state:
                    if not batch_refresh or (tasks[index][0], period) in refreshed:
                        return
                    batch = []
                    for code, task_period, _ in tasks[index:]:
                        if task_period == period and (code, period) not in refreshed and code not in batch:
                            batch.append(code)
                        if len(batch) >= 50:
                            break
                try:
                    use_client.refresh(batch, period)
                    with state:
                        refreshed.update((code, period) for code in batch)
                except TdxError as exc:
                    if exc.code == "TDX_CALL_TIMEOUT":
                        raise
                    with state:
                        batch_refresh = False
                    emit(f"批量刷新客户端缓存未成功，改为逐只刷新：{exc}")

        def run_unit(index, stock, period, benchmark, use_client):
            """处理一个“证券×周期”；返回 False 表示客户端已隔离，应停止派发新任务。"""
            task = None
            with state:
                report(finished[0], stock, period, "start")
            if (cancelled and cancelled()) or stop.is_set():
                raise KeyboardInterrupt
            requested_adj = [] if benchmark or is_index(stock) else [a for a in options["adjustments"] if a != "none"]
            u_start, u_end = _unit_date_range(stock, period, options)
            unit_base_options = (
                options
                if (u_start == options["start"] and u_end == options["end"])
                else dict(options, start=u_start, end=u_end)
            )
            emit(f"tdx {stock}/{period}：准备读取 {unit_base_options['start']}–{unit_base_options['end']}")
            own_tasks = []
            keep_going = True
            try:
                adjustments = list(requested_adj)
                if not benchmark and not is_index(stock):
                    from .tdx_adjustment import stored_adjustments
                    kept = [a for a in stored_adjustments(root, stock, period) if a not in adjustments]
                    if kept:
                        names = "、".join({"front": "前复权", "back": "后复权"}[a] for a in kept)
                        emit(f"{stock}/{period}：目标已存有{names}，本次一并更新（避免旧复权被清空或新行缺复权）")
                        adjustments = [a for a in ("front", "back") if a in adjustments or a in kept]
                ensure_refreshed(index, period, use_client)
                with state:
                    refresh_here = want_refresh and (stock, period) not in refreshed
                if adjustments:
                    from .tdx_adjustment import fetch_adjusted_unit
                    unit_options = unit_base_options if refresh_here else dict(unit_base_options, refresh="local")
                    pages = fetch_adjusted_unit(use_client, root, stock, period, unit_options, adjustments)
                else:
                    fetch_start = unit_base_options["start"]
                    pages = fetch_pages(use_client, stock, period, fetch_start, unit_base_options["end"],
                                        refresh=refresh_here)
                for frame, details in pages:
                    if (cancelled and cancelled()) or stop.is_set():
                        raise KeyboardInterrupt
                    task = {"stock": stock, "period": period, "benchmark": benchmark,
                            "start": details["start"], "end": details["end"], "returned": len(frame),
                            "evidence_dir": details.get("evidence_dir"), "status": "pending"}
                    current[threading.get_ident()] = task
                    # 只报告本次实际保存范围内的根；复权上下文从 1990 年取，范围外的不入库。
                    saved = {t.isoformat() for t in frame.time} if not frame.empty else set()
                    outliers = [t for t in frame.attrs.get("tdx_unit_outliers", []) if t in saved]
                    if outliers:
                        task["unit_outliers"] = outliers
                        emit(f"{stock}/{period}：{len(outliers)} 根源数据量额与价格量级不符（按源值保存，"
                             f"请核查）：{', '.join(outliers[:3])}{' 等' if len(outliers) > 3 else ''}")
                    if details.get("adjustment_context"):
                        task["adjustment_context"] = details["adjustment_context"]
                        task["evidence"] = details.get("evidence")
                    with state:
                        result["tasks"].append(task)
                    own_tasks.append(task)
                    if frame.empty:
                        with state:
                            task.update(status="skipped" if options.get("empty_data_policy", "skip") == "skip" else "failed",
                                        code="NO_DATA", coverage="unknown_partial")
                            result["skipped" if task["status"] == "skipped" else "failed"] += 1
                            save()
                        emit(f"{stock}/{period}：返回 0 条，{task['status']}，不重试")
                        continue
                    validate_storage_paths(root, [stock])
                    written = writer(root, stock, period, frame, details, force=options.get("force", False))
                    with state:
                        task.update(status="completed", **written)
                        first_day = frame.time.min().normalize()
                        first_page_with_data = (stock, period) not in seen_data
                        seen_data.add((stock, period))
                    if (period == "1d" and not benchmark and first_page_with_data and details.get("start")
                            and first_day > pd.Timestamp(details["start"]) + pd.Timedelta(days=30)):
                        # 通达信只返回客户端本地已有的日线（实测 159915 本地只有 2021-08 起）
                        task["coverage_note"] = (f"返回最早 {first_day:%Y-%m-%d}，晚于请求开始 {details['start']}："
                                                 "可能上市较晚，或tdx客户端本地日线不全（可在客户端“盘后数据下载”补日线）")
                        emit(f"{stock}/{period}：{task['coverage_note']}")
                    with state:
                        result["written"] += written["written"]
                        result["unchanged"] += written["unchanged"]
                        metadata_pairs.add((stock, period))
                        save()
                    extended = int((details.get("adjustment_context") or {}).get("existing_rows_from_daily_ratio") or 0)
                    note = f"（另有本次未取的已有 {extended} 根按日线复权比例更新复权价）" if extended else ""
                    context = details.get("adjustment_context") or {}
                    if context.get("method") == "incremental_no_exdiv":
                        note += "（区间内无除权，复权按库里已有比例续算）"
                    elif context.get("full_history_reason"):
                        note += f"（{context['full_history_reason']}，复权按日线全历史重算）"
                    emit(f"{stock}/{period}：返回 {len(frame) - extended}{note}，写入/补齐 {written['written']}，"
                         f"已有一致 {written['unchanged']}")
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                if getattr(exc, "code", None) == "TDX_JOURNAL_FAILED":
                    raise  # Keep completed page facts; stop before another RPC.
                code = getattr(exc, "code", "TDX_IMPORT_FAILED")
                message = f"{type(exc).__name__}: {exc}"
                with state:
                    result["failed"] += 1
                    if task is None or task["status"] != "pending":
                        task = {"stock": stock, "period": period, "benchmark": benchmark}
                        result["tasks"].append(task)
                        own_tasks.append(task)
                    task.update(status="failed", code=code, error=message)
                    validate_owned_path(root, work / "errors.log")
                    try:
                        with (work / "errors.log").open("a", encoding="utf-8") as log:
                            log.write(f"{stock}/{period}\n{traceback.format_exc()}\n")
                    except OSError as log_error:
                        result["diagnostic_error"] = str(log_error)
                    save()
                # 2026-12-09 第六轮：日志与结果表一样用友好说明，不显示“TdxError: TDX_XXX: ”技术前缀
                emit(f"{stock}/{period}：{friendly_error(code, message)}")
                if use_client.quarantined:
                    keep_going = False
            # 停止（KeyboardInterrupt）时不清，外层据此把未提交的页标记 cancelled
            current.pop(threading.get_ident(), None)
            with state:
                finished[0] += 1
                done_items = own_tasks or [None]
                for item in done_items:
                    report(finished[0], stock, period, "done", item)
            return keep_going

        def run_units(units, use_client):
            for index, stock, period, benchmark in units:
                if stop.is_set() or fatal:
                    return
                if not run_unit(index, stock, period, benchmark, use_client):
                    stop.set()
                    return

        indexed = [(i, s, p, b) for i, (s, p, b) in enumerate(tasks)]
        workers = max(1, min(workers_requested, MAX_WORKERS, len({s for s, _, _ in tasks}) or 1))
        if client_factory is not None and workers > 1 and not getattr(client_factory, "supports_parallel", False):
            workers = 1  # 测试替身/外部客户端默认串行
        result["workers_effective"] = workers
        try:
            if workers == 1:
                run_units(indexed, client)
            else:
                # 同一证券的全部周期由同一线程按序处理，不会有两个线程同时写一只证券的库。
                groups = {}
                for unit in indexed:
                    groups.setdefault(unit[1], []).append(unit)
                pending = list(groups.values())
                pending_lock = threading.Lock()
                extra_clients = []

                def thread_main(own_client):
                    try:
                        while not stop.is_set() and not fatal:
                            with pending_lock:
                                if not pending:
                                    return
                                units = pending.pop(0)
                            run_units(units, own_client)
                    except KeyboardInterrupt:
                        stop.set()
                        fatal.append(KeyboardInterrupt())
                    except BaseException as exc:  # 交给主线程按原逻辑处理
                        stop.set()
                        fatal.append(exc)

                thread_clients = [client]
                for n in range(1, workers):
                    extra = (make_client(options, work / "responses" / f"w{n}") if client_factory is None else
                             client_factory(options.get("client_path"), work / "responses" / f"w{n}",
                                            timeout=options.get("timeout", 90)))
                    extra.cancelled = cancelled
                    extra_clients.append(extra)
                    all_clients.append(extra)
                    thread_clients.append(extra)
                emit(f"tdx并发取数：{workers} 个取数进程")
                threads = [threading.Thread(target=thread_main, args=(c,), name=f"tdx-import-{i}", daemon=True)
                           for i, c in enumerate(thread_clients)]
                try:
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        while thread.is_alive():
                            thread.join(0.2)
                finally:
                    if any(c.quarantined for c in thread_clients):
                        client.quarantined = True
                    _close_clients_parallel(thread_clients, emit, closed_client_ids)
                    for running in list(current.values()):
                        if running.get("status") == "pending":
                            running["status"] = "cancelled"
                if fatal:
                    raise fatal[0]
        except KeyboardInterrupt:
            result["status"] = "cancelled"
            for running in list(current.values()):
                if running.get("status") == "pending":
                    running["status"] = "cancelled"
        except TdxError as exc:
            if exc.code != "TDX_JOURNAL_FAILED":
                raise
            journal_failed(exc)
        finally:
            # 常驻 worker 在本任务结束时并行退出（停止/超时时已被结束）；之后再整理元数据
            _close_clients_parallel(all_clients, emit, closed_client_ids)
            if metadata_pairs and not options.get("skip_metadata_update"):
                from .manager import DuckDBManager
                try:
                    validate_storage_paths(root)
                    manager = DuckDBManager(data_root=str(root), defer_metadata_init=True)
                    try:
                        manager.batch_update_metadata(sorted(metadata_pairs))
                    finally:
                        manager.close_all()
                    result["metadata"] = "updated"
                except Exception as exc:
                    result["failed"] += 1
                    result["metadata"] = {"status": "pending", "error": str(exc)}
                    emit(f"行情已提交，metadata 收尾失败：{exc}；重跑同命令可回读并修复元数据")
            elif metadata_pairs:
                result["metadata"] = "deferred"
            if result["status"] != "cancelled":
                result["status"] = "partial_failure" if result["failed"] else ("completed_with_skips" if result["skipped"] else "completed")
                result["ok"] = result["failed"] == 0
            result["elapsed_s"] = round(time.monotonic() - began, 3)
            try:
                save(final=True)
            except TdxError as exc:
                journal_failed(exc)
                # The optional external report may be unavailable while the
                # task journal is still writable. Preserve the final facts there.
                try:
                    validate_owned_path(root, work / "manifest.json")
                    atomic_json(work / "manifest.json", result)
                except Exception:
                    pass  # Caller still gets the failure and committed counts.
    return result


def completed_units(manifest):
    """任务记录里已完整完成的（证券, 周期）：至少一页，且各页都是 completed/skipped。"""
    units = {}
    for task in manifest.get("tasks") or []:
        key = (task.get("stock"), task.get("period"))
        if None in key:
            continue
        units.setdefault(key, []).append(task.get("status"))
    return {key for key, states in units.items() if states and all(s in ("completed", "skipped") for s in states)}


def last_closed_day(now=None):
    """最近一个已收盘日：16:00 前不含当天。"""
    from datetime import timedelta
    from khTz import cn_now

    now = now or cn_now()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=1) if now.hour < 16 else day


def build_options(*, stocks, periods, adjustments, client_path, data_root, start=None, end=None,
                  skip_benchmark=False, refresh="auto", force=False, full_adjustment=False,
                  workers=DEFAULT_WORKERS, timeout=90):
    """导入窗口组装下载参数（对应 V3 命令行 kh data download --source tdx 的同名参数）。

    结束日期不晚于最近已收盘日；没给开始日期时取结束日前 29 天。"""
    from datetime import timedelta

    closed = last_closed_day()
    end_dt = min(parse_date(end), closed) if end else closed
    start_dt = parse_date(start) if start else end_dt - timedelta(days=29)
    return dict(stocks=list(stocks), periods=list(periods), adjustments=list(adjustments),
                client_path=str(client_path or ""), data_root=str(data_root or ""),
                start=start_dt.strftime("%Y%m%d"), end=end_dt.strftime("%Y%m%d"), force=bool(force),
                skip_benchmark=bool(skip_benchmark), refresh=refresh or "auto", timeout=timeout,
                workers=int(workers or DEFAULT_WORKERS), db_write_mode="short-lock", empty_data_policy="skip",
                summary_json=None, full_adjustment=bool(full_adjustment), mode="client")


def resume_options(manifest_path):
    """按未完成任务记录续跑：沿用原参数，上次已完整完成的“证券×周期”记进 resume_done 跳过。"""
    import json

    saved = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if saved.get("source") != "tdx" or saved.get("schema_version") != 1:
        raise TdxError("INVALID_RESUME", "不是受支持的tdx任务文件")
    options = dict(saved["options"])
    if options.get("mode", "client") != "client":
        raise TdxError("INVALID_RESUME", "开源版只能续跑通达信客户端模式的任务")
    options["resume_done"] = sorted(completed_units(saved) | {tuple(x) for x in options.get("resume_done") or []})
    options["mode"] = "client"
    options.pop("protected_data_root", None)
    options["summary_json"] = None
    return options
