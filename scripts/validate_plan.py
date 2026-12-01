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

# metrics.md「计划级阈值」
WEEKLY_INCREASE_MAX = 0.10
STEPBACK_DROP_MIN, STEPBACK_DROP_MAX = 0.15, 0.30
TAPER_MIN, TAPER_MAX = 0.55, 0.70
QUALITY_GAP_DAYS = 1
QUALITY_PER_WEEK_MAX = 3
LONG_SHARE_MAX = 0.35
LONG_RUN_MIN_WEEKS_BEFORE_RACE = {"full": 4, "half": 3}

_RECOVERY_TYPES = {"rest", "recovery"}
_QUALITY_TYPES = {"interval", "threshold", "tempo", "race_pace", "race"}


def read_plan(path: str | None) -> dict[str, Any]:
    if path:
        return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    return json.loads(sys.stdin.read())


def _quality_days(week: dict[str, Any]) -> list[str]:
    return [d["date"] for d in week.get("days") or []
            if d.get("is_quality") or d.get("session_type") in _QUALITY_TYPES]


def _long_days(week: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in week.get("days") or [] if d.get("session_type") == "long_run"]


def validate(plan: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    weeks = plan.get("weeks") or []
    if not weeks:
        return {"schema_version": "2.0", "valid": False, "errors": ["weeks 为空"], "warnings": []}
    race_date = date.fromisoformat(plan["race_date"])

    # 1) 周量增幅：逐个递增周 ≤ +10%；减量周落在 -15%~-30%（相对前一周）
    prev_km: float | None = None
    consecutive_build = 0
    for i, week in enumerate(weeks):
        km = float(week.get("target_km") or 0)
        phase = week.get("phase")
        if prev_km is not None and prev_km > 0:
            change = (km - prev_km) / prev_km
            if phase in ("taper", "race_week"):
                if not (TAPER_MIN <= km / max(1.0, _peak_so_far(weeks[:i])) <= TAPER_MAX) and phase == "taper":
                    warnings.append(
                        f"W{i + 1} taper 量为峰值周 {_peak_so_far(weeks[:i])}km 的 "
                        f"{km / max(1.0, _peak_so_far(weeks[:i])):.0%}，参考区间 {TAPER_MIN:.0%}-{TAPER_MAX:.0%}")
                consecutive_build = 0
            elif change > WEEKLY_INCREASE_MAX + 1e-9:
                errors.append(
                    f"W{i + 1} 周量增幅 {change:+.0%}，超过上限 +{WEEKLY_INCREASE_MAX:.0%}（{prev_km} → {km}km）")
                consecutive_build += 1
            elif change < 0:
                if not (-STEPBACK_DROP_MAX <= change <= -STEPBACK_DROP_MIN) and phase == "build":
                    warnings.append(
                        f"W{i + 1} 降量 {change:+.0%}，不在减量周参考区间 -{STEPBACK_DROP_MIN:.0%}~-{STEPBACK_DROP_MAX:.0%}")
                consecutive_build = 0
            else:
                consecutive_build += 1
        if consecutive_build > 3:
            errors.append(f"W1-W{i + 1} 连续递增超过 3 周没有减量周")
            consecutive_build = 0
        prev_km = km

    # 2) 质量课：每周数量上限 + 相邻间隔 ≥1 天
    for i, week in enumerate(weeks):
        qdays = sorted(_quality_days(week))
        if len(qdays) > QUALITY_PER_WEEK_MAX:
            errors.append(f"W{i + 1} 有 {len(qdays)} 个质量课，上限 {QUALITY_PER_WEEK_MAX}")
        for a, b in zip(qdays, qdays[1:]):
            gap = (date.fromisoformat(b) - date.fromisoformat(a)).days
            if gap <= QUALITY_GAP_DAYS:
                errors.append(f"W{i + 1} 质量课间隔只有 {gap} 天（{a} → {b}），至少隔 1 天")

    # 3) 长距离：占比 ≤35%；最长跑距比赛 ≥3/4 周
    race_type = plan.get("race_type") or "full"
    need_weeks = LONG_RUN_MIN_WEEKS_BEFORE_RACE.get(race_type, 3)
    longest: tuple[int, float] | None = None
    for i, week in enumerate(weeks):
        week_km = float(week.get("target_km") or 0)
        for d in _long_days(week):
            km = float(d.get("distance_km") or 0)
            if week_km > 0 and km / week_km > LONG_SHARE_MAX + 1e-9:
                errors.append(
                    f"W{i + 1} 长距离 {km}km 占周量 {km / week_km:.0%}，超过 {LONG_SHARE_MAX:.0%}")
            if longest is None or km > longest[1]:
                longest = (i, km)
    if longest and longest[1] >= 20:
        longest_week_start = date.fromisoformat(weeks[longest[0]]["week_start"])
        weeks_before = (race_week_start_of(race_date) - longest_week_start).days // 7
        if weeks_before < need_weeks - 1:
            errors.append(
                f"最长跑（{longest[1]}km，W{longest[0] + 1}）距比赛仅 {weeks_before} 周，"
                f"{race_type} 需 ≥{need_weeks} 周")

    # 4) 比赛日在计划里且标记为 race
    race_in_plan = any(
        d.get("session_type") == "race" and d.get("date") == race_date.isoformat()
        for week in weeks for d in week.get("days") or []
    )
    if not race_in_plan:
        errors.append(f"计划里没有 {race_date.isoformat()} 的 race 课（比赛日必须在计划内）")

    return {
        "schema_version": "2.0",
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
    }


def race_week_start_of(race_date: date) -> date:
    return race_date - timedelta(days=race_date.isoweekday() - 1)


def _peak_so_far(weeks: list[dict[str, Any]]) -> float:
    return max((float(w.get("target_km") or 0) for w in weeks), default=0.0)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a TrainingPlan against plan-level thresholds.")
    parser.add_argument("--input", help="TrainingPlan JSON 路径；默认 stdin")
    args = parser.parse_args()
    result = validate(read_plan(args.input))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
