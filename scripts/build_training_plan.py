#!/usr/bin/env python3
"""从比赛日倒排生成多周训练计划（TrainingPlan JSON）。

确定性数学，模型不参与：周期阶段、周量曲线、质量课落位、固定课槽位、taper。
阈值只引用 references/metrics.md「计划级阈值」；模型的角色是解释计划与吸收
计划外上下文（Athletica 式「解释层」），不是写计划。

用法：
    python3 scripts/build_training_plan.py --input plan_input.json
输入 schema 见 references/v2-schemas.md 的 TrainingPlan 输入约定：
    {
      "race_date": "2027-03-15", "race_name": "...", "race_type": "full|half",
      "target_time_sec": 10800,
      "weeks": 12,                      # 可省：按 marathon-framework 默认
      "start_week_km": 50,              # 起点周跑量（近 4 周均值）
      "peak_week_km": 70,               # 峰值周跑量；省略 = 起点 ×1.3 封顶
      "fixed_slots": [{"weekday": "周二", "type": "interval", "venue": "训练营"}],
      "quality_days": 2                 # 每周质量课数，1-3
    }
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

WEEKDAY_ORDER = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# metrics.md「计划级阈值」：增幅上限与递增周期
WEEKLYIncrease_MAX = 0.10
BUILD_WEEKS_BEFORE_STEPBACK = 3
STEPBACK_DROP = 0.22          # 减量周 -15%~-30%，取中
TAPER_FINAL_SHARE = 0.60      # 赛前两周 = 峰值 55-70%，取 60%
TAPER_PENULTIMATE_SHARE = 0.70
LONG_SHARE_MAX = 0.35
QUALITY_GAP_DAYS = 1


def read_json(path: str | None) -> dict[str, Any]:
    if path:
        return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    return json.loads(sys.stdin.read())


def weekday_cn(day: date) -> str:
    return WEEKDAY_ORDER[day.weekday()]


def default_weeks(race_type: str, available: int | None) -> int:
    if available:
        return max(4, available)
    return 16 if race_type == "full" else 12


def phase_of(weeks_left: int, total: int) -> str:
    """阶段按距比赛周数划分（marathon-framework 比例，落到周）。"""
    if weeks_left <= 0:
        return "race_week"
    taper = 2
    peak = max(2, round(total * 0.30))
    if weeks_left <= taper:
        return "taper"
    if weeks_left <= taper + peak:
        return "peak"
    if total <= 6:
        return "build"
    return "base" if weeks_left > total * 0.55 else "build"


def weekly_targets(start_km: float, peak_km: float, total: int) -> list[float]:
    """逐周目标跑量：base→build 沿 +10% 上限爬到 peak，每 3 周一个减量周，最后两周 taper。"""
    targets: list[float] = []
    current = start_km
    build_run = 0
    for weeks_left in range(total, 0, -1):
        phase = phase_of(weeks_left, total)
        if phase == "race_week":
            targets.append(round(peak_km * (1 - TAPER_FINAL_SHARE) * 0.8, 1))  # 比赛周含比赛，课量很小
            continue
        if phase == "taper":
            share = TAPER_PENULTIMATE_SHARE if weeks_left == 2 else TAPER_FINAL_SHARE
            targets.append(round(peak_km * share, 1))
            continue
        is_stepback = build_run >= BUILD_WEEKS_BEFORE_STEPBACK
        if is_stepback:
            # 与公布值同源：current 必须取整，否则下一步增幅按未取整值算会突破上限
            current = round(current * (1 - STEPBACK_DROP), 1)
            build_run = 0
        else:
            # 增幅取整向下，防止 round 到一位小数后突破 +10% 上限（校验器会抓）
            grown = current * (1 + WEEKLYIncrease_MAX)
            current = min(peak_km, math.floor(grown * 10) / 10)
            build_run += 1
        targets.append(round(current, 1))
    # taper 相对「实际达到的峰值」计算，不是规格峰值
    achieved_peak = max(targets)
    for i, weeks_left in enumerate(range(len(targets), 0, -1)):
        if weeks_left == 2:
            targets[i] = math.floor(achieved_peak * TAPER_PENULTIMATE_SHARE * 10) / 10
        elif weeks_left == 1:
            targets[i] = math.floor(achieved_peak * TAPER_FINAL_SHARE * 10) / 10
    return targets


def pick_quality_weekdays(fixed_slots: list[dict[str, Any]], quality_days: int) -> list[str]:
    """质量课落位：优先用运动员的固定课槽位，不足时补周四/周六。"""
    days = [s["weekday"] for s in fixed_slots if s.get("weekday") in WEEKDAY_ORDER]
    for candidate in ("周四", "周六", "周五", "周三"):
        if len(days) >= quality_days:
            break
        if candidate not in days:
            days.append(candidate)
    return days[:max(1, quality_days)]


def build_plan(spec: dict[str, Any]) -> dict[str, Any]:
    race_date = date.fromisoformat(spec["race_date"])
    race_type = str(spec.get("race_type") or "full")
    total = default_weeks(race_type, spec.get("weeks"))
    start_km = float(spec.get("start_week_km") or 30)
    peak_km = float(spec.get("peak_week_km") or min(start_km * 1.3, start_km + 30))
    fixed_slots = [s for s in (spec.get("fixed_slots") or []) if isinstance(s, dict)]
    quality_days = min(3, max(1, int(spec.get("quality_days") or (2 if race_type == "full" else 2))))
    quality_weekdays = pick_quality_weekdays(fixed_slots, quality_days)
    fixed_weekdays = {s.get("weekday") for s in fixed_slots}
    long_day = max(weekday_cn(race_date - timedelta(days=1)), "周日")

    race_week_start = race_date - timedelta(days=race_date.isoweekday() - 1)
    first_week_start = race_week_start - timedelta(weeks=total - 1)
    targets = weekly_targets(start_km, peak_km, total)

    weeks: list[dict[str, Any]] = []
    for index, target in enumerate(targets):
        week_start = first_week_start + timedelta(weeks=index)
        weeks_left = total - index
        phase = phase_of(weeks_left, total)
        days: list[dict[str, Any]] = []
        if weeks_left <= 2 or phase in ("base", "build", "peak"):
            # 近两周与全部阶段都给逐日课（周数少时远期也要能执行）
            long_km = round(min(target * LONG_SHARE_MAX, max(10.0, target * 0.30)), 1)
            quality_long_day = long_day if phase != "race_week" else weekday_cn(race_date)
            for offset in range(7):
                day = week_start + timedelta(days=offset)
                wd = weekday_cn(day)
                if day == race_date:
                    days.append(_day(day, "race", True, phase, round(42.195 if race_type == "full" else 21.0975, 1), "比赛日：按分段执行案跑", fixed=any(s.get("weekday") == wd for s in fixed_slots)))
                    continue
                if wd == quality_long_day and phase != "taper" or (phase == "taper" and wd == quality_long_day and weeks_left == 2):
                    days.append(_day(day, "long_run", False, phase, long_km, f"长距离 {long_km}km，轻松可对话"))
                    continue
                # 比赛周（phase_of 归入 taper）race 日之后的日期不得再排质量课：
                # 校验器抓过 W8 赛后次日仍排阈值（质量课间隔 1 天）。taper 末周赛前
                # 也不再加长距离（weeks_left==1 无赛前日，自然落空）。
                if wd in quality_weekdays and phase != "race_week" and day < race_date:
                    has_interval_slot = any(s.get("type") == "interval" for s in fixed_slots)
                    kind = "interval" if has_interval_slot else "threshold"
                    fixed = wd in fixed_weekdays
                    desc = "训练营间歇（可行版本见当日处方）" if fixed else "阈值触碰：2×8min，组间 3min 慢跑"
                    days.append(_day(day, kind, True, phase, round(target * 0.18, 1), desc, fixed=fixed))
                    continue
                if wd in fixed_weekdays and not any(d["date"] == day.isoformat() for d in days):
                    # 固定课日但不是质量位（如周日长距离槽）——按槽位给课
                    slot = next(s for s in fixed_slots if s.get("weekday") == wd)
                    days.append(_day(day, "easy_run", False, phase, round(target * 0.15, 1),
                                     f"固定课：{slot.get('type') or '训练'}（{slot.get('venue') or '自定'}）", fixed=True))
                    continue
                if wd == "周一":
                    days.append(_day(day, "rest", False, phase, 0.0, "休息或步行"))
                    continue
                easy = round(target * (0.14 if wd in ("周五", "周六") else 0.16), 1)
                days.append(_day(day, "easy_run", False, phase, easy, "轻松跑，可对话，心率不超过有氧上限"))
        weeks.append({
            "week_start": week_start.isoformat(),
            "phase": phase,
            "target_km": target,
            "quality_count": sum(1 for d in days if d["is_quality"]),
            "days": days,
        })
    return {
        "schema_version": "2.0",
        "race_date": race_date.isoformat(),
        "race_name": str(spec.get("race_name") or "目标比赛"),
        "race_type": race_type,
        "target": {"time_sec": spec.get("target_time_sec"), "note": str(spec.get("target_note") or "")},
        "weeks": weeks,
        "assumptions": [
            f"起点周量 {round(start_km, 1)}km，峰值 {round(peak_km, 1)}km",
            "固定课：" + ("、".join(f"{s.get('weekday')}{s.get('type') or ''}" for s in fixed_slots) or "未提供"),
            "阈值口径见 references/metrics.md 计划级阈值",
        ],
        "notes": [],
    }


def _day(day: date, session_type: str, is_quality: bool, phase: str,
         distance_km: float, description: str, fixed: bool = False) -> dict[str, Any]:
    intensity = {"easy_run": "easy", "long_run": "easy", "interval": "high",
                 "threshold": "threshold", "tempo": "threshold", "race": "race",
                 "rest": "rest", "strides": "easy"}.get(session_type, "easy")
    return {
        "date": day.isoformat(),
        "weekday": weekday_cn(day),
        "session_type": session_type,
        "is_quality": is_quality,
        "is_fixed_slot": fixed,
        "duration_min": round(distance_km * 6) if distance_km else 0,
        "distance_km": distance_km,
        "intensity": intensity,
        "description": description,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a deterministic multi-week TrainingPlan.")
    parser.add_argument("--input", help="计划输入 JSON 路径；默认 stdin")
    parser.add_argument("--validate", help="同时跑 validate_plan.py 并打印校验结果", action="store_true")
    args = parser.parse_args()
    plan = build_plan(read_json(args.input))
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if args.validate:
        import validate_plan
        result = validate_plan.validate(plan)
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
