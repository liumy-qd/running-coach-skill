#!/usr/bin/env python3
"""Generate a validated running plan backwards from race day."""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, timedelta
from itertools import combinations
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan_rules import (
    DISTANCE,
    QUALITY,
    LONG_LEAD,
    MAX_LONG,
    MAX_GROWTH,
    MAX_QUALITY_SHARE,
    TAPER,
    WEEKDAYS,
    TITLES,
    down,
    totals,
)
from validate_plan import validate

ALIASES = {
    "间歇": "interval",
    "阈值": "threshold",
    "长距离": "long_run",
    "轻松": "easy_run",
    "马配": "race_pace",
    **{v: k for k, v in TITLES.items()},
}
SPECIALTY = {
    "5k": ("interval", "threshold"),
    "10k": ("threshold", "interval"),
    "half": ("tempo", "race_pace"),
    "full": ("race_pace", "threshold"),
}


def weekday_cn(day):
    return WEEKDAYS[day.weekday()]


def weekly_targets(start, peak, count):
    targets = []
    current = start
    for i in range(count - 3):
        if i % 4 == 3:
            current = down(current * 0.78)
        else:
            current = down(min(current * (1 + MAX_GROWTH), peak))
        targets.append(current)
    return targets + [down(max(targets) * r) for r in TAPER] + [0.0]


def _day(day, session_type, is_quality, phase, distance_km, description, fixed=False):
    return {
        "date": day.isoformat(),
        "weekday": weekday_cn(day),
        "session_type": session_type,
        "is_quality": is_quality,
        "is_fixed_slot": fixed,
        "duration_min": round(distance_km * 6),
        "distance_km": distance_km,
        "intensity": ("rest" if session_type == "rest" else "high" if is_quality else "easy"),
        "description": description,
        "hard_min": 0,
    }


def assign(week, race, slots, available, requested, last_quality, reduced):
    # Never schedule make-up quality immediately before a race or across a week boundary.
    left = (race - week).days
    active = [n for n in available if n < left and slots.get(n) != "rest"]
    if left < 7:
        return {i: "easy_run" for i in active}
    fixed_hard = {i for i in active if slots.get(i) in QUALITY}
    fixed_long = [i for i in active if slots.get(i) == "long_run"]
    if len(fixed_long) > 1:
        raise ValueError("一周只能指定一个长距离课位")
    long_day = fixed_long[0] if fixed_long else next((i for i in reversed(active) if i not in slots), None)
    if long_day is None:
        raise ValueError("固定课占满可跑日，缺少长距离课位")
    candidates = [
        i
        for i in active
        if i != long_day
        and slots.get(i) not in ("easy_run", "rest")
        and (not last_quality or (week + timedelta(days=i) - last_quality).days >= 2)
        and left - i >= 2
    ]
    target = min(requested, 1) if reduced else requested
    choices = []
    for size in range(target, -1, -1):
        for c in combinations(candidates, size):
            if any(b - a < 2 for a, b in zip(c, c[1:])):
                continue
            if not reduced and not fixed_hard.issubset(c):
                continue
            score = (
                len(fixed_hard.intersection(c)),
                int(long_day - 1 not in c),
                -sum(abs(i - 1 - 2 * n) for n, i in enumerate(c)),
            )
            choices.append((score, c))
        if choices:
            break
    if not choices:
        raise ValueError("固定质量课之间或与上周间隔不足，请调整课位")
    chosen = max(choices)[1]
    result = {i: "easy_run" for i in active}
    result[long_day] = "long_run"
    for i in chosen:
        result[i] = slots.get(i, "auto")
    return result


def distribute(target, layout, long_limit):
    if not layout:
        return {}
    units = round(target * 10)
    if units < len(layout) * 5:
        raise ValueError("目标跑量不足以覆盖可跑日，请减少训练日")
    distances = {}
    if "long_run" in layout.values():
        i = next(i for i, t in layout.items() if t == "long_run")
        distances[i] = int(down(min(target * 0.30, long_limit)) * 10)
        units -= distances[i]
    others = [i for i in layout if i not in distances]
    for n, i in enumerate(others):
        distances[i] = units // len(others) + int(n < units % len(others))
    return {i: km / 10 for i, km in distances.items()}


