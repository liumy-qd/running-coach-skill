"""Source-specific longitudinal evidence and conditional race scenarios."""

from __future__ import annotations

from datetime import date, timedelta
from statistics import median

from build_athlete_context import is_run, is_quality, as_float, training_window
from plan_rules import DISTANCE


def pace(row):
    value = as_float(row.get("avg_pace_sec_km"))
    if value and value > 0:
        return value
    km = as_float(row.get("distance_km"))
    minutes = as_float(row.get("duration_min"))
    if km and minutes and min(km, minutes) > 0:
        return minutes * 60 / km
    return None


def comparison(old, new):
    def summarize(rows):
        return {"n": len(rows), "median": round(median(rows), 2) if rows else None}

    supported = min(len(old), len(new)) >= 2
    return {
        "previous": summarize(old),
        "current": summarize(new),
        "delta": round(median(new) - median(old), 2) if supported else None,
        "status": "observed" if supported else "insufficient_data",
    }


def abilities(context, records=()):
    anchor = date.fromisoformat(context["coverage"]["as_of"])
    origin = context["baselines"]["source"]
    all_runs = [r for r in context["training_history"]["activities"] if is_run(r)]

    def period(day):
        return (anchor - date.fromisoformat(day)).days // 28

    groups = [[r for r in all_runs if period(r["date"]) == n] for n in (1, 0)]

    def compare(fn):
        return comparison(*[[v for r in group for v in [fn(r)] if v is not None] for group in groups])

    def hr(r):
        return as_float(r.get("avg_hr"))

    def aerobic(r):
        return (
            not is_quality(r)
            and hr(r)
            and pace(r)
            and r.get("sport_type") not in (102, "102", "trail_running", "trail_run", "trail", "越野跑")
        )

    hrs = [hr(r) for group in groups for r in group if aerobic(r)]
    center = median(hrs) if hrs else None
    easy = compare(lambda r: pace(r) if aerobic(r) and abs(hr(r) - center) <= 3 else None)
    easy["reference_hr_bpm"] = center
    threshold = compare(
        lambda r: as_float(r.get("work_pace_sec_km")) if r.get("session_type") == "threshold" else None
    )
    speed = compare(
        lambda r: as_float(r.get("work_pace_sec_km")) if r.get("session_type") == "interval" else None
    )
    endurance = compare(
        lambda r: as_float(r.get("drift_bpm")) if (as_float(r.get("distance_km")) or 0) >= 18 else None
    )
    history = {
        r["date"]: r
        for r in records
        if r.get("record_type") == "daily_check"
        and (not r.get("sources") or origin in r["sources"])
        and period(r["date"]) in (0, 1)
    }

    def next_score(r):
        day = (date.fromisoformat(r["date"]) + timedelta(days=1)).isoformat()
        recovery = history.get(day, {}).get("recovery") or {}
        if origin == "garmin":
            scale = context["current_state"]["recovery"].get("source")
            if not scale or recovery.get("source") != scale:
                return None
        return as_float(recovery.get("percent")) if is_quality(r) else None

    recovery = compare(next_score)
    tolerance = []
    for back in range(7, -1, -1):
        end = anchor - timedelta(weeks=back)
        start = end - timedelta(days=6)
        rows = [r for r in all_runs if start.isoformat() <= r["date"] <= end.isoformat()]
        scores = [
            r.get("feedback", {}) for d, r in history.items() if start.isoformat() <= d <= end.isoformat()
        ]
        w = training_window(rows)
        tolerance.append(
            {
                "start": start.isoformat(),
                "km": w["total_distance_km"] if rows else None,
                "quality": w["quality_count"] if rows else None,
                "pain_max": max(
                    (
                        as_float(s["pain_score"])
                        for s in scores
                        if as_float(s.get("pain_score")) is not None
                    ),
                    default=None,
                ),
                "fatigue_max": max(
                    (
                        as_float(s["fatigue_score"])
                        for s in scores
                        if as_float(s.get("fatigue_score")) is not None
                    ),
                    default=None,
                ),
            }
        )
    return {
        "source": origin,
        "as_of": anchor.isoformat(),
        "window_days": 28,
        "aerobic_pace_sec_km": easy,
        "threshold_work_sec_km": threshold,
        "interval_work_sec_km": speed,
        "long_drift_bpm": endurance,
        "after_quality_recovery": recovery,
        "weekly_tolerance": tolerance,
        "training_summary": [training_window(g) for g in groups],
        "limitations": [
            "仅比较同一来源的观测，训练、天气和路线差异会影响结果。",
            "每窗少于两次不报变化，周记录缺失不视为零跑量。",
        ],
    }


