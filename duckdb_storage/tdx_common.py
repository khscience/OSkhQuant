"""通达信本地客户端（官方 TQ 接口 tqcenter）取数的公共约定。只支持 Windows 64 位，运行时从用户的通达信安装目录加载 SDK。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import time
import os
from pathlib import Path
import re
import sys
import tempfile

PERIODS = ("1d", "1m", "5m")
RAW_COLUMNS = ["time", "open", "high", "low", "close", "volume", "amount"]
# 取数模式：开源版只有 client（官方 tqcenter，需要本机通达信客户端已启动并登录）。
MODES = ("client",)
# 官方 K 线接口单次最多返回 240000 条（help.tdx.com.cn get_market_data，2026-11 现行说明）。
# 达到该条数即不能证明未截断。
SDK_ROW_LIMIT = 240000
# v2（2026-11-13）：不再只认单一 SDK 指纹，改为“版本范围 + 接口能力 + 每页单位一致性”校验。
# 已实测验收过的文件指纹仅作为证据记录（environment.sdk_verified），不再是放行条件。
# Real-client evidence: docs/tqcenter本机行情自动测试报告_20260924.md.
VERIFIED_SDKS = {
    "1.1.0": {"sdk": "241358919fd394751a46bb51d64374eb0216f7c22bfa47bc13c48418ba26b1b0",
              "dll": "a8af61e8ef552a02939f7a188cd0ec41942c4bf8b0c55837a6605dd44c4c8d2f"},
}
VERIFIED_SDK_HASHES = {v["sdk"] for v in VERIFIED_SDKS.values()}
VERIFIED_DLL_HASHES = {v["dll"] for v in VERIFIED_SDKS.values()}
SDK_MIN_VERSION = (1, 1, 0)      # 含
SDK_MAX_VERSION = (2, 0, 0)      # 不含；主版本变化视为接口不兼容，须重新验收
# get_market_data 必须接受的参数（官方 1.1.x–1.3.x 签名一致）。
REQUIRED_KLINE_PARAMS = ("field_list", "stock_list", "period", "start_time", "end_time",
                         "count", "dividend_type", "fill_data")
REQUIRED_TQ_METHODS = ("initialize", "close", "get_market_data", "refresh_kline")
# 单位/时间网格口径标识，写在表元数据里。口径未变，名称保持不变以兼容既有独立库。
PROFILE = "tqcenter-1.1.0-equity-shares-hs300-lots-end-labelled-v1"


class TdxError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(f"{code}: {message}")


def atomic_json(path, value, *, durable=True, compact=False):
    """原子写 JSON。durable=False 时不 fsync（本机每次约 0.1 秒）：仍不会留下写一半的文件，
    只在系统断电时可能丢最后一次更新；用于可重建的过程记录。compact=True 时去掉缩进以减小体积。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            tmp = Path(handle.name)
            if compact:
                json.dump(value, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            else:
                json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows：目标正被杀毒/索引/其他读取方短暂打开时 os.replace 报 WinError 5，稍等重试
                if attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def client_environment(root):
    import struct
    if sys.platform != "win32" or struct.calcsize("P") != 8:
        raise TdxError("TDX_UNSUPPORTED_PLATFORM", "tqcenter 需要 Windows 64 位 Python")
    if not str(root or "").strip():
        raise TdxError("TDX_CLIENT_NOT_FOUND", "没有找到通达信客户端：请先启动并登录通达信客户端，或在导入窗口里填写通达信安装目录")
    root = Path(root).expanduser().resolve()
    sdk = root / "PYPlugins" / "user" / "tqcenter.py"
    dll = root / "PYPlugins" / "TPythClient.dll"
    if not sdk.is_file() or not dll.is_file():
        raise TdxError("TDX_CLIENT_PATH_INVALID", f"{root} 缺少 tqcenter.py / TPythClient.dll")
    sdk_hash, dll_hash = sha256(sdk), sha256(dll)
    version = sdk_version(sdk)
    verified = VERIFIED_SDKS.get(version)
    return {"client_path": str(root), "sdk_path": str(sdk), "sdk_sha256": sdk_hash,
            "dll_sha256": dll_hash, "sdk_version": version,
            "sdk_verified": bool(verified and verified["sdk"] == sdk_hash and verified["dll"] == dll_hash),
            "mode": "client", "profile": PROFILE}


def sdk_version(path):
    """读取官方 tqcenter.py 的版本号；读不到返回 None。

    1.1.x 写在文件头注释 ``Version: x.y.z``；1.3.x（2026-11 正式版实物）改为
    模块变量 ``__version__ = "x.y.z"``，只认旧写法会把新版误报为不支持。
    """
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            head = handle.read(8192)
    except OSError:
        return None
    match = (re.search(r"^__version__\s*=\s*['\"](\d+)\.(\d+)\.(\d+)['\"]", head, re.M)
             or re.search(r"Version:\s*(\d+)\.(\d+)\.(\d+)", head))
    return ".".join(match.groups()) if match else None


def check_sdk_version(environment):
    """版本范围校验：1.1.0 ≤ 版本 < 2.0.0。读不到版本号同样拒绝。"""
    version = environment.get("sdk_version")
    if not version:
        raise TdxError("TDX_SDK_UNSUPPORTED", "无法从 tqcenter.py 读取版本号，不能确认接口兼容")
    parts = tuple(int(x) for x in version.split("."))
    if not SDK_MIN_VERSION <= parts < SDK_MAX_VERSION:
        raise TdxError("TDX_SDK_UNSUPPORTED",
                       f"tqcenter {version} 不在支持范围 {'.'.join(map(str, SDK_MIN_VERSION))}"
                       f"–{SDK_MAX_VERSION[0]}.x 之前；主版本变化须重新验收")
    return version


def check_sdk_capabilities(tq):
    """接口能力校验：缺少方法或 get_market_data 参数改名时拒绝，而不是盲调。"""
    import inspect
    missing = [name for name in REQUIRED_TQ_METHODS if not callable(getattr(tq, name, None))]
    if missing:
        raise TdxError("TDX_SDK_INCOMPATIBLE", f"tqcenter 缺少接口：{missing}")
    try:
        params = inspect.signature(tq.get_market_data).parameters
    except (TypeError, ValueError) as exc:
        raise TdxError("TDX_SDK_INCOMPATIBLE", f"无法读取 get_market_data 签名：{exc}") from exc
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return  # 接受任意关键字参数的包装函数，无法按名称核对
    lacking = [name for name in REQUIRED_KLINE_PARAMS if name not in params]
    if lacking:
        raise TdxError("TDX_SDK_INCOMPATIBLE", f"get_market_data 缺少参数：{lacking}")


def client_process_running(root):
    """客户端进程是否在运行（按安装目录匹配 TdxW.exe）。无法判断时返回 None。"""
    try:
        import psutil
    except ImportError:
        return None
    root = os.path.normcase(str(Path(root).expanduser().resolve()))
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            name = (proc.info.get("name") or "").casefold()
            if not name.startswith("tdxw"):
                continue
            exe = proc.info.get("exe")
            if not exe:
                return None  # 有同名进程但读不到路径，不能断定
            if os.path.normcase(str(Path(exe).resolve())).startswith(root + os.sep):
                return True
        except Exception:
            continue
    return False


def client_preflight(root):
    """连接前的本地检查：目录、SDK 版本、客户端进程。返回环境；有问题抛 TdxError。"""
    env = client_environment(root)
    check_sdk_version(env)
    running = client_process_running(env["client_path"])
    if running is False:
        raise TdxError("TDX_CLIENT_NOT_RUNNING",
                       f"tdx客户端未启动：请先运行 {Path(env['client_path']) / 'TdxW.exe'} 并登录")
    env["client_running"] = running
    return env


# 错误码 → 给用户看的说明（数据管理器导入窗口使用；CLI 仍输出原始错误码与信息）。
FRIENDLY_ERRORS = {
    "TDX_CLIENT_NOT_FOUND": "没有找到通达信客户端：请先启动并登录通达信客户端（软件会自动识别安装目录），或在“客户端目录”里填写通达信安装目录。",
    "TDX_CLIENT_PATH_INVALID": "客户端目录无效：找不到 PYPlugins\\user\\tqcenter.py 或 TPythClient.dll。请选择支持 TQ 策略的tdx安装目录。",
    "TDX_CLIENT_NOT_RUNNING": "tdx客户端未启动：请先打开客户端并登录，再测试连接或开始导入。",
    "TDX_UNSUPPORTED_PLATFORM": "tdx客户端模式只支持 Windows 64 位。",
    "TDX_SDK_UNSUPPORTED": "客户端 SDK 版本不在支持范围（1.1.0 及以上、2.0.0 以下）：请升级tdx客户端，或等待看海量化适配新版本。",
    "TDX_SDK_INCOMPATIBLE": "客户端 SDK 接口与看海量化不兼容（缺少方法或参数改名）：请反馈 SDK 版本号。",
    "TDX_SDK_CHANGED": "客户端 SDK 文件在任务中发生变化（可能刚升级），请重新测试连接后再导入。",
    "TDX_CALL_TIMEOUT": "客户端长时间无响应：请确认tdx已启动并登录、没有弹窗等待处理。本任务已停止发送请求。",
    "TDX_CLIENT_BUSY": "tdx客户端没有应答：可能正忙着给别的任务取数，或有弹窗等待处理，请过一会儿再试。",
    "TDX_PROTOCOL_ERROR": "取数进程意外退出：请重新开始，已取到的不会重复取。",
    "TDX_SDK_ERROR": "tdx接口调用失败：请确认客户端已登录。",
    "TDX_UPSTREAM_ERROR": "tdx返回错误：请确认客户端已登录、账户有相应行情权限。",
    "TDX_EMPTY_UNCLASSIFIED": "tdx返回空数据但无法确认原因：请确认客户端已登录后重试。",
    "TDX_CACHE_NOT_READY": "客户端缓存刷新未成功：请确认客户端已登录后重试。",
    "TDX_NO_L2": ("通达信客户端没有 L2 权限，取不到 1 分钟、5 分钟线（日线不受影响）。"
                  "开通通达信 L2 后重启客户端再导；也可以用「BaoStock导入」下 5 分钟线，"
                  "或用「Tushare导入」下 1 分钟线（需要 stk_mins 权限）。"),
    "TDX_DATA_ROOT_REQUIRED": "未设置数据目录：请在软件设置的“DuckDB数据路径”里配置。",
    "TDX_BUSY": "已有tdx任务正在使用该目录或客户端，请等待其结束。",
    "TDX_UNIT_INVALID": "量额单位校验未通过，已停止写入该项（可能是 SDK 单位变化），请反馈。",
}


def friendly_error(code, message=""):
    text = FRIENDLY_ERRORS.get(str(code or ""))
    if not text and re.search(r"already open|being used by another process|另一个程序正在使用|Could not set lock|Conflicting lock",
                              str(message), re.I):
        # DuckDB 文件被其他进程占用（数据查看器、回测或另一个导入正在打开这只股票的库）
        path = re.search(r'"([^"]+\.db)"', str(message))
        return (f"数据库文件被其他程序占用{('：' + path.group(1)) if path else ''}。"
                "请关闭正在打开它的程序（数据查看器、回测、另一个导入任务等）后点“重试失败项”。")
    if text:
        return f"{text}（{code}）"
    # 2026-12-09：结果表里不显示“TdxError: TDX_XXX: ”这类技术前缀，错误码放到句末括号里
    message = re.sub(r"^\w*(?:Error|Exception): ", "", str(message or ""))
    if code and message.startswith(f"{code}: "):
        message = f"{message[len(code) + 2:]}（{code}）"
    return message or str(code or "")


def validate_mode(mode):
    mode = str(mode or "client").strip().lower()
    if mode not in MODES:
        raise TdxError("INVALID_REQUEST", f"tdx取数模式须为 {'/'.join(MODES)}")
    return mode


def validate_symbol(value):
    value = str(value).strip().upper()
    if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", value):
        raise TdxError("TDX_UNSUPPORTED_SYMBOL", f"只支持沪深京股票、ETF 和沪深指数日线（可转债等暂不支持），请提供完整代码：{value}")
    number, market = value.split(".")
    if market == "BJ":
        valid = number.startswith(("92", "8", "43"))
    else:
        valid = number.startswith(("6", "5", "000")) if market == "SH" else number.startswith(("00", "30", "15", "399"))
    if not valid:
        raise TdxError("TDX_UNSUPPORTED_SYMBOL", f"未验证的品种（tdx只导入沪深京股票、ETF 和指数日线，可转债等暂不支持）：{value}")
    return value


def validate_client_symbol(value):
    """客户端模式（tqcenter）的代码检查：北交所没有验收过，暂不支持。"""
    value = validate_symbol(value)
    if value.endswith(".BJ"):
        raise TdxError("TDX_UNSUPPORTED_SYMBOL", f"通达信客户端模式暂不支持北交所证券：{value}")
    return value


def is_index(stock):
    stock = str(stock).upper()
    return (stock.endswith(".SH") and stock.startswith("000")) or stock.startswith("399")


def source_volume_unit(stock, period):
    # Native TQ differs by asset: index daily is already lots. HS300 confirmed against Tencent's
    # independent daily feed; 2026-11-30 上证/深成/创业板/中证500/中证1000/科创50 日线与 QMT 量比 1.0000。
    # 指数分钟线成交量口径与日线不一致（与 QMT 量比 13–92 倍不等），仍不开放。
    if is_index(stock):
        if period != "1d":
            raise TdxError("TDX_UNIT_UNVERIFIED", "指数只开放日线；指数分钟线的成交量口径尚未验收")
        return "lots"
    return "shares"


def validate_target_root(root):
    """写入目录由调用方给定：图形界面用数据管理器当前目录，命令行默认全局 duckdb_data_path。
    写哪个库由用户在设置里决定（2026-11-14 看海定：数据目录是单一设置，不按数据源区分）。"""
    if not str(root or "").strip():
        raise TdxError("TDX_DATA_ROOT_REQUIRED", "未设置数据目录：请配置 duckdb_data_path 或传 --data-root")
    return Path(root).expanduser().resolve()


def _resolve_owned(path):
    """目录整段解析；文件（含正被创建/删除的 .wal）只解析所在目录再接文件名。

    3.4.1.16 并发导入时，DuckDB 正在删除或创建 .wal 的瞬间，Windows 上对该文件
    Path.resolve() 会偶发返回异常路径，被误判为 TDX_PATH_ESCAPE。文件本身是符号链接时
    仍整段解析，越界照样拒绝。
    """
    candidate = Path(path).expanduser()
    try:
        if candidate.is_dir() or candidate.is_symlink():
            return candidate.resolve()
    except OSError:
        pass
    return candidate.parent.resolve() / candidate.name


def validate_owned_path(root, path):
    root = validate_target_root(root)
    if not str(path or "").strip():
        raise TdxError("TDX_DATA_ROOT_REQUIRED", "未设置数据目录：请配置 duckdb_data_path 或传 --data-root")
    target = _resolve_owned(path)
    if not target.is_relative_to(root):
        raise TdxError("TDX_PATH_ESCAPE", f"目录链接将写入位置指向独立目录之外：{path}")
    try:
        shared = target.is_file() and target.stat().st_nlink > 1
    except OSError:
        shared = False  # 正在被删除的文件：不是共享硬链接
    if shared:
        raise TdxError("TDX_PATH_ESCAPE", f"拒绝修改共享硬链接文件：{path}")
    return target


def validate_storage_paths(root, stocks=()):
    from .config import resolve_market_dir, resolve_stock_db_path
    root = validate_target_root(root)
    paths = [root / name for name in ("config.json", "metadata.db", "metadata.db.wal", "tdx_imports")]
    paths.extend(Path(resolve_market_dir(str(root), market)) for market in ("SH", "SZ", "BJ"))
    for stock in stocks:
        path = Path(resolve_stock_db_path(str(root), validate_symbol(stock)))
        paths.extend((path, Path(str(path) + ".wal")))
    for path in paths:
        validate_owned_path(root, path)
    return root


def validate_summary_path(path):
    """Only a dedicated report may be created/replaced, including error paths."""
    target = validate_target_root(path)
    reserved = {"config.json", "manifest.json", "request.json", "response.json"}
    if (target.suffix.casefold() != ".json" or target.name.casefold() in reserved
            or any(part.casefold() == "tdx_imports" for part in target.parts)):
        raise TdxError("TDX_SUMMARY_PATH_INVALID", "--summary-json 必须为独立结果 JSON，不能指向数据库、配置或任务记录")
    if target.exists():
        try:
            if not target.is_file() or target.stat().st_size > 32 * 1024 * 1024:
                raise ValueError("不是受支持的结果文件")
            value = json.loads(target.read_text(encoding="utf-8"))
            if not (isinstance(value, dict) and value.get("source") == "tdx"
                    and isinstance(value.get("ok"), bool)
                    and ("status" in value or value.get("mode") == "read_only")):
                raise ValueError("不是tdx导入结果")
        except (ValueError, OSError) as exc:
            raise TdxError("TDX_SUMMARY_PATH_INVALID", f"拒绝覆盖已有非tdx结果文件：{target}") from exc
    return target


def parse_date(value):
    text = str(value).replace("-", "")
    if not re.fullmatch(r"\d{8}", text):
        raise TdxError("INVALID_RANGE", "日期须为 YYYYMMDD 或 YYYY-MM-DD")
    try:
        return datetime.strptime(text, "%Y%m%d")
    except ValueError as exc:
        raise TdxError("INVALID_RANGE", str(exc)) from exc


# 3.4.1.16 并发取数：每个取数进程各自 tq.initialize，按证券分组。实测 16 只（tdx 1.3.2）：
# 日线 1 进程 6.0 秒 / 4 进程 2.5 秒；5 分钟 18.1 / 5.5 秒；1 分钟 51.7 / 17.0 秒；
# 8 进程不再更快（日线反而 4.5 秒），返回数据逐只一致。
DEFAULT_WORKERS = 4
MAX_WORKERS = 8

@contextmanager
def exclusive_lock(identity):
    """OS-owned lock: released on crash; never delete another process's lock."""
    key = hashlib.sha256(os.path.normcase(str(identity)).encode()).hexdigest()
    folder = Path(tempfile.gettempdir()) / "khquant_tdx_locks"
    folder.mkdir(parents=True, exist_ok=True)
    handle = (folder / (key + ".lock")).open("a+b")
    handle.seek(0, 2)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    acquired = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as exc:
            raise TdxError("TDX_BUSY", f"已有任务占用：{identity}") from exc
        yield
    finally:
        if acquired:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def minute_empty_needs_download_hint(tasks):
    """分钟线空返回是否像“客户端没下载分钟数据”。

    同一只证券本次日线也为空（周末、停牌、未上市）时不提示；本次没取日线时仍提示。
    """
    daily = {}
    for task in tasks:
        if task.get("period") == "1d" and not task.get("benchmark"):
            daily[task.get("stock")] = daily.get(task.get("stock"), False) or task.get("status") == "completed"
    return any(task.get("status") == "skipped" and task.get("period") in ("1m", "5m")
               and daily.get(task.get("stock"), True) for task in tasks)


def dividend_events(value, start, end):
    """官方除权除息返回（Date/Type/Value[红利, 配股价, 送转股, 配股]）→ 闭区间内的事件列表。
    Type：1=除权除息、11=扩缩股、15=重新调整（任何一种都按“有除权”处理）。"""
    events = []
    dates = list(value.get("Date") or [])
    types = list(value.get("Type") or [])
    values = list(value.get("Value") or [])
    lo, hi = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    for index, date in enumerate(dates):
        day = "".join(ch for ch in str(date) if ch.isdigit())[:8]
        if len(day) != 8 or not lo <= day <= hi:
            continue
        item = list(values[index] if index < len(values) and values[index] else []) + [0] * 4

        def number(x):
            try:
                return float(x or 0)
            except (TypeError, ValueError):
                return 0.0
        events.append(dict(date=day, type=str(types[index]) if index < len(types) else "",
                           bonus=number(item[0]), allot_price=number(item[1]),
                           share_bonus=number(item[2]), allotment=number(item[3])))
    return events


def detect_running_tdx_client_dir():
    """Windows 下从正在运行的 TdxW.exe 进程识别支持 TQ 接口的通达信安装目录；识别不到返回空字符串。"""
    if sys.platform != "win32":
        return ""
    try:
        import psutil
    except Exception:
        return ""
    seen = set()
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            name = str(proc.info.get("name") or "").strip().casefold()
            if not name.startswith("tdxw"):
                continue
            exe = proc.info.get("exe")
            if not exe:
                continue
            root = str(Path(exe).resolve().parent)
            key = os.path.normcase(root)
            if key in seen:
                continue
            seen.add(key)
            env = client_environment(root)
            check_sdk_version(env)
            return str(env["client_path"])
        except Exception:
            continue
    return ""
