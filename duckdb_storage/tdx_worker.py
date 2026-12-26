"""Disposable SDK process. Owns no DuckDB connection and exposes no trading API."""
from __future__ import annotations
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import sys
import time
import traceback

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from duckdb_storage.tdx_common import (PERIODS, SDK_ROW_LIMIT, TdxError, atomic_json, check_sdk_capabilities,
                                       check_sdk_version, client_environment, parse_date,
                                       validate_client_symbol as validate_symbol, dividend_events)


_NO_L2 = re.compile(r"L2\s*权限|没有\s*L2|Level\s*-?\s*2", re.I)


def _refresh_kline(tq, stocks, period, label):
    """调用 refresh_kline，失败时带上 SDK 打印的原因。

    SDK 刷新失败时只 print 原因、返回 None（如“客户端没有L2权限，盘中无法下载小于日线的数据”），
    这里把打印截下来放进错误信息；没有 L2 权限单独报 TDX_NO_L2，界面能直接说清楚。
    """
    printed = io.StringIO()
    with redirect_stdout(printed), redirect_stderr(printed):
        result = tq.refresh_kline(stock_list=stocks, period=period)
    text = printed.getvalue().strip()
    if text:
        print(text, file=sys.stderr)  # 原样留在 worker.log
    decoded = json.loads(result) if isinstance(result, str) else result
    if isinstance(decoded, dict) and str(decoded.get("ErrorId")) == "0":
        return result
    detail = f"{label}：{result}" + (f"；客户端提示：{text}" if text else "")
    if _NO_L2.search(text) or _NO_L2.search(str(result)):
        raise TdxError("TDX_NO_L2", detail)
    raise TdxError("TDX_CACHE_NOT_READY", detail)


def _validate_request(request):
    validate_symbol(request["stock"])
    if request.get("adjustment", "none") not in {"none", "front", "back"}:
        raise TdxError("UNSUPPORTED_ADJUSTMENT", "仅支持官方 none/front/back")
    if request["period"] not in PERIODS or parse_date(request["start"]) > parse_date(request["end"]):
        raise TdxError("INVALID_REQUEST", "无效周期或日期范围")


def _load(request):
    """校验 SDK 身份并导入 tqcenter，装好诊断观察器。返回 (tq, env, diagnostics 列表)。"""
    env = client_environment(request["client_path"])
    if env["sdk_sha256"] != request["sdk_sha256"] or env["dll_sha256"] != request["dll_sha256"]:
        raise TdxError("TDX_SDK_CHANGED", "SDK 文件已变化（客户端可能刚升级），请重新检测")
    check_sdk_version(env)
    sys.path.insert(0, str(Path(env["sdk_path"]).parent))
    import tqcenter
    if Path(tqcenter.__file__).resolve() != Path(env["sdk_path"]):
        raise TdxError("TDX_SDK_LOAD_FAILED", "实际 SDK 路径不匹配")
    check_sdk_capabilities(tqcenter.tq)
    diagnostics = []
    # 观察官方分页函数的原始返回以保留被 SDK 吞掉的错误。这是 SDK 内部函数，
    # 新版本若改名则不观察；此时空返回无法分类，按 TDX_EMPTY_UNCLASSIFIED 失败，不当作无数据。
    original = getattr(tqcenter, "_call_kline_json_all_pages", None)

    def observed(*args, **kwargs):
        result = original(*args, **kwargs)
        # Observe the existing public call. No extra RPC or SDK file patch.
        if isinstance(result, dict):
            info = {k: result[k] for k in ("ErrorId", "Error", "Msg", "Errors") if k in result}
            values = result.get("Value")
            if isinstance(values, dict):
                info["security_errors"] = {
                    code: {k: v[k] for k in ("ErrorId", "Error", "Msg") if k in v}
                    for code, v in values.items() if isinstance(v, dict)
                }
            diagnostics.append(info)
        return result

    if callable(original):
        tqcenter._call_kline_json_all_pages = observed
    return tqcenter.tq, env, diagnostics, callable(original)


def _connect(tq, tries=4):
    """连接客户端。客户端正忙着给别的任务算数据时（财报一批要 5～8 秒），新连接 5 秒没有应答就报
    “timeout or deferred”，过一会儿再连就行（2026-12-25 实测：不重试时约 40 次里失败 1 次）。"""
    for left in reversed(range(tries)):
        try:
            tq.initialize(str(Path(__file__).resolve()))
            return
        except RuntimeError as exc:
            if "timeout" not in str(exc).lower():
                raise
            if not left:
                raise TdxError("TDX_CLIENT_BUSY", str(exc)) from exc
            time.sleep(1)


def execute(request):
    """一次性模式：本进程只服务一个请求（保留给单测与兼容）。"""
    _validate_request(request)
    tq, env, diagnostics, observed = _load(request)
    try:
        _connect(tq)
        return _query(tq, env, diagnostics, observed, request)
    finally:
        tq.close()


