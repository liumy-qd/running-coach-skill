#!/usr/bin/env python3
"""Build a compact, versioned AthleteContext from a structured COROS bundle."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any


def read_json(path: str | None) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8") if path else sys.stdin.read()
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("bundle must be a JSON object")
    return value


def records(bundle: dict[str, Any], *names: str) -> list[dict[str, Any]]:
    for name in names:
        value = bundle.get(name)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = value.get("records") or value.get("data")
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
    return []


def chronological(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: date_key(row) or "")


def as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def values(rows: list[dict[str, Any]], *keys: str) -> list[float]:
    result: list[float] = []
    for row in rows:
        for key in keys:
            number = as_float(row.get(key))
            if number is not None:
                result.append(number)
                break
    return result


def summarize_metric(rows: list[dict[str, Any]], *keys: str) -> dict[str, Any]:
    nums = values(rows, *keys)
    if not nums:
        return {"sample_count": 0, "median": None, "min": None, "max": None}
    return {"sample_count": len(nums), "median": round(median(nums), 2), "min": min(nums), "max": max(nums)}


def date_key(row: dict[str, Any]) -> str | None:
    for key in ("date", "metricDate", "day", "startDate"):
        value = row.get(key)
        if value:
            return str(value)[:10]
    return None


def trend(rows: list[dict[str, Any]], *keys: str) -> str:
    dated = [(date_key(row), values([row], *keys)[0] if values([row], *keys) else None) for row in rows]
    nums = [item[1] for item in dated if item[1] is not None]
    if len(nums) < 3:
        return "insufficient_data"
    half = max(1, len(nums) // 2)
    delta = median(nums[-half:]) - median(nums[:half])
    scale = max(abs(median(nums[:half])), 1.0)
    if abs(delta) <= scale * 0.03:
        return "stable"
    return "rising" if delta > 0 else "falling"


def coverage(
    bundle: dict[str, Any], health: list[dict[str, Any]], activities: list[dict[str, Any]]
) -> dict[str, Any]:
    required = {
        "sleep": bool(records(bundle, "sleep", "sleep_data")),
        "sleep_hrv": bool(records(bundle, "sleep_hrv", "hrv", "hrv_data")),
        "resting_hr": bool(records(bundle, "resting_hr", "resting_heart_rate")),
        "stress": bool(records(bundle, "stress", "stress_data")),
        "recovery": bool(bundle.get("recovery") or bundle.get("recovery_status")),
        "training_load": bool(records(bundle, "training_load", "training_load_data")),
        "activities": bool(activities),
    }
    present = [key for key, found in required.items() if found]
    missing = [key for key, found in required.items() if not found]
    score = round(len(present) / len(required), 2)
    level = "high" if score >= 0.75 else "medium" if score >= 0.5 else "low"
    stale = list(bundle.get("stale") or []) if isinstance(bundle.get("stale"), list) else []
    conflicts = list(bundle.get("conflicts") or []) if isinstance(bundle.get("conflicts"), list) else []
    return {
        "level": level,
        "score": score,
        "present": present,
        "missing": missing,
        "stale": stale,
        "conflicts": conflicts,
    }


# 数据缺失分级（语义见 references/metrics.md「数据缺失分级」）：
# 活动记录缺失 → readiness 保守降档；负荷比缺失但活动记录在 → 走替代评估，仅信息提示；
# 被动恢复指标缺失 → 仅信息提示，不压档。
DECISION_CRITICAL = ("activities",)
PASSIVE_METRICS = ("sleep", "sleep_hrv", "resting_hr", "stress", "recovery")

# 恢复度 90-95% 且无其他负面信号时不因这一项降档：脚本本来就不为 [50,90) 打标，
# 这里锁住「90 以上不打标」，防止将来有人把阈值收紧到 95。
RECOVERY_FLAG_BELOW = 50
QUALITY_COVERAGE_MIN = 0.65


def apply_calibration_rules(flags: list[dict[str, str]]) -> list[dict[str, str]]:
    """metrics.md「门控校准规则」的脚本实现，防门控过于保守（保守会累积成训练不足）。

    - 连锁信号只计一次：短睡同源引起的 HRV/RHR 偏移降为提示。不改变灯色
      （V2 任一 medium 即 yellow），但模型看到的负面信号从三条变一条，不再堆叠复述。
    - RHR 噪声去权：静息心率升高单独出现（无 HRV 或短睡佐证）按噪声处理只提示；
      已知酒精或跨时区当日同理。有 HRV 佐证时保持 medium（两处独立偏移是真信号）。
    顺序：先连锁去重，再做 RHR 去权（连锁已降为 low 的不再重复处理）。"""
    codes = {flag["code"] for flag in flags}
    sleep_short = "sleep_short" in codes
    for flag in flags:
        if sleep_short and flag["code"] in {"hrv_below_baseline", "resting_hr_elevated"}:
            flag["severity"] = "low"
            flag["detail"] += "（与短睡同源，按一条信号计）"
        elif (
            flag["code"] == "resting_hr_elevated" and "hrv_below_baseline" not in codes and not sleep_short
        ):
            flag["severity"] = "low"
            flag["detail"] += "（无 HRV/睡眠佐证，按噪声处理；昨日有酒精或跨时区飞行时可直接去权）"
    return flags


RUN_TYPES = {
    "100",
    "101",
    "102",
    "103",
    "run",
    "running",
    "trail_run",
    "trail_running",
    "track_running",
    "treadmill_running",
    "indoor_running",
    "track_run",
    "road_running",
    "virtual_run",
}
QUALITY = {"threshold", "tempo", "race_pace", "race", "interval", "workout", "间歇", "比赛", "阈值"}
METRICS = {
    "sleep": ("duration_hours", "sleep_hours", "mainSleepDuration"),
    "hrv": ("average_hrv", "avgHrv", "hrv"),
    "resting_hr": ("resting_hr", "restingHeartRate", "rhr"),
    "stress": ("stress", "average_stress", "avgStress"),
    "training_load": ("load_ratio", "loadRatio"),
}


def is_run(row):
    kind = row.get("sport_type", row.get("sportType", "run"))
    return str(kind).lower() in RUN_TYPES


def is_quality(row):
    return bool(
        row.get("is_quality")
        or row.get("session_type", row.get("type")) in QUALITY
        or row.get("intensity") in {"hard", "high", "threshold", "interval", "race"}
    )


def race_days(bundle, profile, tz):
    """目标赛事日集合。比赛场次不是训练结构失衡：比赛周的总跑量天然被一场比赛主导，
    所以「最长跑占比」标记在赛事当天不成立（2026-12 线上：半马后黄灯一直挂到窗口滑出）。"""
    entries = []
    for holder in (bundle, profile):
        if not isinstance(holder, dict):
            continue
        for key in ("goal", "goals"):
            value = holder.get(key)
            if isinstance(value, dict):
                entries.append(value)
                if isinstance(value.get("race_chain"), list):
                    entries.extend(value["race_chain"])
            elif isinstance(value, list):
                entries.extend(value)
    days = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        raw = item.get("race_date") or item.get("date")
        day = local_day(raw, tz) if raw else None
        if day:
            days.add(day.isoformat())
    return days


def local_day(value, tz):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (parsed.astimezone(tz) if parsed.tzinfo else parsed).date()
    except ValueError:
        try:
            return datetime.strptime(str(value), "%Y%m%d").date()
        except ValueError:
            return None


def clean_rows(rows, anchor, tz, source, daily=False):
    out = {}
    for i, row in enumerate(rows):
        day = local_day(
            next(
                (
                    row.get(k)
                    for k in ("date", "metricDate", "day", "startDate", "startTimeLocal")
                    if row.get(k)
                ),
                None,
            ),
            tz,
        )
        if not day or not 0 <= (anchor - day).days < 90:
            continue
        origin = row.get("source_device") or row.get("source") or source
        if origin != source:
            continue
        item = dict(row, date=day.isoformat())
        key = (
            day
            if daily
            else str(row.get("label_id") or row.get("labelId") or row.get("activityId") or f"row-{i}")
        )
        if not daily:
            km = as_float(row.get("distance_km", row.get("distanceKm")))
            if km is not None and km < 0:
                continue
            if km is not None:
                item["distance_km"] = km
        out[key] = item
    return chronological(list(out.values()))


def recent(rows, anchor, days):
    start = (anchor - timedelta(days=days - 1)).isoformat()
    return [row for row in rows if row["date"] >= start]


def training_window(rows):
    runs = [r for r in rows if is_run(r)]
    measured = [as_float(r.get("distance_km")) for r in runs]
    distances = [km or 0 for km in measured]
    pairs = []
    bases = set()
    for run, km in zip(runs, distances):
        minutes = as_float(run.get("duration_min", run.get("durationMin")))
        if km > 0 and minutes is not None and minutes > 0:
            basis = run.get("duration_basis")
            bases.add(basis if basis in ("elapsed", "moving", "timer") else "recorded")
            pairs.append((km, minutes))
    # Never divide partial duration by all mileage, or blend moving and elapsed time.
    pace = None
    if len(bases) == 1:
        pace = round(60 * sum(t for _, t in pairs) / sum(km for km, _ in pairs), 2)
    return {
        "distance_samples": sum(v is not None for v in measured),
        "weighted_pace_sec_km": pace,
        "pace_samples": len(pairs),
        "pace_basis": next(iter(bases)) if len(bases) == 1 else None,
        "pace_status": ("incompatible" if len(bases) > 1 else "missing" if not pairs
                        else "partial" if len(pairs) < len(runs) else "observed"),
        "activity_count": len(runs),
        "all_sport_count": len(rows),
        "run_days": len({r["date"] for r in runs}),
        "total_distance_km": round(sum(distances), 3),
        "longest_run_km": max(distances, default=0),
        "duration_min": round(sum(values(runs, "duration_min", "durationMin")), 1),
        "all_sport_load": sum(values(rows, "training_load", "trainingLoad")),
        "quality_count": sum(is_quality(r) for r in runs),
        "long_count": sum(
            km >= 18 or (as_float(r.get("duration_min")) or 0) >= 90 for km, r in zip(distances, runs)
        ),
        "rpe": summarize_metric(runs, "rpe"),
        "first_date": rows[0]["date"] if rows else None,
        "last_date": rows[-1]["date"] if rows else None,
    }


def restart_status(runs, anchor, subjective):
    # A gap in the watch timeline is not proof of a layoff.
    days = sorted({date.fromisoformat(r["date"]) for r in runs})
    gaps = [(b - a).days - 1 for a, b in zip(days, days[1:]) if b >= anchor - timedelta(days=6)]
    if days:
        gaps.append(max(0, (anchor - days[-1]).days - 1))
    observed = max(gaps, default=0)
    confirmed = subjective.get("break_days")
    count = max(0, int(confirmed)) if confirmed is not None else 0
    injury = bool(subjective.get("injury_break"))
    stage = (
        "base"
        if injury or count >= 29
        else "previous_phase"
        if count >= 15
        else "repeat_week"
        if count >= 8
        else "resume"
    )
    return {
        "stage": stage,
        "days": count,
        "observed_gap_days": observed,
        "confirm_gap": observed >= 8 and confirmed is None and not injury,
        "injury": injury,
    }


def build_context(bundle: dict[str, Any], profile: dict[str, Any] | None = None) -> dict[str, Any]:
    profile = profile or {}
    tz_name = bundle.get("timezone") or "Asia/Shanghai"
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name)
    except (ImportError, KeyError):
        if tz_name not in ("Asia/Shanghai", "UTC"):
            raise ValueError("timezone needs zoneinfo")
        tz = timezone(timedelta(hours=8 if tz_name == "Asia/Shanghai" else 0))
    as_of = bundle.get("as_of") or datetime.now(tz).isoformat()
    anchor = local_day(as_of, tz)
    if anchor is None:
        raise ValueError("invalid as_of")
    sources = bundle.get("sources") or [
        {"name": bundle.get("source_device") or "coros", "status": "provided"}
    ]
    source = bundle.get("primary_source") or bundle.get("source_device") or sources[0].get("name")
    raw = {
        "sleep": records(bundle, "sleep", "sleep_data"),
        "hrv": records(bundle, "sleep_hrv", "hrv", "hrv_data"),
        "resting_hr": records(bundle, "resting_hr", "resting_heart_rate"),
        "stress": records(bundle, "stress", "stress_data"),
        "training_load": records(bundle, "training_load", "training_load_data"),
    }
    series = {
        key: [
            r
            for r in clean_rows(rows, anchor, tz, source, True)
            if values([r], *METRICS[key]) or (key == "sleep" and values([r], "score", "sleepScore"))
        ]
        for key, rows in raw.items()
    }
    history = records(bundle, "activities", "sport_records", "activity_records")
    activities = clean_rows(history, anchor, tz, source)
    races = race_days(bundle, profile, tz)
    health = clean_rows(
        records(bundle, "daily_health", "health", "daily_metrics"), anchor, tz, source, True
    )
    windows = {}
    for n in (7, 14, 28, 56):
        window = {k: summarize_metric(recent(v, anchor, n), *METRICS[k]) for k, v in series.items()}
        window["training"] = training_window(recent(activities, anchor, n))
        window["start"] = (anchor - timedelta(days=n - 1)).isoformat()
        window["end"] = anchor.isoformat()
        windows[str(n)] = window
    stale = set(bundle.get("stale") or [])
    fresh = {}
    for k, rows in series.items():
        name = "sleep_hrv" if k == "hrv" else k
        if raw[k] and not recent(rows, anchor, 2):
            stale.add(name)
        fresh[name] = [] if name in stale else recent(rows, anchor, 28)
    fresh["activities"] = recent(activities, anchor, 7)
    if history and not fresh["activities"]:
        stale.add("activities")
    status = bundle.get("activity_status")
    if "activities" in stale or status in ("failed", "unsupported", "partial"):
        fresh["activities"] = []
    latest_recovery = bundle.get("recovery") or bundle.get("recovery_status") or {}
    if not isinstance(latest_recovery, dict):
        latest_recovery = {}
    stamp = latest_recovery.get("date") or latest_recovery.get("as_of")
    if stamp and local_day(stamp, tz) not in (anchor, anchor - timedelta(days=1)):
        stale.add("recovery")
    if (
        latest_recovery
        and as_float(latest_recovery.get("recovery_percent", latest_recovery.get("recoveryPercentage")))
        is None
    ):
        latest_recovery = {}
    if "recovery" in stale:
        latest_recovery = {}
    recovery_value = as_float(
        latest_recovery.get("recovery_percent", latest_recovery.get("recoveryPercentage"))
    )
    invalid_recovery = recovery_value is not None and not 0 <= recovery_value <= 100
    if invalid_recovery:
        latest_recovery = {}
    fresh.update(recovery=latest_recovery, stale=sorted(stale), conflicts=bundle.get("conflicts"))
    coverage_data = coverage(fresh, health, fresh["activities"])
    coverage_data.update(
        source=source,
        as_of=anchor.isoformat(),
        activity_status=status
        or ("stale" if "activities" in stale else "provided" if history else "unknown"),
        latest={k: v[-1]["date"] if v else None for k, v in series.items()},
    )
    if stale or any(s.get("status") == "partial" for s in sources):
        coverage_data["level"] = (
            "low"
            if "activities" in coverage_data["missing"] or coverage_data["level"] == "low"
            else "medium"
        )
    sleep, hrv, rhr, stress, load = (
        fresh[k] for k in ("sleep", "sleep_hrv", "resting_hr", "stress", "training_load")
    )
    risk_flags: list[dict[str, str]] = [
        dict(item)
        for item in bundle.get("risk_flags", [])
        if isinstance(item, dict) and "code" in item and "severity" in item
    ]
    ratios = values(load, "load_ratio", "loadRatio")
    load_ratio = ratios[-1] if ratios else None
    if load_ratio is not None and load_ratio > 1.5:
        risk_flags.append(
            {"code": "load_ratio_high", "severity": "high", "detail": "短期/长期负荷比高于 1.5。"}
        )
    elif load_ratio is not None and load_ratio > 1.3:
        risk_flags.append(
            {"code": "load_ratio_caution", "severity": "medium", "detail": "短期/长期负荷比高于 1.3。"}
        )
    recovery_percent = as_float(
        latest_recovery.get("recovery_percent", latest_recovery.get("recoveryPercentage"))
    )
    if invalid_recovery:
        risk_flags.append(
            {
                "code": "invalid_recovery",
                "severity": "low",
                "detail": "恢复读数超出有效范围，本次按缺测处理。",
            }
        )
    if source == "garmin" or str(latest_recovery.get("source", "")).startswith("garmin"):
        recovery_percent = None  # different scale, keep score for longitudinal comparison only
    if recovery_percent is not None and recovery_percent < RECOVERY_FLAG_BELOW:
        risk_flags.append({"code": "recovery_low", "severity": "medium", "detail": "恢复百分比偏低。"})
    decision_missing = [key for key in DECISION_CRITICAL if key in coverage_data["missing"]]
    if decision_missing:
        risk_flags.append(
            {
                "code": "coverage_low",
                "severity": "medium",
                "detail": "决策关键数据缺失（{}），无法核实活动与负荷趋势，按保守处理。".format(
                    "、".join(decision_missing)
                ),
            }
        )
    elif "training_load" in coverage_data["missing"]:
        risk_flags.append(
            {
                "code": "load_ratio_absent",
                "severity": "low",
                "detail": "负荷比缺失但活动记录完整，负荷安全改由活动趋势替代评估（近 7/28 天频率、总量与质量课）。",
            }
        )
    passive_missing = [key for key in PASSIVE_METRICS if key in coverage_data["missing"]]
    if passive_missing:
        risk_flags.append(
            {
                "code": "passive_data_absent",
                "severity": "low",
                "detail": "缺少被动恢复数据（{}），多为未佩戴或未同步所致，不单独作为降档依据。".format(
                    "、".join(passive_missing)
                ),
            }
        )
    if coverage_data["conflicts"]:
        risk_flags.append(
            {"code": "data_conflict", "severity": "medium", "detail": "关键数据源或主客观信号存在冲突。"}
        )
    sleep_values = values(sleep, "duration_hours", "sleep_hours", "mainSleepDuration")
    if sleep_values and sleep_values[-1] < 6:
        risk_flags.append(
            {"code": "sleep_short", "severity": "medium", "detail": "最近一次主睡眠少于 6 小时。"}
        )
    scores = values(sleep[-1:], "score", "sleepScore")
    if scores and scores[0] < 60 and not any(f["code"] == "sleep_short" for f in risk_flags):
        risk_flags.append(
            {"code": "sleep_score_low", "severity": "medium", "detail": "最近睡眠评分低于 60。"}
        )
    hrv = [r for r in hrv if values([r], *METRICS["hrv"])]
    hrv_values = values(hrv, "average_hrv", "avgHrv", "hrv")
    # HRV 看 24 小时回弹斜率（metrics.md 门控校准规则）：单点低于基线但次日回弹的不计，
    # 连续两天走低或回弹失败才计。看昨今两点是否都低于基线，而不是只看最新一点。
    hrv_baseline = None
    if (
        len(hrv_values) >= 3
        and (date.fromisoformat(hrv[-1]["date"]) - date.fromisoformat(hrv[-2]["date"])).days == 1
    ):
        hrv_baseline = median(hrv_values[:-2])
        if hrv_values[-1] < hrv_baseline * 0.9 and hrv_values[-2] < hrv_baseline * 0.9:
            risk_flags.append(
                {
                    "code": "hrv_below_baseline",
                    "severity": "medium",
                    "detail": "HRV 连续两天低于基线 90%，未见回弹。",
                }
            )
    rhr_values = values(rhr, "resting_hr", "restingHeartRate", "rhr")
    rhr_baseline = median(rhr_values[:-1]) if len(rhr_values) >= 3 else None
    if rhr_baseline is not None and rhr_values[-1] >= rhr_baseline + 5:
        risk_flags.append(
            {
                "code": "resting_hr_elevated",
                "severity": "medium",
                "detail": "最新静息心率比近期基线高至少 5 bpm。",
            }
        )
    risk_flags = apply_calibration_rules(risk_flags)
    subjective = bundle.get("subjective") if isinstance(bundle.get("subjective"), dict) else {}
    if any(
        subjective.get(key)
        for key in ("chest_pain", "fainting", "abnormal_breathing", "abnormal_heart_rhythm")
    ):
        risk_flags.append(
            {
                "code": "medical_red_flag",
                "severity": "high",
                "detail": "存在需要停止训练并寻求专业评估的警讯。",
            }
        )
    if subjective.get("pain_worsening") or (as_float(subjective.get("pain_days")) or 0) >= 3:
        risk_flags.append(
            {
                "code": "medical_red_flag",
                "severity": "high",
                "detail": "疼痛持续或加重，停止训练并寻求专业评估。",
            }
        )
    if subjective.get("pain_affects_gait"):
        risk_flags.append(
            {"code": "gait_altering_pain", "severity": "high", "detail": "疼痛已经影响步态。"}
        )
    if (as_float(subjective.get("fatigue_score")) or 0) >= 8 or (
        as_float(subjective.get("soreness_score")) or 0
    ) >= 8:
        risk_flags.append(
            {"code": "subjective_fatigue_high", "severity": "medium", "detail": "主观疲劳或酸痛评分偏高。"}
        )
    environment = bundle.get("environment") if isinstance(bundle.get("environment"), dict) else {}
    if environment.get("heat_risk") in {"high", "extreme"}:
        risk_flags.append({"code": "heat_risk", "severity": "medium", "detail": "计划时段热应激风险较高。"})
    weekly = windows["7"]["training"]
    total_distance = weekly["total_distance_km"]
    longest = weekly["longest_run_km"]
    restart = restart_status([r for r in activities if is_run(r)], anchor, subjective)
    if restart["stage"] != "resume":
        risk_flags.append(
            {"code": "training_gap", "severity": "medium", "detail": "已确认停训，按重启阶段安排。"}
        )
    elif restart["confirm_gap"]:
        risk_flags.append(
            {
                "code": "training_gap",
                "severity": "medium",
                "detail": "活动记录有空档，补记漏同步活动或确认实际停训情况。",
            }
        )

    def within_48h(r):
        if r["date"] < (anchor - timedelta(days=2)).isoformat():
            return False
        stamp = r.get("startTimeLocal") or r.get("start_time")
        if not stamp or len(str(as_of)) <= 10:
            return r["date"] >= (anchor - timedelta(days=1)).isoformat()

        def instant(value):
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)

        try:
            return timedelta(0) <= instant(as_of) - instant(stamp) <= timedelta(hours=48)
        except ValueError:
            return True

    if any(
        is_quality(r)
        or r.get("session_type") == "long_run"
        or (
            is_run(r)
            and (
                (as_float(r.get("distance_km")) or 0) >= 18 or (as_float(r.get("duration_min")) or 0) >= 90
            )
        )
        for r in activities
        if within_48h(r)
    ):
        risk_flags.append({"code": "recent_hard", "severity": "medium", "detail": "近期有质量课或长距离。"})
    if stress and (stress[-1].get("level") == "high" or stress[-1].get("above_baseline") is True):
        risk_flags.append(
            {"code": "stress_high", "severity": "medium", "detail": "当日压力被标为高或显著高于个人基线。"}
        )
    if subjective.get("feels_normal") is False or (as_float(subjective.get("pain_score")) or 0) > 0:
        risk_flags.append(
            {
                "code": "subjective_discomfort",
                "severity": "medium",
                "detail": "体感或疼痛有变化，先复核原课。",
            }
        )
    if subjective.get("persistent_pain"):
        risk_flags.append(
            {"code": "persistent_pain", "severity": "medium", "detail": "同一部位持续疼痛，先核实情况。"}
        )
    if fresh["activities"] and total_distance and longest >= 12 and longest / total_distance > 0.35:
        week_runs = recent([r for r in activities if is_run(r)], anchor, 7)
        longest_row = max(week_runs, key=lambda r: as_float(r.get("distance_km")) or 0, default=None)
        longest_date = longest_row["date"] if longest_row else None
        if longest_date not in races:
            risk_flags.append(
                {
                    "code": "long_run_share",
                    "severity": "medium",
                    "detail": (
                        f"最长跑 {longest:g} km（{longest_date}）占近 7 天总跑量 "
                        f"{total_distance:g} km 的 {longest / total_distance:.0%}。"
                    ),
                }
            )
    if load_ratio is None and weekly["quality_count"] > 3:
        risk_flags.append(
            {"code": "quality_density", "severity": "medium", "detail": "近 7 天质量课超出计划上限。"}
        )
    max_severity = max(
        (flag["severity"] for flag in risk_flags),
        key=lambda x: {"low": 1, "medium": 2, "high": 3}.get(x, 0),
        default="low",
    )
    gating_flags = [flag for flag in risk_flags if flag["severity"] in {"medium", "high"}]
    readiness = (
        "red" if max_severity == "high" else "yellow" if gating_flags or decision_missing else "green"
    )
    # A missing sleep sensor should not outweigh a verified recent load and
    # an explicit report of normal energy and no pain.
    alternative_quality_evidence = (
        load_ratio is not None
        and 0.8 <= load_ratio <= 1.3
        and subjective.get("feels_normal") is True
        and not (as_float(subjective.get("pain_score")) or 0)
    )
    quality_evidence = (
        "coverage"
        if coverage_data["score"] >= QUALITY_COVERAGE_MIN
        else "training_load_and_self_report"
        if alternative_quality_evidence
        else None
    )
    quality_allowed = (
        readiness == "green"
        and bool(weekly["activity_count"])
        and (recovery_percent is None or recovery_percent >= 90)
        and quality_evidence is not None
    )
    data_only_warning = all(
        flag["code"] == "coverage_low" or (flag["code"] == "training_gap" and restart["confirm_gap"])
        for flag in gating_flags
    )
    easy_plan_allowed = readiness == "green" or (readiness == "yellow" and data_only_warning)
    existing_plan_allowed = (
        not quality_allowed
        and data_only_warning
        and restart["stage"] == "resume"
        and (recovery_percent is None or recovery_percent >= 90)
        and subjective.get("feels_normal") is not False
        and not (as_float(subjective.get("pain_score")) or 0)
    )
    if existing_plan_allowed:
        risk_flags.append(
            {
                "code": "plan_unchanged_with_missing_data",
                "severity": "low",
                "detail": "可保留已排定课表。训练前按实际体感复核，缺失记录只影响判断置信度。",
            }
        )
    elif readiness == "green" and not quality_allowed:
        if recovery_percent is not None and recovery_percent < 90:
            detail = "恢复度未达质量课门槛，原定普通轻松跑可保留。"
        else:
            detail = "质量课依据不足，优先核对近期负荷和今天的体感、疼痛情况。"
        risk_flags.append({"code": "quality_restricted", "severity": "low", "detail": detail})
    return {
        "schema_version": "2.0",
        "as_of": as_of,
        "timezone": bundle.get("timezone") or "Asia/Shanghai",
        "request_type": bundle.get("request_type") or "daily-check",
        "windows": bundle.get("windows") or {},
        "sources": sources,
        "coverage": coverage_data,
        "restart": restart,
        "baselines": {
            "observations": {
                key: {
                    "latest": next(iter(values(rows[-1:], *METRICS[key])), None),
                    "date": rows[-1]["date"] if rows else None,
                    "baseline": {"hrv": hrv_baseline, "resting_hr": rhr_baseline}.get(key),
                }
                for key, rows in (("sleep", sleep), ("hrv", hrv), ("resting_hr", rhr), ("stress", stress))
            },
            "by_days": windows,
            "source": source,
            "sleep": {
                **summarize_metric(sleep, "duration_hours", "sleep_hours", "mainSleepDuration"),
                "trend": trend(sleep, "duration_hours", "sleep_hours", "mainSleepDuration"),
            },
            "hrv": {
                **summarize_metric(hrv, "average_hrv", "avgHrv", "hrv"),
                "trend": trend(hrv, "average_hrv", "avgHrv", "hrv"),
            },
            "resting_hr": {
                **summarize_metric(rhr, "resting_hr", "restingHeartRate", "rhr"),
                "trend": trend(rhr, "resting_hr", "restingHeartRate", "rhr"),
            },
            "stress": {
                **summarize_metric(stress, "stress", "average_stress", "avgStress"),
                "trend": trend(stress, "stress", "average_stress", "avgStress"),
            },
            "training": {
                **weekly,
                "latest_load_ratio": load_ratio,
                "load_trend": trend(load, "load_ratio", "loadRatio"),
            },
        },
        "current_state": {
            "recovery": latest_recovery,
            "health": health[-1] if health else {},
            "subjective": subjective,
            "environment": environment,
        },
        "fitness": bundle.get("fitness") or {},
        "goal": bundle.get("goal") or profile.get("goal") or {},
        "athlete": profile.get("athlete") or {},
        "standing_constraints": profile.get("standing_constraints") or [],
        "coach_style": profile.get("coach_style") or "",
        "preferences": profile.get("preferences") or {},
        "training_history": {"activities": activities, "training_load": load},
        "risk_flags": risk_flags,
        "readiness": {
            "level": readiness,
            "quality_allowed": quality_allowed,
            "quality_evidence": quality_evidence if quality_allowed else None,
            "easy_plan_allowed": easy_plan_allowed,
            "existing_plan_allowed": existing_plan_allowed,
            "action": "rest_or_recovery"
            if readiness == "red"
            else "keep_existing_plan"
            if existing_plan_allowed
            else "downshift"
            if not quality_allowed
            else "as_planned",
        },
        "evidence": bundle.get("evidence") or [],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build AthleteContext V2 from a structured COROS bundle.")
    parser.add_argument("--input", help="JSON bundle path; defaults to stdin.")
    parser.add_argument(
        "--profile",
        help="本地运动员档案 JSON（默认 $RUNNING_COACH_PROFILE 或 ~/.running-coach/profile.json，存在才读取）。",
        nargs="?",
        const="default",
    )
    args = parser.parse_args()
    profile: dict[str, Any] | None = None
    if args.profile:
        profile_path = Path(
            args.profile
            if args.profile != "default"
            else os.environ.get("RUNNING_COACH_PROFILE") or Path.home() / ".running-coach" / "profile.json"
        ).expanduser()
        if profile_path.exists():
            profile = json.loads(profile_path.read_text(encoding="utf-8"))
    try:
        print(json.dumps(build_context(read_json(args.input), profile), ensure_ascii=False, indent=2))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
