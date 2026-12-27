# -*- coding: utf-8 -*-
"""BaoStock 官方访问限制（https://www.baostock.com/blacklist）。

每天最多 5 万次请求，不支持并发访问，触发后公网 IP 自动进入黑名单，要联系官方管理员解封。
本模块保证软件里同一时间只有一个任务连接 BaoStock，并识别黑名单错误。
"""

from __future__ import annotations

import threading

BLACKLIST_CODE = "10001011"
BLACKLIST_MESSAGE = (
    "BaoStock 把当前网络的公网 IP 列入了黑名单，暂时不能下载，已停止。\n"
    "BaoStock 官方规定每天最多 5 万次请求，并且不能同时开多个连接，按公网 IP 统计。\n"
    "请加入 BaoStock 官方 QQ 群，把公网 IP 发给管理员申请解封；解封前不要反复重试。\n"
    "已经下载的数据都保留，解封后重新开始只补缺少的部分。也可以改用 Tushare 或 tdx数据导入。"
)

_lock = threading.Lock()
_active = ""


def is_blacklist_error(*values) -> bool:
    """错误码是 10001011，或提示里写明黑名单。"""
    text = " ".join(str(value or "") for value in values)
    return BLACKLIST_CODE in text or "黑名单" in text


def acquire_session(name: str) -> str:
    """登记一个 BaoStock 任务。成功返回空字符串，已有任务时返回给用户看的说明。"""
    global _active
    with _lock:
        if _active:
            return (
                f"「{_active}」正在使用 BaoStock。BaoStock 不允许同时开多个连接，"
                "否则会封禁当前网络的 IP。请等它完成后再开始。"
            )
        _active = name
        return ""


def release_session(name: str) -> None:
    global _active
    with _lock:
        if _active == name:
            _active = ""
