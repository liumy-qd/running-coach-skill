#!/usr/bin/env python3
"""分析 COROS queryActivityLapData 返回的圈速 JSON。"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from statistics import mean, median, pstdev
from typing import Any


def read_text(path: str | None) -> str:
    if path:
        return Path(path).expanduser().read_text(encoding="utf-8")
    return sys.stdin.read()


def pace_text(seconds_per_km: float | None) -> str:
    if seconds_per_km is None or not math.isfinite(seconds_per_km):
        return "-"
    minutes = int(seconds_per_km // 60)
    seconds = int(round(seconds_per_km - minutes * 60))
    if seconds == 60:
        minutes += 1
        seconds = 0
    return f"{minutes}:{seconds:02d}/km"


def km(distance_value: float | int | None) -> float:
    if distance_value is None:
        return 0.0
    return float(distance_value) / 100000.0


def lap_pace(lap: dict[str, Any]) -> float | None:
    value = lap.get("avgPace")
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    distance_km = km(lap.get("distance"))
    time_seconds = lap.get("time")
    if distance_km > 0 and isinstance(time_seconds, (int, float)):
        return float(time_seconds) / distance_km
    return None


def find_group(data: dict[str, Any], target_type: int | None = None) -> dict[str, Any] | None:
    groups = data.get("lapGroups") or []
    if target_type is not None:
        for group in groups:
            if group.get("type") == target_type and group.get("laps"):
                return group
    groups_with_laps = [group for group in groups if group.get("laps")]
    if not groups_with_laps:
        return None
    return max(groups_with_laps, key=lambda group: len(group.get("laps") or []))


def finest_group(data: dict[str, Any]) -> dict[str, Any] | None:
    """逐圈分析用的那一组圈。

    COROS 的 lapGroups 是同一场活动的多种聚合（1 km / 5 km / 10 km / 整场，2026-12 实测
    type=2/11/12/-1，每组各自覆盖全程），不是前后相接的段落——只能取一组分析。
    把各组摊平相接会让同一场跑被重复计数，末尾还接上一圈「整场」。优先 1 km 自动分段
    （type 2，其次 10），没有就取圈数最多的一组。"""
    return find_group(data, 2) or find_group(data, 10) or find_group(data)


def summarize_laps(laps: list[dict[str, Any]]) -> dict[str, Any]:
    distances = [km(lap.get("distance")) for lap in laps]
    times = [float(lap.get("time") or 0) for lap in laps]
    heart_rates = [float(lap.get("avgHr")) for lap in laps if isinstance(lap.get("avgHr"), (int, float))]
    paces = [pace for pace in (lap_pace(lap) for lap in laps) if pace is not None]
    total_distance = sum(distances)
    total_time = sum(times)
    avg_pace = total_time / total_distance if total_distance > 0 else None
    return {
        "lap_count": len(laps),
        "distance_km": round(total_distance, 2),
        "duration_seconds": round(total_time, 1),
        "avg_pace_seconds_per_km": round(avg_pace, 2) if avg_pace else None,
        "avg_pace": pace_text(avg_pace),
        "avg_hr": round(mean(heart_rates), 1) if heart_rates else None,
        "pace_std_seconds": round(pstdev(paces), 1) if len(paces) > 1 else 0,
        "avg_cadence": round(mean([float(lap.get("avgCadence")) for lap in laps if isinstance(lap.get("avgCadence"), (int, float))]), 1)
        if any(isinstance(lap.get("avgCadence"), (int, float)) for lap in laps)
        else None,
        "avg_power": round(mean([float(lap.get("avgPower")) for lap in laps if isinstance(lap.get("avgPower"), (int, float))]), 1)
        if any(isinstance(lap.get("avgPower"), (int, float)) for lap in laps)
        else None,
    }


def split_halves(laps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    total_distance = sum(km(lap.get("distance")) for lap in laps)
    midpoint = total_distance / 2
    first: list[dict[str, Any]] = []
    second: list[dict[str, Any]] = []
    current = 0.0
    for lap in laps:
        current += km(lap.get("distance"))
        if current <= midpoint:
            first.append(lap)
        else:
            second.append(lap)
    return first, second


def detect_fast_laps(laps: list[dict[str, Any]], overall_pace: float | None) -> list[dict[str, Any]]:
    if overall_pace is None:
        return []
    fast: list[dict[str, Any]] = []
    for lap in laps:
        pace = lap_pace(lap)
        distance = km(lap.get("distance"))
        if pace is None or distance < 0.2:
            continue
        if pace <= overall_pace * 0.86:
            fast.append(
                {
                    "lap_index": lap.get("lapIndex"),
                    "distance_km": round(distance, 2),
                    "pace": pace_text(pace),
                    "avg_hr": lap.get("avgHr"),
                    "max_hr": lap.get("maxHr"),
                    "avg_cadence": lap.get("avgCadence"),
                    "avg_power": lap.get("avgPower"),
                }
            )
    return fast


def drift_analysis(first_summary: dict[str, Any], second_summary: dict[str, Any]) -> dict[str, Any]:
    first_hr = first_summary.get("avg_hr")
    second_hr = second_summary.get("avg_hr")
    first_pace = first_summary.get("avg_pace_seconds_per_km")
    second_pace = second_summary.get("avg_pace_seconds_per_km")
    hr_delta = round(second_hr - first_hr, 1) if isinstance(first_hr, (int, float)) and isinstance(second_hr, (int, float)) else None
    pace_delta = (
        round(second_pace - first_pace, 1)
        if isinstance(first_pace, (int, float)) and isinstance(second_pace, (int, float))
        else None
    )
    level = "unknown"
    notes: list[str] = []
    if hr_delta is not None:
        if hr_delta >= 6:
            notes.append(f"后半程平均心率高出 {hr_delta} bpm。")
        elif hr_delta >= 3:
            notes.append(f"后半程平均心率高出 {hr_delta} bpm，轻度漂移。")
    if pace_delta is not None:
        if pace_delta >= 10:
            notes.append(f"后半程配速慢 {pace_delta:.1f} 秒/km。")
        elif pace_delta <= -10:
            notes.append(f"后半程配速快 {abs(pace_delta):.1f} 秒/km，可能是渐进跑。")
    if (hr_delta is not None and hr_delta >= 6) and (pace_delta is not None and pace_delta >= 10):
        level = "severe_fade"
    elif hr_delta is not None and hr_delta >= 6:
        level = "cardiac_drift"
    elif pace_delta is not None and pace_delta >= 10:
        level = "pace_fade"
    elif pace_delta is not None and pace_delta <= -10:
        level = "progression"
    elif (hr_delta is not None and hr_delta >= 3) or (pace_delta is not None and pace_delta >= 5):
        level = "mild_drift"
    elif hr_delta is not None or pace_delta is not None:
        level = "stable"
    return {
        "level": level,
        "hr_delta_bpm": hr_delta,
        "pace_delta_seconds_per_km": pace_delta,
        "notes": notes,
    }


def segment_stability(group: dict[str, Any] | None) -> dict[str, Any]:
    laps = group.get("laps", []) if group else []
    paces = [pace for pace in (lap_pace(lap) for lap in laps) if pace is not None]
    if len(paces) < 2:
        return {"available": False, "segment_count": len(paces)}
    avg_pace = mean(paces)
    spread = max(paces) - min(paces)
    std = pstdev(paces)
    spread_pct = spread / avg_pace * 100 if avg_pace else 0
    if spread_pct <= 3:
        rating = "stable"
    elif spread_pct <= 6:
        rating = "moderate_variation"
    else:
        rating = "unstable"
    return {
        "available": True,
        "segment_count": len(paces),
        "avg_pace": pace_text(avg_pace),
        "pace_std_seconds": round(std, 1),
        "pace_spread_seconds": round(spread, 1),
        "pace_spread_percent": round(spread_pct, 1),
        "rating": rating,
    }


def detect_interval_candidates(laps: list[dict[str, Any]]) -> dict[str, Any]:
    pace_values = [pace for pace in (lap_pace(lap) for lap in laps) if pace is not None]
    if len(pace_values) < 4:
        return {"available": False, "reason": "laps_insufficient", "fast_repetitions": []}
    threshold = median(pace_values) * 0.9
    repetitions: list[dict[str, Any]] = []
    for lap in laps:
        pace = lap_pace(lap)
        distance = km(lap.get("distance"))
        if pace is None or distance < 0.15:
            continue
        if pace <= threshold:
            repetitions.append(
                {
                    "lap_index": lap.get("lapIndex"),
                    "distance_km": round(distance, 2),
                    "pace_seconds_per_km": round(pace, 1),
                    "pace": pace_text(pace),
                    "avg_hr": lap.get("avgHr"),
                    "max_hr": lap.get("maxHr"),
                }
            )
    if len(repetitions) < 2:
        return {"available": False, "reason": "no_repeated_fast_segments", "fast_repetitions": repetitions}
    paces = [item["pace_seconds_per_km"] for item in repetitions]
    first_half = paces[: max(1, len(paces) // 2)]
    second_half = paces[max(1, len(paces) // 2) :]
    fade_seconds = round(mean(second_half) - mean(first_half), 1) if second_half else 0
    fade_percent = round(fade_seconds / mean(first_half) * 100, 1) if first_half and mean(first_half) else 0
    if fade_percent >= 5:
        fade_rating = "clear_fade"
    elif fade_percent >= 3:
        fade_rating = "mild_fade"
    elif fade_percent <= -3:
        fade_rating = "progressive"
    else:
        fade_rating = "stable"
    return {
        "available": True,
        "threshold_pace": pace_text(threshold),
        "repeat_count": len(repetitions),
        "pace_spread_seconds": round(max(paces) - min(paces), 1),
        "fade_seconds": fade_seconds,
        "fade_percent": fade_percent,
        "fade_rating": fade_rating,
        "fast_repetitions": repetitions,
    }


def hms_text(seconds: float | None) -> str:
    if seconds is None or not math.isfinite(seconds):
        return "-"
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def certified_split(laps: list[dict[str, Any]], certified_km: float = 21.0975) -> dict[str, Any] | None:
    """累计距离到达 certified_km 处经过的时间（比赛性能读数）。

    手表总表显含终点后的意外（摔倒、走错），认证距离处的用时才是成绩折算的依据；
    圈内不足的部分按该圈配速线性内插。距离不足返回 None。"""
    cumulative = 0.0
    elapsed = 0.0
    for lap in laps:
        distance = km(lap.get("distance"))
        duration = float(lap.get("time") or 0)
        if distance <= 0:
            continue
        if cumulative + distance >= certified_km:
            fraction = (certified_km - cumulative) / distance
            total = elapsed + duration * fraction
            return {
                "distance_km": certified_km,
                "elapsed_seconds": round(total, 1),
                "elapsed": hms_text(total),
                "interpolated_within_lap": lap.get("lapIndex"),
                "pace": pace_text(total / certified_km),
            }
        cumulative += distance
        elapsed += duration
    return None


def finish_anomaly(
    laps: list[dict[str, Any]], lookback_km: float = 1.0, reference_km: float = 3.0
) -> dict[str, Any]:
    """末段异常检测：最后约 1km 相比之前约 3km 显著变慢。

    摔倒、走停、走错路的签名是「末段配速骤降」或末圈时长离谱；正常的收尾加速
    不会触发（只检慢，不检快）。总距离不足 4km 时不做判断。"""
    distances = [(km(lap.get("distance")), float(lap.get("time") or 0)) for lap in laps]
    distances = [(d, t) for d, t in distances if d > 0]
    total = sum(d for d, _ in distances)
    if total < lookback_km + reference_km:
        return {"available": False, "reason": "distance_insufficient"}
    tail_d, tail_t = 0.0, 0.0
    i = len(distances) - 1
    while i >= 0 and tail_d < lookback_km:
        tail_d += distances[i][0]
        tail_t += distances[i][1]
        i -= 1
    tail_laps = laps[i + 1:]
    ref_d, ref_t = 0.0, 0.0
    while i >= 0 and ref_d < reference_km:
        ref_d += distances[i][0]
        ref_t += distances[i][1]
        i -= 1
    tail_pace = tail_t / tail_d if tail_d else None
    ref_pace = ref_t / ref_d if ref_d else None
    if not tail_pace or not ref_pace:
        return {"available": False, "reason": "pace_unavailable"}
    slowdown_pct = round((tail_pace - ref_pace) / ref_pace * 100, 1)
    # 末圈单公里时长超过 8 分/km = 走停/摔倒级别的中断（对马拉松跑者，8 分外跑不动了）
    last_lap_seconds_per_km = max(
        (lap_pace(lap) for lap in tail_laps), default=None
    )
    stopped = last_lap_seconds_per_km is not None and last_lap_seconds_per_km > 480
    if stopped or slowdown_pct >= 25:
        level = "stopped" if stopped else "slow_finish"
    elif slowdown_pct >= 12:
        level = "mild_slowdown"
    else:
        level = "none"
    return {
        "available": True,
        "tail_pace": pace_text(tail_pace),
        "reference_pace": pace_text(ref_pace),
        "slowdown_pct": slowdown_pct,
        "level": level,
        "note": {
            "stopped": "末段出现疑似停表/摔倒/走停级别的中断，先向用户确认发生了什么",
            "slow_finish": "末段明显变慢：区分主动放松、地形和意外，别当成能力掉速",
            "mild_slowdown": "末段略有变慢，多数是正常疲劳",
            "none": "末段配速平稳或加快",
        }[level],
    }


def _fast_cutoff(paces: list[float]) -> float | None:
    """按排序后的最大相对间隙把配速分成快/慢两簇，返回分界值。

    中位数 ×0.9 的老办法在 float 课（快慢圈数量不均衡）上会把所有圈都排除——
    中位数落在快簇里，乘 0.9 后比最快的圈还快。最大间隙法在两簇之间的空档切开；
    匀速跑没有足够大的空档（<8%），返回 None 表示分不出快慢。"""
    ordered = sorted(paces)
    if len(ordered) < 4:
        return None
    best_gap, cutoff = 0.0, None
    for lower, upper in zip(ordered, ordered[1:]):
        gap = (upper - lower) / lower if lower else 0.0
        if gap > best_gap:
            best_gap, cutoff = gap, (lower + upper) / 2
    return cutoff if best_gap >= 0.08 else None


# 间歇的「一组」不会太长：快段超过这个距离就是整段节奏（references/metrics.md「圈速与比赛读数」）
INTERVAL_REP_MAX_KM = 5.0


def interval_structure(laps: list[dict[str, Any]]) -> dict[str, Any]:
    """把圈按配速分成快段与恢复段，归组为「组 + 组间恢复」的结构。

    分类用 _fast_cutoff 的两簇分界；连续的快圈并为一个组（800m+400m 连打、
    或一组多圈都算一组）。每组输出距离/用时/配速/均心率；紧跟在快组后面的
    慢段算它的「组间恢复」——「组间恢复是不是真的在恢复」是间歇课质量的核心判据。
    开头和结尾的慢段是热身与冷身，不算组间恢复。"""
    pace_values = [pace for pace in (lap_pace(lap) for lap in laps) if pace is not None]
    cutoff = _fast_cutoff(pace_values)
    if cutoff is None:
        return {"available": False, "reason": "no_pace_modes", "reps": []}

    def is_fast(lap: dict[str, Any]) -> bool | None:
        pace = lap_pace(lap)
        distance = km(lap.get("distance"))
        if pace is None or distance < 0.15:
            return None  # 太短或没配速的圈（如手动按压的过渡圈）不参与分类
        return pace <= cutoff

    groups: list[list[Any]] = []  # [kind, laps]
    for lap in laps:
        kind = is_fast(lap)
        if kind is None:
            continue
        if groups and groups[-1][0] == kind:
            groups[-1][1].append(lap)
        else:
            groups.append([kind, [lap]])

    def lap_stats(group: list[dict[str, Any]]) -> dict[str, Any]:
        distance = sum(km(lap.get("distance")) for lap in group)
        seconds = sum(float(lap.get("time") or 0) for lap in group)
        hrs = [float(lap.get("avgHr")) for lap in group if isinstance(lap.get("avgHr"), (int, float))]
        pace = seconds / distance if distance else None
        return {
            "laps": [lap.get("lapIndex") for lap in group],
            "distance_km": round(distance, 2),
            "seconds": round(seconds, 1),
            "pace": pace_text(pace),
            "avg_hr": round(mean(hrs), 1) if hrs else None,
        }

    out: list[dict[str, Any]] = []
    rep_number = 0
    for i, (kind, group) in enumerate(groups):
        stats = lap_stats(group)
        if kind:
            if stats["distance_km"] > INTERVAL_REP_MAX_KM:
                # 单个快段过长：这是比赛或长距离里的整体节奏（如前 30 公里匀速段），
                # 快慢两簇来自中途的掉速段——不能读成间歇结构
                return {"available": False, "reason": "fast_segment_too_long", "reps": []}
            rep_number += 1
            out.append({"rep": rep_number, "kind": "fast", **stats})
        elif out and out[-1].get("kind") == "fast" and i + 1 < len(groups):
            # 只把「快组之后、且后面还有下一组」的慢段当组间恢复
            out[-1]["recovery_after"] = stats
    fast_reps = [item for item in out if item["kind"] == "fast"]
    if len(fast_reps) < 2:
        return {"available": False, "reason": "no_repeated_fast_segments", "reps": out}
    return {
        "available": True,
        "cutoff_pace": pace_text(cutoff),
        "rep_count": len(fast_reps),
        "reps": out,
    }


_SPLIT_MARKS = (
    ("5km", 5.0), ("10km", 10.0), ("half_marathon", 21.0975),
    ("30km", 30.0), ("35km", 35.0), ("40km", 40.0), ("marathon", 42.195),
)

# 慢段识别（references/metrics.md「圈速与比赛读数」）
SLOW_LAP_PCT = 0.12
HR_SIGNATURE_BPM = 3
SLOW_EPISODE_MAX = 6


def certified_splits(laps: list[dict[str, Any]]) -> dict[str, Any]:
    """标准距离处的用时：5km / 10km / 半马 / 30km / 35km / 40km / 全马，总距离覆盖到哪算到哪。

    比赛的「性能读数」要看认证距离处的用时，不是手表总表显（含终点后的意外）。"""
    total = sum(km(lap.get("distance")) for lap in laps)
    out: dict[str, Any] = {}
    for key, mark in _SPLIT_MARKS:
        if total >= mark:
            split = certified_split(laps, mark)
            if split:
                out[key] = split
    return out


_SLOWDOWN_NOTES = {
    "non_cardiac": "配速掉下去时心率不升反降：走停、补给站、如厕、抽筋这类外因的签名，不是心肺撞墙——先问这几公里发生了什么",
    "cardiac": "配速下降的同时心率反而更高：疲劳掉速（撞墙）的签名",
    "flat": "配速下降、心率基本持平：可能是主动降速、地形或风，结合赛道确认",
    "unknown": "没有可对比的心率，判断不了掉速类型",
}


def slowdown_episodes(laps: list[dict[str, Any]]) -> dict[str, Any]:
    """连续慢段（比赛里的「爆点」）：比基准配速慢 SLOW_LAP_PCT 以上的整圈连成一段，
    给出位置、丢时和心率签名。

    基准取首圈以外整圈配速的中位数，所以只适用于匀速型活动（比赛、长距离、节奏跑）；
    间歇课的慢圈就是组间恢复，调用方在 interval_structure 可用时不调用本函数。
    心率签名区分两种掉速：慢段平均心率比段前正常圈不升反降 = 外因（走停/补给/抽筋），
    抬升 = 疲劳掉速。丢时 = 慢圈内超出基准配速的时间逐圈累加。
    从第一圈就开始的慢段是热身，不算。"""
    distances = [km(lap.get("distance")) for lap in laps if km(lap.get("distance")) > 0]
    if not distances:
        return {"available": False, "reason": "laps_insufficient", "episodes": []}
    # 「整圈」按本组圈的典型长度认定，末尾不足一圈的零头不参与
    full_floor = median(distances) * 0.8

    def is_full(lap: dict[str, Any]) -> bool:
        return km(lap.get("distance")) >= full_floor and lap_pace(lap) is not None

    full = [lap for lap in laps if is_full(lap)]
    if len(full) < 5:
        return {"available": False, "reason": "laps_insufficient", "episodes": []}
    reference = median(lap_pace(lap) for lap in full[1:])
    slow_cutoff = reference * (1 + SLOW_LAP_PCT)

    def is_slow(lap: dict[str, Any]) -> bool:
        return is_full(lap) and (lap_pace(lap) or 0) >= slow_cutoff

    runs: list[tuple[int, int]] = []  # 慢段的 [起, 止) 圈下标
    start: int | None = None
    for index, lap in enumerate(laps):
        if is_slow(lap):
            if start is None:
                start = index
        elif start is not None:
            runs.append((start, index))
            start = None
    if start is not None:
        runs.append((start, len(laps)))
    episodes = [
        _slowdown_episode(laps, begin, end, reference, is_slow)
        for begin, end in runs
        if begin > 0
    ]

    kept = sorted(episodes, key=lambda item: -item["lost_seconds"])[:SLOW_EPISODE_MAX]
    kept.sort(key=lambda item: item["from_km"])
    out: dict[str, Any] = {
        "available": True,
        "reference_pace": pace_text(reference),
        "slow_threshold_pace": pace_text(slow_cutoff),
        "episode_count": len(episodes),
        "total_lost_seconds": round(sum(item["lost_seconds"] for item in episodes)),
        "episodes": kept,
    }
    if len(episodes) > SLOW_EPISODE_MAX:
        out["note_truncated"] = f"共 {len(episodes)} 段，仅列出丢时最多的 {SLOW_EPISODE_MAX} 段"
    return out


def _time_weighted(laps: list[dict[str, Any]], field: str) -> float | None:
    """按圈时长加权平均某个逐圈指标（心率/步频）；没有可用值返回 None。"""
    pairs = [
        (float(lap[field]), float(lap.get("time") or 0))
        for lap in laps
        if isinstance(lap.get(field), (int, float)) and float(lap.get("time") or 0) > 0
    ]
    if not pairs:
        return None
    return sum(value * seconds for value, seconds in pairs) / sum(seconds for _, seconds in pairs)


def _slowdown_episode(
    laps: list[dict[str, Any]], begin: int, end: int, reference: float, is_slow: Any,
) -> dict[str, Any]:
    run = laps[begin:end]
    run_distance = sum(km(lap.get("distance")) for lap in run)
    run_seconds = sum(float(lap.get("time") or 0) for lap in run)
    hr_in = _time_weighted(run, "avgHr")
    # 段前心率取紧挨着的正常圈（跳过更早的慢段），最多 3 圈
    before: list[dict[str, Any]] = []
    for lap in reversed(laps[:begin]):
        if not is_slow(lap) and isinstance(lap.get("avgHr"), (int, float)):
            before.append(lap)
            if len(before) == 3:
                break
    hr_before = _time_weighted(before, "avgHr")
    if hr_in is None or hr_before is None:
        signature = "unknown"
        hr_delta = None
    else:
        hr_delta = round(hr_in - hr_before, 1)
        if hr_delta <= -HR_SIGNATURE_BPM:
            signature = "non_cardiac"
        elif hr_delta >= HR_SIGNATURE_BPM:
            signature = "cardiac"
        else:
            signature = "flat"
    cadence = _time_weighted(run, "avgCadence")
    from_km = sum(km(lap.get("distance")) for lap in laps[:begin])
    lost = sum(
        max(0.0, (lap_pace(lap) or 0) - reference) * km(lap.get("distance")) for lap in run
    )
    return {
        "first_lap": run[0].get("lapIndex"),
        "last_lap": run[-1].get("lapIndex"),
        "from_km": round(from_km, 1),
        "to_km": round(from_km + run_distance, 1),
        "distance_km": round(run_distance, 2),
        "pace": pace_text(run_seconds / run_distance),
        "avg_hr": round(hr_in, 1) if hr_in is not None else None,
        "hr_before": round(hr_before, 1) if hr_before is not None else None,
        "hr_delta_bpm": hr_delta,
        "avg_cadence": round(cadence, 1) if cadence is not None else None,
        "lost_seconds": round(lost),
        "signature": signature,
        "note": _SLOWDOWN_NOTES[signature],
    }


def risk_flags(
    lap_summary: dict[str, Any],
    drift: dict[str, Any],
    intervals: dict[str, Any],
    five_km_stability: dict[str, Any],
) -> list[dict[str, str]]:
    flags: list[dict[str, str]] = []
    distance = lap_summary.get("distance_km") or 0
    if distance >= 18 and drift.get("level") in {"cardiac_drift", "pace_fade", "severe_fade"}:
        flags.append({"severity": "medium", "code": "long_run_drift", "detail": "长距离后半程出现漂移或掉速。"})
    if drift.get("level") == "severe_fade":
        flags.append({"severity": "high", "code": "severe_fade", "detail": "后半程同时心率上升和配速下降。"})
    if intervals.get("available") and intervals.get("fade_rating") in {"mild_fade", "clear_fade"}:
        flags.append({"severity": "medium", "code": "interval_fade", "detail": "快速段后半组出现衰减。"})
    if five_km_stability.get("available") and five_km_stability.get("rating") == "unstable" and distance >= 10:
        flags.append({"severity": "low", "code": "segment_variation", "detail": "5 km 分段波动偏大，需结合地形和天气解释。"})
    return flags


def build_analysis(data: dict[str, Any]) -> dict[str, Any]:
    selected_group = finest_group(data)
    one_km_group = find_group(data, 2) or find_group(data, 10)
    five_km_group = find_group(data, 11)
    laps = selected_group.get("laps", []) if selected_group else []
    total_group = find_group(data, -1)
    total_laps = total_group.get("laps", []) if total_group else laps
    total_summary = summarize_laps(total_laps or laps)
    lap_summary = summarize_laps(laps)
    first_half, second_half = split_halves(laps)
    first_summary = summarize_laps(first_half)
    second_summary = summarize_laps(second_half)
    overall_pace = lap_summary.get("avg_pace_seconds_per_km")
    drift = drift_analysis(first_summary, second_summary)
    fast_laps = detect_fast_laps(laps, float(overall_pace) if overall_pace else None)
    intervals = detect_interval_candidates(laps)
    one_km_stability = segment_stability(one_km_group)
    five_km_stability = segment_stability(five_km_group)
    structure = interval_structure(laps)
    # 间歇课的慢圈就是组间恢复，不走慢段识别；匀速型活动（比赛、长距离）才找掉速段
    slowdown = None if structure.get("available") else slowdown_episodes(laps)
    return {
        "schema_version": "2.0",
        "activity": {"labelId": data.get("labelId"), "sportType": data.get("sportType")},
        "lap_group": {"type": selected_group.get("type"), "lap_count": len(laps)} if selected_group else None,
        "summary": lap_summary,
        "total_summary": total_summary,
        "first_half": first_summary,
        "second_half": second_summary,
        "drift": drift,
        "fast_laps": fast_laps,
        "interval_candidates": intervals,
        # 逐组结构：组与组间恢复的对照，间歇课复盘的主依据
        "interval_structure": structure,
        # 认证距离处用时与末段异常：比赛复盘必看（手表总表显含终点后的意外）
        "certified_splits": certified_splits(laps),
        "finish_anomaly": finish_anomaly(laps),
        # 掉速段（「爆点」）：位置、丢时与心率签名；间歇课为 None
        "slowdown_episodes": slowdown,
        "segment_stability": {"one_km": one_km_stability, "five_km": five_km_stability},
        "risk_flags": risk_flags(lap_summary, drift, intervals, five_km_stability),
    }


def build_markdown(data: dict[str, Any]) -> str:
    analysis = build_analysis(data)
    total_summary = analysis["total_summary"]
    lap_summary = analysis["summary"]
    first_summary = analysis["first_half"]
    second_summary = analysis["second_half"]
    fast_laps = analysis["fast_laps"]
    drift = analysis["drift"]
    intervals = analysis["interval_candidates"]
    segment_stability_result = analysis["segment_stability"]
    risk_items = analysis["risk_flags"]

    lines = [
        "# COROS 圈速分析",
        "",
        f"- 活动：labelId `{data.get('labelId', '-')}`，sportType `{data.get('sportType', '-')}`",
        f"- 总览：{total_summary['distance_km']} km，均速 {total_summary['avg_pace']}，平均心率 {total_summary['avg_hr']}",
        f"- 圈速样本：{lap_summary['lap_count']} 圈，均速 {lap_summary['avg_pace']}，配速标准差 {lap_summary['pace_std_seconds']} 秒",
        "",
        "## 前后半程",
        "",
        f"- 前半程：{first_summary['distance_km']} km，{first_summary['avg_pace']}，平均心率 {first_summary['avg_hr']}",
        f"- 后半程：{second_summary['distance_km']} km，{second_summary['avg_pace']}，平均心率 {second_summary['avg_hr']}",
        f"- 漂移判断：{drift['level']}，心率变化 {drift['hr_delta_bpm']} bpm，配速变化 {drift['pace_delta_seconds_per_km']} 秒/km",
    ]
    if drift["notes"]:
        lines.extend(["", "## 风险标记", ""])
        lines.extend(f"- {note}" for note in drift["notes"])
    if risk_items:
        lines.extend(f"- [{item['severity']}] {item['detail']}" for item in risk_items)
    if analysis["certified_splits"]:
        lines.extend(["", "## 标准距离点用时", ""])
        for key, split in analysis["certified_splits"].items():
            lines.append(f"- {key}：{split['elapsed']}（{split['pace']}）")
    if analysis["finish_anomaly"].get("available"):
        lines.extend(["", "## 末段", ""])
        lines.append(f"- {analysis['finish_anomaly']['level']}：{analysis['finish_anomaly']['note']}")
    slowdown = analysis.get("slowdown_episodes")
    if slowdown and slowdown.get("available") and slowdown["episodes"]:
        lines.extend(["", "## 掉速段", ""])
        lines.append(
            f"- 基准配速 {slowdown['reference_pace']}，慢于 {slowdown['slow_threshold_pace']} 的连续整圈算一段；"
            f"共 {slowdown['episode_count']} 段，合计丢时约 {slowdown['total_lost_seconds']} 秒"
        )
        for item in slowdown["episodes"]:
            lines.append(
                f"- 第 {item['from_km']:.0f}-{item['to_km']:.0f} 公里：{item['pace']}，平均心率 {item['avg_hr']}"
                f"（段前 {item['hr_before']}），丢时 {item['lost_seconds']} 秒，签名 {item['signature']}"
            )
        seen: list[str] = []
        for item in slowdown["episodes"]:
            if item["signature"] not in seen:
                seen.append(item["signature"])
                lines.append(f"- {item['signature']}：{item['note']}")
    if segment_stability_result["five_km"].get("available"):
        item = segment_stability_result["five_km"]
        lines.extend(["", "## 5 km 分段稳定性", ""])
        lines.append(
            f"- {item['segment_count']} 段，均速 {item['avg_pace']}，配速波动 {item['pace_spread_seconds']} 秒，评级 {item['rating']}"
        )
    if intervals.get("available"):
        lines.extend(["", "## 间歇候选", ""])
        lines.append(
            f"- 快速段 {intervals['repeat_count']} 个，阈值 {intervals['threshold_pace']}，"
            f"后半衰减 {intervals['fade_seconds']} 秒（{intervals['fade_rating']}）"
        )
    if fast_laps:
        lines.extend(["", "## 快速段候选", ""])
        for item in fast_laps[:12]:
            lines.append(
                f"- 圈 {item['lap_index']}：{item['distance_km']} km，{item['pace']}，"
                f"平均心率 {item['avg_hr']}，最大心率 {item['max_hr']}"
            )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="分析 COROS 圈速 JSON，并输出中文 Markdown 摘要。")
    parser.add_argument("--input", help="输入 JSON 文件；省略时从 stdin 读取。")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON。")
    args = parser.parse_args()

    text = read_text(args.input).strip()
    if not text:
        parser.error("需要提供 queryActivityLapData 的 JSON 内容")
    data = json.loads(text)
    if args.json:
        print(json.dumps(build_analysis(data), ensure_ascii=False, indent=2))
    else:
        print(build_markdown(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
