#!/usr/bin/env python3
"""Generate a race countdown or a rolling four-week training plan."""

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
    DIRECTIONS,
    STRATEGIES,
    ROLLING_WEEKS,
    LOW_FREQUENCY,
    MIN_UNITS,
    MAX_QUALITY,
    MAX_LONG_SHARE,
    minute_limit,
    quality_limit,
    start_factor,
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


def assign(week, race, slots, active, long_day, requested, last_quality, reduced, partial):
    result = {i: "easy_run" for i in active}
    if race and (race - week).days < 7:
        return result
    if long_day in active and len(active) >= LOW_FREQUENCY:
        result[long_day] = "long_run"
    fixed_hard = {i for i in active if slots.get(i) in QUALITY}
    candidates = [
        i
        for i in active
        if i != long_day
        and slots.get(i) != "easy_run"
        and (not last_quality or (week + timedelta(days=i) - last_quality).days >= 2)
        and (not race or (race - week).days - i >= 2)
        # Leave room for a mandatory slot next Monday.
        and not (i == 6 and slots.get(0) in QUALITY)
    ]
    target = min(requested, 1) if reduced or len(active) <= LOW_FREQUENCY else requested
    if partial:
        target = min(target, len(fixed_hard)) if len(active) >= LOW_FREQUENCY else 0
    choices = []
    for size in range(target, -1, -1):
        for c in combinations(candidates, size):
            if any(b - a < 2 for a, b in zip(c, c[1:])):
                continue
            if not (reduced or partial) and not fixed_hard.issubset(c):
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
    for i in max(choices)[1]:
        result[i] = slots.get(i, "auto")
    return result