def _query(tq, env, diagnostics, observed, request):
    import pandas as pd
    del diagnostics[:]  # 每个请求只看本次调用的诊断
    refresh_result = None
    if request.get("refresh"):
        refresh_result = _refresh_kline(tq, [request["stock"]], request["period"], "刷新未明确成功")
    raw = tq.get_market_data(field_list=[], stock_list=[request["stock"]], period=request["period"],
        start_time=request["start"] + "000000", end_time=request["end"] + "235959",
        count=-1, dividend_type=request.get("adjustment", "none"), fill_data=False)
    for diagnostic in diagnostics:
        errors = [diagnostic] + list(diagnostic.get("security_errors", {}).values())
        if diagnostic.get("Errors") or any(str(d.get("ErrorId", "0")) != "0" for d in errors):
            detail = json.dumps(diagnostic, ensure_ascii=False)
            raise TdxError("TDX_NO_L2" if _NO_L2.search(detail) else "TDX_UPSTREAM_ERROR", detail)
    if not isinstance(raw, dict):
        raise TdxError("TDX_RESPONSE_INVALID", "行情返回不是字典")
    fields, axis = {}, None
    for field in ("Open", "High", "Low", "Close", "Volume", "Amount"):
        frame = raw.get(field)
        if frame is None and field == "Amount":
            continue
        if frame is None:
            if not raw:
                break
            raise TdxError("TDX_RESPONSE_INVALID", f"缺少 {field}")
        if not isinstance(frame, pd.DataFrame):
            raise TdxError("TDX_RESPONSE_INVALID", f"{field} 不是 DataFrame")
        if frame.empty:
            continue
        stock = request["stock"]
        col, row = stock in frame.columns, stock in frame.index
        if col == row:
            raise TdxError("TDX_RESPONSE_INVALID", f"{field} 证券轴不明确")
        series = frame[stock] if col else frame.loc[stock]
        if not isinstance(series, pd.Series) or not series.index.is_unique:
            raise TdxError("TDX_RESPONSE_INVALID", "证券/时间键重复")
        if axis is not None and not axis.equals(series.index):
            raise TdxError("TDX_RESPONSE_INVALID", "字段时间轴不一致")
        axis = series.index
        fields[field.lower()] = series
    result = pd.DataFrame(fields)
    if len(result) > SDK_ROW_LIMIT:
        raise TdxError("TDX_RESPONSE_INVALID", f"响应超过官方单次上限 {SDK_ROW_LIMIT} 条")
    if not result.empty:
        result.index.name = "time"
        result = result.reset_index()
        # Preserve timezone and subsecond information for the parent's
        # strict grid validation; formatting to seconds silently hid errors.
        result["time"] = pd.to_datetime(result.time).map(lambda value: None if pd.isna(value) else value.isoformat())
        if "amount" not in result:
            result["amount"] = None
    records = result.astype(object).where(pd.notna(result), None).to_dict("records")
    if not records and (not diagnostics or not all(str(d.get("ErrorId")) == "0" for d in diagnostics)):
        raise TdxError("TDX_EMPTY_UNCLASSIFIED", "SDK 未保留成功响应，不能将隐藏异常当无数据")
    return {"records": records, "diagnostics": list(diagnostics), "diagnostics_observed": observed,
            "refresh_result": refresh_result, "environment": env}


DONE_PREFIX = "@@TDX_WORKER_DONE@@"


def _file_stamp(env):
    """SDK/DLL 的大小与修改时间；变化时才重新算哈希（每次都算约 0.1 秒）。"""
    root = Path(env["client_path"]) / "PYPlugins"
    stamp = []
    for path in (Path(env["sdk_path"]), root / "TPythClient.dll"):
        info = path.stat()
        stamp.append((str(path), info.st_size, info.st_mtime_ns))
    return tuple(stamp)