def race_outlook(context, spec, analysis=None):
    kind = spec["race_type"].lower()
    distance = DISTANCE[kind]
    target = spec.get("target_time_sec")
    samples = []
    long_runs = []
    for row in context["training_history"]["activities"]:
        if not is_run(row):
            continue
        km = as_float(row.get("distance_km")) or 0
        if km >= distance * 0.70:
            long_runs.append(row["date"])
        elapsed = as_float(row.get("elapsed_sec"))
        if not elapsed and as_float(row.get("duration_min")) and row.get("duration_basis") == "elapsed":
            elapsed = float(row["duration_min"]) * 60
        if (
            elapsed
            and elapsed > 0
            and abs(km - distance) <= distance * 0.015
            and row.get("session_type") in ("race", "time_trial")
        ):
            samples.append({"date": row["date"], "seconds": round(elapsed * distance / km)})
    seconds = [s["seconds"] for s in samples]
    usable = len(set(s["date"] for s in samples)) >= 2
    forecast = None
    if usable:
        forecast = {
            "median_sec": round(median(seconds)),
            "range_sec": [min(seconds), max(seconds)],
            "goal_gap_sec": round(median(seconds) - target) if target else None,
            "method": "最近 90 天同距离比赛或计时测试的个人观测范围，无概率含义",
        }
    analysis = analysis or {}
    missing = []
    if not usable:
        missing.append("缺少两天以上可比的同距离完赛或计时测试")
    for key, label in (("weather", "天气"), ("course", "赛道"), ("fueling", "补给演练")):
        if not spec.get(key):
            missing.append(label)
    scenarios = []
    reference = forecast["median_sec"] if forecast else target
    if reference:
        if not 0 < reference or (target is not None and target <= 0):
            raise ValueError("目标时间无效")
        # No generic weather penalty: only apply explicit user-supplied delays.
        options = spec.get("scenarios") or [
            {"name": "目标试算" if target else "近期中位", "time_sec": target or reference},
            {
                "name": "保守试算",
                "time_sec": max(seconds + [reference, target or 0]),
                "extra_sec_per_km": 5,
            },
        ]
        for opt in options:
            base = float(opt.get("time_sec", reference)) / distance
            delay = float(opt.get("extra_sec_per_km", 0))
            stops = float(opt.get("stop_seconds", 0))
            if base <= 0 or delay < 0 or stops < 0:
                raise ValueError("情景参数无效")
            segments = opt.get("segments", [])
            stations = opt.get("stations", [])
            for part in segments:
                if not 0 <= part["from_km"] < part["to_km"] <= distance or part["extra_sec_per_km"] < 0:
                    raise ValueError("赛道分段范围或附加用时无效")
            for station in stations:
                if not 0 < station["km"] <= distance or station["seconds"] < 0:
                    raise ValueError("补给站位置或用时无效")
            splits = []
            at = 0
            while at < distance:
                at = min(distance, at + (1 if distance <= 10 else 5))
                local_delay = sum(
                    max(0, min(at, s["to_km"]) - s["from_km"]) * s["extra_sec_per_km"] for s in segments
                )
                station_delay = sum(s["seconds"] for s in stations if s["km"] <= at)
                splits.append(
                    {
                        "km": at,
                        "elapsed_sec": round(
                            at * (base + delay) + stops * at / distance + local_delay + station_delay
                        ),
                    }
                )
            scenarios.append(
                {
                    "name": opt["name"],
                    "pace_sec_km": round(base + delay, 1),
                    "stop_budget_sec": stops + sum(s["seconds"] for s in stations),
                    "segments": segments,
                    "stations": stations,
                    "splits": splits,
                }
            )
    return {
        "race_type": kind,
        "forecast": forecast,
        "evidence": samples,
        "endurance_dates": long_runs,
        "missing": missing,
        "assumptions": {k: spec.get(k) for k in ("course", "weather", "fueling")},
        "scenarios": scenarios,
        "scenarios_only": True,
        "slowdown": analysis.get("slowdown_episodes"),
        "drift": analysis.get("drift"),
        "checkpoint": "优先补充同距离测试或近期赛事净计时" if not usable else "对照近期配速进行专项课验证",
        "execution": "比赛日重新晨检，遇到停止信号立即停止。掉速位置仅为观测，不推断原因。",
    }