def distribute(target, layout, long_limit, caps, share):
    """Allocate tenths of a km. Only shrink the budget; never pad the denominator."""
    if not layout:
        return {}
    budget = round(target * 10)
    long = next((i for i, t in layout.items() if t == "long_run"), None)
    limits = {i: min(budget, caps[i]) for i in layout}
    if long is not None:
        limits[long] = min(limits[long], round(down(long_limit) * 10))
        # Every run is bounded by the longest. Recompute its share each time
        # a time limit forces the weekly denominator down.
        while budget:
            upper = min(limits[long], math.floor(budget * MAX_LONG_SHARE + 1e-8))
            feasible = sum(min(v, upper) for v in limits.values())
            if feasible >= budget:
                break
            budget = feasible
    budget = min(budget, sum(limits.values()))
    if budget < len(layout) * MIN_UNITS or min(limits.values()) < MIN_UNITS:
        raise ValueError("跑量或可用时长不足以覆盖训练日和长跑占比，请调整课位或时长")
    units = {}
    if long is not None:
        # Smallest feasible longest run, with the strategy preference as a floor.
        upper = min(upper, budget - MIN_UNITS * (len(layout) - 1))
        length = max(MIN_UNITS, min(upper, math.floor(budget * share + 1e-8)))
        while sum(min(v, length) for v in limits.values()) < budget:
            if length >= upper:
                raise ValueError("最低剂量与长跑占比冲突，请调整跑量或训练日")
            length += 1
        units[long] = length
        budget -= length
        limits.pop(long)
        limits = {i: min(v, length) for i, v in limits.items()}
    # Fill short time slots first, then divide the remainder evenly.
    for n, i in enumerate(sorted(limits, key=limits.get)):
        remaining = len(limits) - n
        units[i] = min(limits[i], (budget + remaining - 1) // remaining)
        budget -= units[i]
    return {i: km / 10 for i, km in units.items()}


def schedule(spec, easy, mode, strategy):
    slots = {}
    for slot in spec.get("fixed_slots", []):
        i = WEEKDAYS.index(slot["weekday"])
        t = ALIASES.get(slot["type"], slot["type"])
        if t not in TITLES or t == "race" or i in slots or (mode != "race" and t == "race_pace"):
            raise ValueError("固定课重复或课型无效")
        slots[i] = t
    days = spec.get("available_days")
    available = {WEEKDAYS.index(w) for w in (WEEKDAYS[1:] if days is None else days)}
    fixed = {i for i, t in slots.items() if t != "rest"}
    if days is None:
        available.update(fixed)
    if not fixed.issubset(available):
        raise ValueError("固定课不在可训练日内，请确认安排")
    available = sorted(i for i in available if slots.get(i) != "rest")
    if len(available) < LOW_FREQUENCY:
        raise ValueError("长跑占比限制要求至少三个可跑日")
    weekday = minute_limit(spec.get("weekday_minutes"))
    weekend = minute_limit(spec.get("weekend_minutes"))
    caps = {}
    for i in available:
        minutes = weekday if i < 5 else weekend
        caps[i] = minutes * 600 // easy if minutes else math.inf
    longs = {i for i, t in slots.items() if t == "long_run"}
    if spec.get("long_day"):
        longs.add(WEEKDAYS.index(spec["long_day"]))
    if len(longs) > 1:
        raise ValueError("长跑日与固定长距离课冲突")
    free = [i for i in available if i not in slots]
    long_day = next(iter(longs)) if longs else max(free, key=lambda i: (caps[i], i), default=None)
    if long_day not in available or slots.get(long_day, "long_run") != "long_run":
        raise ValueError("长跑日不可用或与固定课冲突")
    hard = sum(t in QUALITY for t in slots.values())
    default = 2 if mode == "race" else 1
    if len(available) == LOW_FREQUENCY or strategy in ("foundation", "recovery") or mode == "restart":
        default = 0
    requested = spec.get("quality_days", max(default, hard))
    if type(requested) is not int or not 0 <= requested <= MAX_QUALITY:
        raise ValueError("质量课数须为 0 到 3 的整数")
    requested = min(requested, quality_limit(mode, strategy, len(available)))
    if hard > requested:
        raise ValueError("固定质量课超过频次或策略限制，三跑至多一次质量课")
    return slots, available, caps, long_day, requested


def period(spec, mode):
    start = date.fromisoformat(spec["start_date"]) if spec.get("start_date") else None
    if mode != "race":
        if not start or spec.get("race_date") or spec.get("weeks", ROLLING_WEEKS) != ROLLING_WEEKS:
            raise ValueError("非赛事计划需 start_date、留空 race_date，周期固定四周")
        return None, "", ROLLING_WEEKS, start - timedelta(days=start.weekday()), start
    race = date.fromisoformat(spec["race_date"])
    kind = str(spec.get("race_type", "full")).lower()
    if kind not in DISTANCE:
        raise ValueError("race_type 仅支持 5k/10k/half/full")
    count = int(spec.get("weeks", {"full": 16, "half": 12, "10k": 10, "5k": 8}[kind]))
    if not 4 <= count <= 52:
        raise ValueError("计划应覆盖 4 到 52 周")
    first = race - timedelta(days=race.weekday(), weeks=count - 1)
    start = max(first, start or first)
    skipped = (start - first).days // 7
    if count - skipped < 4:
        raise ValueError("从起始日到比赛不足四个自然周，请调整周期")
    return race, kind, count - skipped, first + timedelta(weeks=skipped), start


def build_plan(spec):
    mode = spec.get("mode", "race")
    strategy = spec.get("strategy", "balanced")
    if mode not in (*DIRECTIONS, "race") or strategy not in STRATEGIES:
        raise ValueError("不支持的训练模式或策略")
    race, kind, count, first, start_date = period(spec, mode)
    start = float(spec.get("start_week_km", 30))
    peak = float(spec.get("peak_week_km", min(start * 1.3, start + 30))) if race else start
    target_time = int(spec.get("target_time_sec") or 0) if race else 0
    if not (5 <= start <= peak and math.isfinite(peak) and target_time >= 0):
        raise ValueError("检查目标时间、起始跑量和峰值")
    race_pace = round(target_time / DISTANCE[kind]) if target_time else None
    threshold = spec.get("threshold_pace_sec_km")
    if threshold is not None and not 0 < float(threshold) < math.inf:
        raise ValueError("阈值配速须为正数，单位秒/公里")
    easy = spec.get("easy_pace_sec_km")
    easy = int(easy if easy is not None else (float(threshold) * 1.25 if threshold else 360))
    if easy <= 0:
        raise ValueError("配速须为正数，单位秒/公里")
    slots, available, caps, long_day, requested = schedule(spec, easy, mode, strategy)
    share = {"foundation": 0.28, "balanced": 0.30, "endurance": 0.34, "recovery": 0.26}[strategy]
    weeks = []
    notes = []
    if len(available) == LOW_FREQUENCY:
        notes.append("每周3跑受限：至多一次质量课，长跑占比不超过35%，三次距离会接近或并列。")
    if spec.get("quality_days", 0) > requested:
        notes.append(f"按频次与策略限制，每周最多{requested}次训练质量课。")
    transition = bool(spec.get("transition_week"))
    factor = start_factor(mode, strategy)
    if transition:
        factor = min(factor, start_factor(mode, "recovery"))
        notes.append("首周仅轻松跑，之后的专项安排需在恢复后复核。")
    # Recover from an achievable week, not a mileage goal already beyond the time budget.
    feasible_start = start
    if factor < 1:
        template = {i: "long_run" if i == long_day else "easy_run" for i in available}
        feasible_start = round(sum(distribute(start, template, MAX_LONG.get(kind, MAX_LONG["full"]), caps, share).values()), 1)
        if feasible_start < start:
            notes.append(f"受可用时长和长跑占比限制，按可执行周量 {feasible_start:g} 公里再减量。")
    current = down(feasible_start * factor)
    if factor < 1:
        notes.append(f"恢复期按起点周量的{factor:.0%}起步，暂不安排质量训练。")
    achieved = 0
    last_quality = None
    for idx in range(count):
        week = first + timedelta(weeks=idx)
        left = count - idx - 1
        partial = week < start_date
        taper = bool(race and left <= 2)
        stepback = idx % 4 == 3 and not taper
        phase = (
            mode
            if not race
            else "race_week"
            if left == 0
            else "taper"
            if taper
            else "peak"
            if left <= max(3, round(count * 0.35))
            else "base"
            if idx < count * 0.30
            else "build"
        )
        active = [
            i
            for i in available
            if week + timedelta(days=i) >= start_date and (not race or week + timedelta(days=i) < race)
        ]
        limit = MAX_LONG.get(kind, MAX_LONG["full"])
        if race and (race - (week + timedelta(days=long_day))).days < LONG_LEAD[kind] * 7:
            prior = max(
                (d["distance_km"] for w in weeks for d in w["days"] if d["session_type"] == "long_run"),
                default=0,
            )
            limit = min(limit, down(prior * 0.8) if prior else 12)
        if transition and not idx:
            target = current
        elif taper:
            target = down(achieved * (TAPER[2 - left] if left else 0.30 * len(active) / len(available)))
        elif stepback:
            target = down(current * 0.78)
        elif race and strategy != "recovery":
            target = down(min(current * (1 + MAX_GROWTH), peak))
        elif idx and mode in ("base", "restart") and strategy != "recovery":
            target = down(min(current * 1.05, start * (1.10 if mode == "base" else 1)))
        else:
            target = current
        # Compute the feasible full week before clipping elapsed dates. This
        # reference, not the truncated sum, governs next week's growth.
        full = {i: "long_run" if i == long_day else "easy_run" for i in available}
        km = distribute(
            target, {i: "easy_run" for i in active} if phase == "race_week" else full, limit, caps, share
        )
        feasible = round(sum(km.values()), 1)
        if not taper and idx and feasible < current and not stepback:
            stepback = True
            km = distribute(min(feasible, down(current * 0.78)), full, limit, caps, share)
            feasible = round(sum(km.values()), 1)
        if feasible < target:
            notes.append(f"第{idx + 1}周因时长或长跑上限下调至{feasible:g}公里。")
        if not taper:
            if idx and feasible < current * 0.70 - 1e-8:
                raise ValueError("长跑或时长限制导致减量过大，请降低起始周量或调整训练日")
            current = feasible
        layout = assign(
            week, race, slots, active, long_day, requested, last_quality, stepback or taper, partial
        )
        if transition and not idx:
            layout = {i: "easy_run" for i in active}
        if partial:
            remaining = {i: round(km[i] * 10) for i in active}
            km = distribute(sum(remaining.values()) / 10, layout, limit, remaining, share)
            notes.append("首周仅保留起始日起的可用训练日，不补跑；不足三跑时固定长跑和质量课改轻松。")
        target = round(sum(km.values()), 1)
        if not taper:
            achieved = max(achieved, target)
        elif left and target < 0.55 * achieved - 0.1:
            raise ValueError("时长或长跑上限无法满足赛前减量范围，请降低起始周量")
        days = []
        q = 0
        for i in range(7):
            day = week + timedelta(days=i)
            t = layout.get(i, "rest")
            if day == race:
                t = "race"
            if t == "auto":
                if strategy == "endurance":
                    t = "tempo"
                elif strategy == "foundation":
                    t = "threshold"
                elif not race:
                    t = ("threshold", "tempo")[q % 2]
                else:
                    t = SPECIALTY[kind][q % 2]
                    has_pace = any(x["session_type"] == "race_pace" for x in days)
                    if kind in ("half", "full") and phase in ("peak", "build") and not has_pace:
                        t = "race_pace"
                    elif t == "race_pace" and has_pace:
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
                    8 if stepback or taper else 20,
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
        if q < requested and not taper and not stepback:
            notes.append(f"第{idx + 1}周因间隔或可跑日限制降至{q}次质量课")
        weeks.append(
            {
                "week_start": week.isoformat(),
                "phase": phase,
                "stepback": stepback,
                "target_km": target,
                **({"full_week_km": feasible} if partial else {}),
                "days": days,
                **totals(days),
            }
        )
    fixed = [{"weekday": WEEKDAYS[i], "type": t} for i, t in sorted(slots.items())]
    plan = {
        "schema_version": "2.0",
        "mode": mode,
        "strategy": strategy,
        "transition_week": transition,
        "start_date": start_date.isoformat(),
        "end_date": (first + timedelta(weeks=count, days=-1)).isoformat(),
        "race_date": race.isoformat() if race else None,
        "race_name": (spec.get("race_name") or "目标比赛") if race else DIRECTIONS[mode],
        "race_type": kind,
        "target": {
            "time_sec": target_time or None,
            "pace_sec_km": race_pace,
            "note": spec.get("target_note", ""),
        }
        if race
        else {},
        "start_week_km": start,
        "easy_pace_sec_km": easy,
        "quality_days": requested,
        "available_days": [WEEKDAYS[i] for i in available],
        "fixed_slots": fixed,
        "fixed": fixed,
        "long_day": WEEKDAYS[long_day],
        "weekday_minutes": spec.get("weekday_minutes"),
        "weekend_minutes": spec.get("weekend_minutes"),
        "weeks": weeks,
        "notes": notes,
        "assumptions": [
            f"起点周量 {start:g}km，实际训练峰值 {achieved:g}km",
            f"训练时长按轻松配速 {easy} 秒/公里估算"
            + ("，比赛单列，目标配速不代表当前能力" if race else ""),
        ],
    }
    check = validate(plan)
    if not check["valid"]:
        raise ValueError("；".join(check["errors"]))
    return plan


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
