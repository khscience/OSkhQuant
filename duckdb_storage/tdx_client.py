"""SDK isolation, bounded result files and parent-owned cancellation.

一个 TdxClient 持有一个常驻 worker 进程（tqcenter 只初始化一次）；超时、停止或异常时只结束
这个 worker，并按原规则隔离（超时/停止后本任务不再发请求）。用完须 close()。
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import uuid

from .tdx_common import TdxError, atomic_json, check_sdk_version, client_environment

DONE_PREFIX = "@@TDX_WORKER_DONE@@"  # 与 tdx_worker.DONE_PREFIX 一致

# 240000 条一页的 JSON 响应可达数十 MB；仍设上限防止异常文件撑爆内存。
MAX_RESPONSE_BYTES = 256 * 1024 * 1024


class TdxClient:
    def __init__(self, client_path, work_dir, timeout=90, refresh_timeout=660):
        if not 1 <= float(timeout) <= 660 or not 1 <= float(refresh_timeout) <= 660:
            raise TdxError("INVALID_REQUEST", "tdx超时须为 1–660 秒")
        self.environment = client_environment(client_path)
        # v2：按版本范围放行；接口能力在 worker 内导入 SDK 后检查，单位逐页做量额一致性校验。
        check_sdk_version(self.environment)
        self.work_dir = Path(work_dir)
        self.timeout, self.refresh_timeout = timeout, refresh_timeout
        self.quarantined = False
        self.cancelled = None
        self._proc = self._lines = self._log = None
        self.workers_started = 0

    # ------------------------------------------------------------------ 常驻 worker
    def _command(self):
        if getattr(sys, "frozen", False):
            return [sys.executable, "--tdx-worker-serve"]
        return [sys.executable, str(Path(__file__).with_name("tdx_worker.py")), "--serve"]

    def _worker_env(self):
        return {**os.environ, "PYTHONHASHSEED": "0", "PYTHONIOENCODING": "utf-8"}

    def _start_worker(self):
        """启动常驻 worker：stdin 发请求路径，stdout 只读带前缀的完成行，SDK 打印写入 worker.log。"""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._log = (self.work_dir / "worker.log").open("a", encoding="utf-8")
        self._proc = subprocess.Popen(self._command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._log, encoding="utf-8", errors="replace", bufsize=1,
            env=self._worker_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._lines = queue.Queue()
        proc, lines, log = self._proc, self._lines, self._log

        def read():
            for line in proc.stdout:
                if line.startswith(DONE_PREFIX):
                    lines.put(line.split())
                else:  # DLL 直接写到标准输出的内容：不当协议，记入日志
                    try:
                        log.write(line)
                        log.flush()
                    except (OSError, ValueError):
                        pass
            lines.put(None)  # 进程输出结束（退出或被结束）

        threading.Thread(target=read, name="tdx-worker-reader", daemon=True).start()
        self.workers_started += 1

    def _stop_worker(self, kill=False):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if not kill and proc.poll() is None:
                try:
                    proc.stdin.write("exit" + chr(10))
                    proc.stdin.flush()
                    proc.wait(timeout=10)  # tq.close 约 1.5 秒
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    kill = True
            if kill or proc.poll() is None:
                proc.kill()
                proc.wait()
        finally:
            for stream in (proc.stdin, proc.stdout):
                try:
                    stream.close()
                except (OSError, ValueError, AttributeError):
                    pass
            try:
                self._log.close()
            except (OSError, ValueError, AttributeError):
                pass

    def close(self):
        """结束常驻 worker（正常退出会调用 tq.close）。任务结束、停止或出错后调用。"""
        self._stop_worker(kill=self.quarantined)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self._stop_worker(kill=True)
        except Exception:
            pass

    def fetch(self, stock, period, start, end, refresh=False, adjustment="none"):
        if self.cancelled and self.cancelled():
            raise KeyboardInterrupt
        if adjustment not in {"none", "front", "back"}:
            raise TdxError("UNSUPPORTED_ADJUSTMENT", "仅支持官方 none/front/back")
        if self.quarantined:
            raise TdxError("TDX_CALL_TIMEOUT", "客户端状态待确认；本任务不再发起请求")
        return self._request(dict(stock=stock, period=period, start=start, end=end, refresh=bool(refresh),
                                  adjustment=adjustment), self.refresh_timeout if refresh else self.timeout)

    def dividends(self, stock, start, end):
        """官方除权除息记录（get_divid_factors），返回 [{date, type, bonus, allot_price, share_bonus, allotment}]。"""
        if self.cancelled and self.cancelled():
            raise KeyboardInterrupt
        if self.quarantined:
            raise TdxError("TDX_CALL_TIMEOUT", "客户端状态待确认；本任务不再发起请求")
        return self._request(dict(kind="dividends", stock=stock, period="1d", start=start, end=end,
                                  adjustment="none"), self.timeout).get("events", [])

    def refresh(self, stocks, period):
        """批量刷新客户端缓存（一次 refresh_kline 带多只）。失败抛 TdxError，调用方可退回逐只刷新。"""
        if self.cancelled and self.cancelled():
            raise KeyboardInterrupt
        if self.quarantined:
            raise TdxError("TDX_CALL_TIMEOUT", "客户端状态待确认；本任务不再发起请求")
        return self._request(dict(kind="refresh", stock_list=list(stocks), period=period), self.refresh_timeout)

    def _request(self, fields, limit):
        try:
            return self._request_once(fields, limit)
        except TdxError as exc:
            # 官方组件偶尔会让取数进程崩掉（2026-12-25 实测约千次一次，“PyEval_SaveThread”）；
            # 请求都是只读的，换个新进程再问一次。超时、接口报错不重试。
            if exc.code != "TDX_PROTOCOL_ERROR" or self.quarantined:
                raise
            return self._request_once(fields, limit)

    def _request_once(self, fields, limit):
        request_id = uuid.uuid4().hex
        folder = self.work_dir / request_id
        folder.mkdir(parents=True)
        req = dict(self.environment, request_id=request_id, **fields)
        request_path = folder / "request.json"
        atomic_json(request_path, req, durable=False)
        if self._proc is None or self._proc.poll() is not None:
            self._stop_worker(kill=True)
            self._start_worker()
        try:
            self._proc.stdin.write(str(request_path) + chr(10))
            self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self._stop_worker(kill=True)
            raise TdxError("TDX_PROTOCOL_ERROR", f"worker 已退出，无法发送请求；日志：{self.work_dir / 'worker.log'}") from exc
        deadline = time.monotonic() + limit
        while True:
            if self.cancelled and self.cancelled():
                self.quarantined = True
                self._stop_worker(kill=True)
                raise KeyboardInterrupt
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.quarantined = True
                self._stop_worker(kill=True)
                raise TdxError("TDX_CALL_TIMEOUT", f"SDK 超时；只结束本任务 worker，客户端可能仍在下载。日志：{folder}")
            try:
                line = self._lines.get(timeout=min(0.2, remaining))
            except queue.Empty:
                continue
            if line is None:
                self._stop_worker(kill=True)
                break  # 进程退出：下面按响应文件判断
            if len(line) >= 2 and line[1] == request_id:
                if len(line) > 2 and line[2] != "ok":
                    self._stop_worker()  # 出错后 worker 自行退出；下次请求重新启动
                break
        response_path = folder / "response.json"
        if not response_path.is_file() or response_path.stat().st_size > MAX_RESPONSE_BYTES:
            raise TdxError("TDX_PROTOCOL_ERROR", f"worker 异常退出或响应缺失/超过大小限制；日志：{self.work_dir / 'worker.log'}")
        response = json.loads(response_path.read_text(encoding="utf-8"))
        if response.get("protocol") != 1 or response.get("request_id") != request_id:
            raise TdxError("TDX_PROTOCOL_ERROR", "worker 响应身份不匹配")
        if not response.get("ok"):
            error = response.get("error", {})
            raise TdxError(error.get("code", "TDX_SDK_ERROR"), f"{error.get('message', '未知错误')}；日志：{folder}")
        response["evidence_dir"] = str(folder)
        return response