class _Session:
    """常驻 worker 的会话：tqcenter 只初始化一次，连续服务多个请求。

    每次 initialize/close 约 1.5 秒、启动 Python 并载入 pandas 约 1 秒，而单次取数只要几十毫秒；
    逐请求起进程是导入慢的主因。SDK 身份仍逐请求核对（文件变化才重算哈希）。
    """

    def __init__(self):
        self.tq = self.env = self.diagnostics = self.stamp = None
        self.observed = False

    def handle(self, request):
        if request.get("kind") == "refresh":
            return self.refresh(request)
        if request.get("kind") == "dividends":
            stock = validate_symbol(request["stock"])
            start, end = parse_date(request["start"]), parse_date(request["end"])
            self._ensure(request)
            if not callable(getattr(self.tq, "get_divid_factors", None)):
                raise TdxError("UNSUPPORTED_REQUEST", "tqcenter 没有除权除息接口 get_divid_factors")
            frame = self.tq.get_divid_factors(stock, start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
            value = {"Date": [], "Type": [], "Value": []}
            if frame is not None and len(frame):
                for day, row in frame.iterrows():
                    value["Date"].append(day.strftime("%Y%m%d"))
                    value["Type"].append(str(row.get("Type", "")))
                    value["Value"].append([row.get("Bonus", 0), row.get("AllotPrice", 0),
                                           row.get("ShareBonus", 0), row.get("Allotment", 0)])
            return {"records": [], "events": dividend_events(value, start, end), "environment": self.env}
        _validate_request(request)
        self._ensure(request)
        return _query(self.tq, self.env, self.diagnostics, self.observed, request)

    def refresh(self, request):
        """批量刷新客户端 K 线缓存：一次 refresh_kline 带多只（50 只约 0.3 秒，逐只每次 0.1–0.4 秒）。"""
        stocks = [validate_symbol(code) for code in request.get("stock_list") or []]
        if not stocks or len(stocks) > 200:
            raise TdxError("INVALID_REQUEST", "批量刷新须为 1–200 只")
        if request["period"] not in PERIODS:
            raise TdxError("INVALID_REQUEST", "无效周期")
        self._ensure(request)
        result = _refresh_kline(self.tq, stocks, request["period"], "批量刷新未明确成功")
        return {"records": [], "refresh_result": result, "refreshed": stocks, "environment": self.env}

    def _ensure(self, request):
        if self.tq is None:
            self.tq, self.env, self.diagnostics, self.observed = _load(request)
            _connect(self.tq)
            self.stamp = _file_stamp(self.env)
        else:
            if request["client_path"] != self.env["client_path"]:
                raise TdxError("TDX_SDK_CHANGED", "同一 worker 不能切换客户端目录")
            stamp = _file_stamp(self.env)
            if stamp != self.stamp:
                env = client_environment(request["client_path"])
                if env["sdk_sha256"] != self.env["sdk_sha256"] or env["dll_sha256"] != self.env["dll_sha256"]:
                    raise TdxError("TDX_SDK_CHANGED", "SDK 文件已变化（客户端可能刚升级），请重新检测")
                self.stamp = stamp
        if request["sdk_sha256"] != self.env["sdk_sha256"] or request["dll_sha256"] != self.env["dll_sha256"]:
            raise TdxError("TDX_SDK_CHANGED", "SDK 文件已变化（客户端可能刚升级），请重新检测")

    def close(self):
        if self.tq is not None:
            try:
                self.tq.close()
            finally:
                self.tq = None


def _respond(request_path, run):
    request_path = Path(request_path).resolve()
    request = json.loads(request_path.read_text(encoding="utf-8"))
    response = {"protocol": 1, "request_id": request["request_id"]}
    try:
        response.update(ok=True, **run(request))
    except Exception as exc:
        code = getattr(exc, "code", None)
        text = str(exc)
        if code and text.startswith(f"{code}: "):
            message = text[len(code) + 2:]  # TdxError 自带“代码: ”前缀，主进程会再加一次，这里去掉免得重复
        else:
            message = f"{type(exc).__name__}: {exc}"
        response.update(ok=False, error={"code": code or "TDX_SDK_ERROR", "message": message})
    atomic_json(request_path.with_name("response.json"), response, durable=False, compact=True)
    return request["request_id"], response["ok"]


def _use_utf8_pipes():
    """标准输入输出统一成 UTF-8，和父进程一致。

    打包版不认 PYTHONIOENCODING，默认按系统编码（GBK）读管道；数据目录带中文时请求路径会变成乱码，
    取数进程一启动就因找不到文件退出。
    """
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):  # 没有接管道，或被测试换掉
            pass


def serve(new_session=None):
    """常驻模式：stdin 每行一个 request.json 路径（或 exit），完成后在 stdout 输出一行完成标记。

    SDK 自己的打印改到 stderr（父进程写入日志文件），stdout 只留协议行；父进程只认带前缀的行。
    任何请求失败后本进程退出，由父进程按需重启，避免带着异常状态继续服务。
    意外出错写进日志并返回 1，不外抛：打包版外抛会弹出 “Unhandled exception” 窗口，不点掉任务就一直卡着。
    """
    _use_utf8_pipes()
    protocol = sys.stdout
    sys.stdout = sys.stderr
    session = (new_session or _Session)()
    try:
        return _serve_requests(session, protocol)
    except Exception:
        traceback.print_exc()
        return 1


def _serve_requests(session, protocol):
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            if line == "exit":
                break
            request_id, ok = _respond(line, session.handle)
            protocol.write(f"{DONE_PREFIX} {request_id} {'ok' if ok else 'error'}" + "\n")
            protocol.flush()
            if not ok:
                break
    finally:
        session.close()
    return 0


def main(request_path):
    request_path = Path(request_path).resolve()
    request = json.loads(request_path.read_text(encoding="utf-8"))
    output = request_path.with_name("response.json")
    response = {"protocol": 1, "request_id": request["request_id"]}
    try:
        response.update(ok=True, **execute(request))
    except Exception as exc:
        code = getattr(exc, "code", None)
        text = str(exc)
        if code and text.startswith(f"{code}: "):
            message = text[len(code) + 2:]  # TdxError 自带“代码: ”前缀，主进程会再加一次，这里去掉免得重复
        else:
            message = f"{type(exc).__name__}: {exc}"
        response.update(ok=False, error={"code": code or "TDX_SDK_ERROR", "message": message})
    atomic_json(output, response, compact=True)
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(serve() if sys.argv[1:] == ["--serve"] else main(sys.argv[1]))
