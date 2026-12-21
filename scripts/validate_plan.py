#!/usr/bin/env python3
"""校验多周训练计划（TrainingPlan JSON）是否越过计划级安全阈值。

阈值只引用 references/metrics.md「计划级阈值」；这里不做风格评判，只查硬约束：
周量增幅、减量周节奏、taper 量、质量课间隔与数量、长距离占比、最长跑距比赛的周数。
违规返回 errors（非空即不通过）与 warnings（值得人工看一眼）。

用法：
    python3 scripts/validate_plan.py --input plan.json
    python3 scripts/build_training_plan.py --input spec.json | python3 scripts/validate_plan.py
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from plan_rules import (
    DISTANCE,
    QUALITY,
    LONG_LEAD,
    MAX_LONG_SHARE,
    MAX_GROWTH,
    MAX_QUALITY_SHARE,
    TITLES,
    totals,
)
import math


def read_plan(path: str | None) -> dict[str, Any]:
    if path:
        return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    return json.loads(sys.stdin.read())


def validate(plan):
    errors = []
    warnings = []
    try:
        inspect(plan, errors, warnings)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
        errors.append("计划字段缺失或格式错误")
    return {"schema_version": "2.0", "valid": not errors, "errors": errors, "warnings": warnings}


def inspect(plan, errors, warnings):
    weeks = plan["weeks"]
    if not 4 <= len(weeks) <= 52:
        errors.append("计划应覆盖 4 到 52 周")
        return
    race = date.fromisoformat(plan["race_date"])
    kind = plan["race_type"]
    if kind not in DISTANCE:
        errors.append("不支持的比赛项目")
        return
    first = race - timedelta(days=race.weekday(), weeks=len(weeks) - 1)
    previous = plan.get("start_week_km")
    build = 0
    peak = 0
    quality = []
    longs = []
    races = []
    for i, w in enumerate(weeks):
        label = f"W{i + 1}"
        start = first + timedelta(weeks=i)
        left = len(weeks) - 1 - i
        days = w["days"]
        allowed_phases = (
            {"race_week"} if left == 0 else {"taper"} if left <= 2 else {"base", "peak", "build"}
        )
        if w.get("phase") not in allowed_phases:
            errors.append(label + " 阶段与比赛日不符")
        if w["week_start"] != start.isoformat() or len(days) != 7:
            errors.append(label + " 周起始日期或天数不符")
        target = w["target_km"]
        if not math.isfinite(target) or target < 0 or (left and not target):
            errors.append(label + " 目标跑量无效")
        if left > 2:
            peak = max(peak, target)
            if previous and target > previous * (1 + MAX_GROWTH) + 1e-8:
                errors.append(label + " 周量增幅过大")
            if previous and target < previous:
                if not 0.70 - 1e-8 <= target / previous <= 0.85 + 1e-8:
                    errors.append(label + " 减量周幅度异常")
                build = 0
            else:
                build += 1
            if build > 3:
                errors.append(label + " 连续递增超过三周")
        elif left and not (0.55 * peak - 0.1 <= target <= 0.70 * peak + 0.01):
            errors.append(label + " taper 量不符")
        elif left == 0 and target > peak * 0.30 + 0.01:
            errors.append(label + " 比赛周训练量过高")
        previous = target
        actual = totals(days)
        if abs(target - actual["training_km"]) > 0.001 or any(
            k in w and w[k] != v for k, v in actual.items()
        ):
            errors.append(label + " 日课与周汇总不符")
        if actual["quality_count"] > 3:
            errors.append(label + " 质量课超过上限")
        training_time = 0
        for j, d in enumerate(days):
            day = date.fromisoformat(d["date"])
            t = d["session_type"]
            km = d["distance_km"]
            if day != start + timedelta(days=j) or not math.isfinite(km) or km < 0 or t not in TITLES:
                errors.append(label + " 日期、距离或课型无效")
            if (t == "rest") != (km == 0) or (day > race and t != "rest"):
                errors.append(label + " 休息日或赛后安排有误")
            if t in QUALITY or d.get("is_quality"):
                quality.append(day)
            if bool(d.get("is_quality")) != (t in QUALITY):
                errors.append(label + " 强度标识不一致")
            if t == "race":
                races.append(day)
                if abs(km - DISTANCE[kind]) > 0.051:
                    errors.append("race 距离不符")
                continue
            mins = d["duration_min"] or 0
            if (t == "rest") != (mins == 0):
                errors.append(label + " 时长与课型不符")
            if t in QUALITY and (
                d.get("intensity") not in ("high", "hard", "threshold", "race_pace", "tempo", "interval")
                or not 1 <= d.get("repeats", 0) <= 20
            ):
                errors.append(label + " 质量课缺少强度或组数")
            hard = d.get("hard_min", 0)
            if not (math.isfinite(mins) and 0 <= hard <= mins and (hard > 0) == (t in QUALITY)):
                errors.append(label + " 质量分钟数无效")
            if t not in QUALITY and d.get("intensity") not in ("rest", "low", "easy", "recovery"):
                errors.append(label + " 轻松课强度不符")
            training_time += mins
            if t == "long_run":
                longs.append((km, day))
                if km > target * MAX_LONG_SHARE + 1e-8:
                    errors.append(label + " 长距离占比超限")
        if actual["hard_min"] > training_time * MAX_QUALITY_SHARE + 1e-8:
            errors.append(label + " 高强度时长超限")
    quality.sort()
    for a, b in zip(quality, quality[1:]):
        if (b - a).days < 2:
            errors.append(f"质量课间隔不足 {a} 到 {b}")
    if races != [race]:
        errors.append("race 日期或次数不符")
    if longs:
        distance, day = max(longs)
        if distance >= 20 and (race - day).days < 7 * LONG_LEAD[kind]:
            errors.append("最长跑距比赛过近")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a TrainingPlan against plan-level thresholds.")
    parser.add_argument("--input", help="TrainingPlan JSON 路径；默认 stdin")
    args = parser.parse_args()
    result = validate(read_plan(args.input))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
