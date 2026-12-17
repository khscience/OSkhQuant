# -*- coding: utf-8 -*-
"""价格取整助手（2026-12-10 新增，修复 B5）。

背景：直接用 Python 内置 round(price, 2) 时，二进制浮点尾差会让“恰好半分”的价格随机翻转，
例如 18.325 与 18.325000000000003 分别被取成 18.32 与 18.33；复权现算与预存列只差 1e-9
也会因此走出不同的成交路径。

口径：先 round 到 8 位小数消掉浮点尾差，再用 Decimal 的 ROUND_HALF_UP（四舍五入，半值远离 0）
取到目标精度。khQTTools、khTrade、khFrame 等所有价格取整点统一调用 round_price。
"""
from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

# 消除浮点尾差时保留的小数位数（远高于 A 股价格精度 2/3 位，又足以吞掉 1e-9 级误差）
STABILIZE_DECIMALS = 8


def round_price(value, decimals):
    """把价格按“先稳定到 8 位小数、再四舍五入（ROUND_HALF_UP）”取到 decimals 位。

    Args:
        value: 价格（float/int/Decimal/可转为 float 的对象）
        decimals: 目标小数位数（非负整数；股票 2，场内基金 3）

    Returns:
        float: 取整后的价格。NaN/inf 原样返回（不在此处吞掉异常值）。
    """
    number = float(value)
    if not math.isfinite(number):
        return number
    digits = int(decimals)
    if digits < 0:
        raise ValueError("decimals 必须为非负整数")
    stabilized = round(number, max(STABILIZE_DECIMALS, digits))
    try:
        quantum = Decimal(1).scaleb(-digits)
        rounded = Decimal(repr(stabilized)).quantize(quantum, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return round(stabilized, digits)
    result = float(rounded)
    # 避免返回 -0.0
    return 0.0 if result == 0 else result


__all__ = ["round_price", "STABILIZE_DECIMALS"]
