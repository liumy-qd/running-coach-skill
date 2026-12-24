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
    DIRECTIONS,
    STRATEGIES,
    ROLLING_WEEKS,
    LOW_FREQUENCY,
    MIN_UNITS,
    MAX_QUALITY,
    MAX_LONG,
    WEEKDAYS,
    minute_limit,
    quality_limit,
    start_factor,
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
    mode = plan.get("mode", "race")
    strategy = plan.get("strategy", "balanced")
    if mode not in (*DIRECTIONS, "race") or strategy not in STRATEGIES:
        errors.append("训练模式或策略无效")
        return
    modern = "mode" in plan or "start_date" in plan
    kind = plan["race_type"]
    if mode == "race":
        race = date.fromisoformat(plan["race_date"])
        if kind not in DISTANCE:
            errors.append("不支持的比赛项目")
            return
        first = race - timedelta(days=race.weekday(), weeks=len(weeks) - 1)
    else:
        race = None
        if (
            len(weeks) != ROLLING_WEEKS
            or plan["race_date"] not in (None, "")
            or kind not in (None, "")
            or plan["target"] != {}
            or plan["race_name"] != DIRECTIONS[mode]
        ):
            errors.append("非赛事计划应为四周且不得包含比赛目标")
        anchor = date.fromisoformat(plan["start_date"])
        first = anchor - timedelta(days=anchor.weekday())
    previous = plan["start_week_km"]
    if not math.isfinite(previous) or previous < 5:
        errors.append("起始周量无效")
    anchor = first
    requested = MAX_QUALITY
    if modern:
        anchor = date.fromisoformat(plan["start_date"])
        if (
            not first <= anchor < first + timedelta(weeks=1)
            or plan["end_date"] != (first + timedelta(weeks=len(weeks), days=-1)).isoformat()
        ):
            errors.append("计划起止日期与周界不符")
        available = {WEEKDAYS.index(w) for w in plan["available_days"]}
        slots = {WEEKDAYS.index(slot["weekday"]): slot["type"] for slot in plan["fixed_slots"]}
        long_day = WEEKDAYS.index(plan["long_day"])
        requested = plan["quality_days"]
        easy = plan["easy_pace_sec_km"]
        limits = (minute_limit(plan["weekday_minutes"]), minute_limit(plan["weekend_minutes"]))
        if (
            len(available) < LOW_FREQUENCY
            or long_day not in available
            or len(slots) != len(plan["fixed_slots"])
            or plan.get("fixed", plan["fixed_slots"]) not in (plan["fixed_slots"], {s["weekday"]: s["type"] for s in plan["fixed_slots"]})
            or any(
                t not in TITLES
                or t == "race"
                or (t != "rest") != (j in available)
                or (t == "long_run") != (j == long_day)
                for j, t in slots.items()
            )
        ):
            errors.append("可跑日、固定课与长跑日冲突")
        if (
            type(easy) is not int
            or easy <= 0
            or type(requested) is not int
            or not 0 <= requested <= quality_limit(mode, strategy, len(available))
            or sum(t in QUALITY for t in slots.values()) > requested
        ):
            errors.append("配速、频次或质量课限制无效")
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
        if not race:
            allowed_phases = {mode}
        if w.get("phase") not in allowed_phases:
            errors.append(label + " 阶段与训练模式或比赛日不符")
        if w["week_start"] != start.isoformat() or len(days) != 7:
            errors.append(label + " 周起始日期或天数不符")
        # A confirmed one-week swap may move a rest day, never a fixed slot or the long day.
        week_available = available if modern else set()
        if modern and 'available_override' in w:
            week_available = {WEEKDAYS.index(d) for d in w['available_override']}
            if (len(week_available) != len(available) or long_day not in week_available
                    or any((j in week_available) != (j in available) for j in slots)
                    or (race and not left) or start < anchor):
                errors.append(label + ' 临时换课与固定课、长跑日或起止日期冲突')
        transition = not i and bool(plan.get("transition_week"))
        partial = start < anchor
        taper = bool(race and left <= 2)
        race_week = bool(race and not left)
        target = w["target_km"]
        if not math.isfinite(target) or target < 0 or (not partial and not race_week and not target):
            errors.append(label + " 目标跑量无效")
        reference = w["full_week_km"] if partial else target
        if not math.isfinite(reference) or reference < target or (partial and reference <= 0):
            errors.append(label + " 首周基准跑量无效")
        if not taper:
            peak = max(peak, target)
            upper = previous * (1 + MAX_GROWTH)
            if transition:
                upper = previous * start_factor(mode, "recovery")
            elif i == 0 and (not race or strategy == "recovery"):
                upper = previous * start_factor(mode, strategy)
            elif i and (mode == "maintain" or strategy == "recovery"):
                upper = previous
            elif i and mode in ("base", "restart"):
                upper = min(previous * 1.05, plan["start_week_km"] * (1.10 if mode == "base" else 1))
            if reference > upper + 1e-8:
                errors.append(label + " 周量增幅过大")
            if (i or not modern) and reference < previous:
                if not 0.70 - 1e-8 <= reference / previous <= 0.85 + 1e-8:
                    errors.append(label + " 减量周幅度异常")
                build = 0
            else:
                build += 1
            if build > 3:
                errors.append(label + " 连续递增超过三周")
            if modern and bool(w["stepback"]) != bool(i and reference < previous):
                errors.append(label + " 减量周标记与跑量不符")
        elif left and not (0.55 * peak - 0.1 <= target <= 0.70 * peak + 0.01):
            errors.append(label + " taper 量不符")
        elif race_week and target > peak * 0.30 + 0.01:
            errors.append(label + " 比赛周训练量过高")
        previous = reference
        actual = totals(days)
        if abs(target - actual["training_km"]) > 0.001 or any(
            k in w and w[k] != v for k, v in actual.items()
        ):
            errors.append(label + " 日课与周汇总不符")
        runs = [d for d in days if d["session_type"] not in ("rest", "race")]
        long_runs = [d for d in runs if d["session_type"] == "long_run"]
        reduced = taper or w.get("stepback")
        cap = min(requested, quality_limit(mode, strategy, len(runs)))
        if reduced:
            cap = min(cap, 1)
        if race_week or (partial and len(runs) < LOW_FREQUENCY):
            cap = 0
        if (
            sum(d["session_type"] in QUALITY for d in runs) > cap
            or actual["quality_count"] > MAX_QUALITY
        ):
            errors.append(label + " 质量课超过上限")
        needs_long = not transition and not race_week and (
            not partial or (start + timedelta(days=long_day) >= anchor and len(runs) >= LOW_FREQUENCY)
        )
        if len(long_runs) != int(needs_long):
            errors.append(label + " 长距离次数不符")
        if long_runs and long_runs[0]["distance_km"] < max(d["distance_km"] for d in runs):
            errors.append(label + " 长距离短于其他训练课")
        training_time = 0
        for j, d in enumerate(days):
            day = date.fromisoformat(d["date"])
            t = d["session_type"]
            km = d["distance_km"]
            if day != start + timedelta(days=j) or not math.isfinite(km) or km < 0 or t not in TITLES:
                errors.append(label + " 日期、距离或课型无效")
            if (t == "rest") != (km == 0) or ((day < anchor or (race and day > race)) and t != "rest"):
                errors.append(label + " 休息日或训练日期越界")
            if not race and (t in ("race", "race_pace") or d.get("goal_pace_sec_km") is not None):
                errors.append(label + " 非赛事计划不得包含比赛课或目标配速")
            if modern:
                slot = slots.get(j)
                if (
                    d["weekday"] != WEEKDAYS[j]
                    or d["is_fixed_slot"] != (j in slots)
                    or d["slot_type"] != slot
                ):
                    errors.append(label + " 固定课标识或星期不符")
                if day >= anchor and (not race or day < race):
                    if (j in week_available) != (t != "rest") or (t == "long_run" and j != long_day):
                        errors.append(label + " 违反可跑日或长跑日限制")
                    downgrade = (
                        race_week or transition
                        or (partial and not needs_long and slot == "long_run")
                        or ((reduced or partial) and slot in QUALITY)
                    )
                    if slot and t != slot and not (downgrade and t == "easy_run"):
                        errors.append(label + " 固定课型不符")
                    if (race_week or transition) and t not in ("rest", "easy_run"):
                        errors.append(label + " 过渡周或比赛周仅安排轻松训练")
            if t in QUALITY or d.get("is_quality"):
                quality.append(day)
            if bool(d.get("is_quality")) != (t in QUALITY):
                errors.append(label + " 强度标识不一致")
            if t == "race":
                races.append(day)
                if not race or abs(km - DISTANCE[kind]) > 0.051:
                    errors.append("race 距离不符")
                continue
            mins = d["duration_min"] or 0
            if modern:
                if t != "rest" and km * 10 < MIN_UNITS:
                    errors.append(label + " 单课距离低于最低剂量")
                limit = limits[int(j >= 5)]
                if mins != round(km * easy / 60) or (
                    limit and (mins > limit or km * easy > limit * 60 + 1e-8)
                ):
                    errors.append(label + " 时长与配速不符或超过可用分钟数")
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
                if km > MAX_LONG.get(kind, MAX_LONG["full"]):
                    errors.append(label + " 长距离超出项目上限")
                if km > target * MAX_LONG_SHARE + 1e-8:
                    errors.append(label + " 长距离占比超限")
        if modern and race_week and target > peak * 0.30 * len(runs) / len(available) + 1e-8:
            errors.append(label + " 比赛周训练量超过赛前可跑日比例")
        if actual["hard_min"] > training_time * MAX_QUALITY_SHARE + 1e-8:
            errors.append(label + " 高强度时长超限")
    quality.sort()
    for a, b in zip(quality, quality[1:]):
        if (b - a).days < 2:
            errors.append(f"质量课间隔不足 {a} 到 {b}")
    if races != ([race] if race else []):
        errors.append("race 日期或次数不符")
    if race and longs:
        distance, day = max(longs)
        if distance >= 20 and (race - day).days < 7 * LONG_LEAD[kind]:
            errors.append("最长跑距比赛过近")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate a TrainingPlan against plan-level thresholds."
    )
    parser.add_argument("--input", help="TrainingPlan JSON 路径；默认 stdin")
    args = parser.parse_args()
    result = validate(read_plan(args.input))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