def build_plan(spec):
    race = date.fromisoformat(spec["race_date"])
    kind = str(spec.get("race_type", "full")).lower()
    if kind not in DISTANCE:
        raise ValueError("race_type 仅支持 5k/10k/half/full")
    count = int(spec.get("weeks", {"full": 16, "half": 12, "10k": 10, "5k": 8}[kind]))
    start = float(spec.get("start_week_km", 30))
    peak = float(spec.get("peak_week_km", min(start * 1.3, start + 30)))
    target_time = int(spec.get("target_time_sec") or 0)
    requested = int(spec.get("quality_days", 2))
    if not (
        4 <= count <= 52
        and 5 <= start <= peak
        and math.isfinite(peak)
        and 0 <= requested <= 3
        and target_time >= 0
    ):
        raise ValueError("检查周期、目标时间、起始跑量、峰值和质量课数")
    race_pace = round(target_time / DISTANCE[kind]) if target_time else None
    threshold = spec.get("threshold_pace_sec_km")
    easy = int(spec.get("easy_pace_sec_km") or (float(threshold) * 1.25 if threshold else 360))
    if easy <= 0 or (threshold is not None and float(threshold) <= 0):
        raise ValueError("配速须为正数，单位秒/公里")
    slots = {}
    for slot in spec.get("fixed_slots", []):
        i = WEEKDAYS.index(slot["weekday"])
        t = ALIASES.get(slot["type"], slot["type"])
        if t not in TITLES or t == "race" or i in slots:
            raise ValueError("固定课重复或课型无效")
        slots[i] = t
    if spec.get("available_days") and any(
        WEEKDAYS[i] not in spec["available_days"] for i, v in slots.items() if v != "rest"
    ):
        raise ValueError("固定课不在可训练日内，请确认安排")
    available = sorted(
        {WEEKDAYS.index(w) for w in spec.get("available_days", WEEKDAYS[1:])}
        | {i for i, t in slots.items() if t != "rest"}
    )
    available = [i for i in available if slots.get(i) != "rest"]
    if len(available) < 3:
        raise ValueError("当前分配器至少需要三个可跑日")
    first = race - timedelta(days=race.weekday(), weeks=count - 1)
    targets = weekly_targets(start, peak, count)
    weeks = []
    notes = []
    last_quality = None
    for idx, target in enumerate(targets):
        week = first + timedelta(weeks=idx)
        left = count - idx - 1
        stepback = idx % 4 == 3 and left > 2
        phase = (
            "race_week"
            if left == 0
            else "taper"
            if left <= 2
            else "peak"
            if left <= max(3, round(count * 0.35))
            else "base"
            if idx < count * 0.30
            else "build"
        )
        layout = assign(week, race, slots, available, requested, last_quality, stepback or left <= 2)
        if not left:
            target = down(max(targets) * 0.30 * len(layout) / len(available))
        limit = MAX_LONG[kind]
        if left < LONG_LEAD[kind] or (left == LONG_LEAD[kind] and race.weekday() < max(available)):
            prior = max(
                (d["distance_km"] for w in weeks for d in w["days"] if d["session_type"] == "long_run"),
                default=0,
            )
            limit = min(limit, down(prior * 0.8) if prior else 12)
        km = distribute(target, layout, limit)
        days = []
        q = 0
        for i in range(7):
            day = week + timedelta(days=i)
            t = layout.get(i, "rest")
            if day == race:
                t = "race"
            if t == "auto":
                t = SPECIALTY[kind][q % 2]
                if (
                    kind in ("half", "full")
                    and phase in ("peak", "build")
                    and not any(x["session_type"] == "race_pace" for x in days)
                ):
                    t = "race_pace"
                elif t == "race_pace" and any(x["session_type"] == "race_pace" for x in days):
                    t = "threshold"
                if phase == "base" and t == "race_pace":
                    t = "tempo"
            length = round(DISTANCE[kind], 1) if t == "race" else km.get(i, 0)
            row = _day(day, t, t in QUALITY, phase, length, TITLES[t], i in slots)
            row["slot_type"] = slots.get(i)
            row["duration_min"] = round(length * easy / 60)
            if t == "race":
                row.update(
                    duration_min=round(target_time / 60) if target_time else None,
                    goal_pace_sec_km=race_pace,
                    intensity="race",
                    description="比赛日，按赛前确认的分段方案执行",
                )
            elif t in QUALITY:
                q += 1
                last_quality = day
                hard = min(
                    8 if stepback or left <= 2 else 20,
                    int(row["duration_min"] * 0.34),
                    int(target * easy / 60 * MAX_QUALITY_SHARE / max(requested, 1)),
                )
                if hard < 1:
                    raise ValueError("单次质量课剂量不足，请减少质量课数量或训练日")
                reps = min(hard, {"interval": 5, "threshold": 2, "tempo": 1, "race_pace": 2}[t])
                row.update(
                    hard_min=hard // reps * reps,
                    repeats=reps,
                    description=f"{TITLES[t]} {reps} 组，每组 {hard // reps} 分钟，其余轻松热身、组间慢跑和放松",
                )
                if t == "race_pace":
                    row["goal_pace_sec_km"] = race_pace
                if t == "threshold" and threshold:
                    row["reference_pace_sec_km"] = threshold
            elif t != "rest":
                row["description"] = TITLES[t] + "，可对话，以当日状态为准"
            days.append(row)
        if q < requested and left > 2 and not stepback:
            notes.append(f"第{idx + 1}周因间隔或可跑日限制降至{q}次质量课")
        weeks.append(
            {
                "week_start": week.isoformat(),
                "phase": phase,
                "stepback": stepback,
                "target_km": target,
                "days": days,
                **totals(days),
            }
        )
    return {
        "schema_version": "2.0",
        "race_date": race.isoformat(),
        "race_name": spec.get("race_name") or "目标比赛",
        "race_type": kind,
        "target": {
            "time_sec": target_time or None,
            "pace_sec_km": race_pace,
            "note": spec.get("target_note", ""),
        },
        "start_week_km": start,
        "weeks": weeks,
        "notes": notes,
        "assumptions": [
            f"起点周量 {start:g}km，实际训练峰值 {max(targets):g}km",
            f"训练时长按轻松配速 {easy} 秒/公里估算，比赛单列，目标配速不代表当前能力",
        ],
    }


def generate(spec):
    plan = build_plan(spec)
    check = validate(plan)
    return {**check, "plan": plan if check["valid"] else None}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input")
    parser.add_argument("--validate", action="store_true", help="同时打印校验报告，默认也会校验")
    args = parser.parse_args()
    try:
        result = generate(json.loads(Path(args.input).read_text() if args.input else sys.stdin.read()))
    except (ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    plan = result.pop("plan")
    if args.validate or not plan:
        print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
    if not plan:
        return 1
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
