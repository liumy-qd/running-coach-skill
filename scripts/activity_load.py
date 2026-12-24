"""Shared load proxy for normalized activities; no provider or local state dependencies."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from build_athlete_context import as_float


# 推导可靠性门槛：28 天窗口里至少要有这么多天的活动负荷（对齐 app 端 service/app/bundle.py 口径）
DERIVE_MIN_LOAD_DAYS = 3


def dedup_activities(activities):
    """Same device ID: last observation wins. Distinct or unknown IDs can be real doubles."""
    unique = {}
    for i, row in enumerate(activities):
        ident = next((row[k] for k in ("label_id", "labelId", "activityId", "activity_id") if row.get(k) is not None), None)
        key = ("id", str(ident)) if ident not in (None, "") else ("row", i)
        unique[key] = row
    return list(unique.values())


def derive_load_rows(activities: list[dict[str, Any]], as_of: str) -> list[dict[str, Any]]:
    """无手表负荷比时，用活动级 training_load 推导急慢性负荷比序列。

    口径对齐佳明语义：acute=近 7 天日均负荷（休息日计 0），chronic=近 28 天日均负荷，
    ratio=acute/chronic，逐日滚动出序列；活动负荷天数不足时不推导（宁缺勿错），
    缺失场景由 build_athlete_context 按数据缺失分级处理。手表真实值优先，本函数是兜底。"""
    daily: dict[str, float] = {}
    for row in dedup_activities(activities):
        value = as_float(row.get("training_load"))
        day = str(row.get("date") or "")
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            continue
        if value is None or value < 0 or day > as_of:
            continue
        daily[day] = daily.get(day, 0.0) + value
    if sum(1 for v in daily.values() if v > 0) < DERIVE_MIN_LOAD_DAYS:
        return []
    try:
        end = date.fromisoformat(as_of)
    except ValueError:
        return []
    first = date.fromisoformat(min(daily)[:10])
    out: list[dict[str, Any]] = []

    def window_mean(center: date, days: int) -> float:
        return sum(daily.get((center - timedelta(days=back)).isoformat(), 0.0) for back in range(days)) / days

    for offset in range(27, -1, -1):
        day = end - timedelta(days=offset)
        # 窗口覆盖门：这一天的 28 天慢性窗口必须被完整观察到才算。观察不足时，没观察到的天
        # 被当成 0 计入分母，稳态跑者的负荷比会被放大（只抓 7 天 → 4 倍 → 永久红灯），
        # 宁缺勿错：不算，交给 build_athlete_context 走负荷缺失的替代评估。
        if first > day - timedelta(days=27):
            continue
        start = (day - timedelta(days=27)).isoformat()
        if sum(v > 0 for d, v in daily.items() if start <= d <= day.isoformat()) < DERIVE_MIN_LOAD_DAYS:
            continue
        chronic = window_mean(day, 28)
        if chronic <= 0:
            continue
        out.append({"date": day.isoformat(), "load_ratio": round(window_mean(day, 7) / chronic, 2), "derived": True, "method": "activity_derived"})
    return out
