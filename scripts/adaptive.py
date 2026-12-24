"""Match sessions, prepare conservative rolling revisions and retain local versions."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, timedelta
from uuid import uuid4

from coaching_store import home, locked, write_state
from build_athlete_context import is_quality, is_run, as_float
from plan_rules import QUALITY, MAX_LONG_SHARE, MAX_QUALITY_SHARE, totals, down
from validate_plan import validate


def day_of(context):
    return date.fromisoformat(context["coverage"]["as_of"])


def reconcile(plan, context, observed_dates=(), assignments=None, prescriptions=None):
    """Only explicit coverage justifies 'missed'. Multiple runs need explicit matching."""
    today = day_of(context)
    assignments = assignments or {}
    prescriptions = prescriptions or {}
    groups = defaultdict(list)
    seen = set()
    for row in context["training_history"]["activities"]:
        if not is_run(row):
            continue
        key = str(row.get("label_id") or row.get("labelId") or row.get("activityId") or "")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        day = assignments.get(key) or row.get("session_id") or row["date"]
        groups[day].append((row, bool(key and key in assignments or row.get("session_id"))))
    matched = []
    counters = {"fixed": Counter(), "other": Counter()}
    for week in plan["weeks"]:
        for d in week["days"]:
            day = d["date"]
            if day > today.isoformat():
                continue
            entries = groups.pop(day, [])
            rows = [r for r, _ in entries]
            prescribed = prescriptions.get(day, {})
            goal = prescribed.get("session") or d
            kind = goal.get("type", d["session_type"])
            km = round(sum(as_float(r.get("distance_km")) or 0 for r in rows), 3)
            minutes = round(sum(as_float(r.get("duration_min")) or 0 for r in rows), 1)
            planned = goal.get("distance_km")
            duration = goal.get("duration_min")
            delta = (
                round(km - planned, 3)
                if planned is not None and rows and all("distance_km" in r for r in rows)
                else None
            )
            dt = (
                round(minutes - duration, 1)
                if duration and rows and all("duration_min" in r for r in rows)
                else None
            )
            quality = any(is_quality(r) for r in rows)
            known = any(
                r.get("session_type") or r.get("intensity") or r.get("is_quality") is not None for r in rows
            )
            mismatch = any(r.get("session_type") and r["session_type"] != kind for r in rows)
            if not rows:
                if kind == "rest":
                    continue
                status = "missed" if day in observed_dates else "unknown"
            elif len(entries) > 1 and not all(linked for _, linked in entries):
                status = "confirm_match"
            elif kind == "rest":
                status = "extra"
            elif (delta or 0) > 0 or (dt or 0) > 0 or (quality and kind not in QUALITY):
                status = "over"
            elif mismatch or (known and quality != (kind in QUALITY)):
                status = "changed"
            elif (delta is not None and delta < 0) or (delta is None and dt is not None and dt < 0):
                status = "short"
            elif not known or (delta is None and dt is None):
                status = "unverified"
            else:
                status = "completed"
            counters["fixed" if d["is_fixed_slot"] else "other"][status] += 1
            matched.append(
                {
                    "date": day,
                    "status": status,
                    "planned": kind,
                    "fixed": d["is_fixed_slot"],
                    "km": km if rows else None,
                    "minutes": minutes if rows else None,
                    "delta_km": delta,
                    "delta_min": dt,
                    "quality": quality,
                    "intensity_known": known,
                    "rpe": [r["rpe"] for r in rows if r.get("rpe") is not None],
                }
            )
    counts = counters["fixed"] + counters["other"]
    denominator = sum(counts[s] for s in ("completed", "missed", "over", "changed", "short"))
    return {
        "sessions": matched,
        "by_slot": counters,
        "unmatched_dates": sorted(groups),
        "verified_sessions": denominator,
        "completion_rate": round(counts["completed"] / denominator, 3) if denominator else None,
    }


def restrict(day, reason, scale=1.0, stop=False):
    km = 0 if stop else down(day["distance_km"] * scale)
    rest = km == 0
    minutes = 0 if rest else max(1, int((day.get("duration_min") or day["distance_km"] * 6) * scale))
    for k in ("repeats", "goal_pace_sec_km", "reference_pace_sec_km"):
        day.pop(k, None)
    day.update(
        session_type="rest" if rest else "easy_run",
        intensity="rest" if rest else "easy",
        is_quality=False,
        hard_min=0,
        duration_min=minutes,
        distance_km=km,
        description="暂停训练" if rest else "轻松跑，可提前结束",
        reason=reason,
    )


def adjust(plan, context, review, horizon=14, unavailable=(), base=None):
    valid = validate(base or plan)
    if not valid["valid"]:
        return valid
    if horizon not in (7, 14):
        raise ValueError("horizon 只支持 7 或 14 天")
    today = day_of(context)
    end = today + timedelta(days=horizon - 1)
    readiness = context["readiness"]
    keep_schedule = readiness["quality_allowed"] or readiness.get("existing_plan_allowed", False)
    restart = context["restart"]
    stage = restart["stage"]
    scale = {"resume": 1, "repeat_week": 0.8, "previous_phase": 0.7, "base": 0.5}[stage]
    recent = [s for s in review["sessions"] if 0 <= (today - date.fromisoformat(s["date"])).days < 7]
    confirmed_overage = [s for s in recent if s["status"] in ("over", "extra")]
    excess = sum(max(0, s["delta_km"] or 0) for s in confirmed_overage)
    too_much = bool(confirmed_overage)
    # Rechecking the same evidence must not take another portion off the next workout.
    prior_dates = {d.get("adjusted_on") for w in plan["weeks"] for d in w["days"] if d.get("adjusted_on")}
    if today.isoformat() in prior_dates:
        too_much = False
        excess = 0
    done = {s["date"] for s in review["sessions"] if s["km"] is not None or s["status"] == "missed"}
    stop = any(f["code"] in ("medical_red_flag", "gait_altering_pain") for f in context["risk_flags"])
    changes = []
    warnings = []
    projected = []
    for week in plan["weeks"]:
        days = deepcopy(week["days"])
        editable = []
        for d in days:
            day = date.fromisoformat(d["date"])
            if not today <= day <= end or d["date"] in done or d["session_type"] == "rest":
                continue
            editable.append(d)
            if d["session_type"] == "race":
                if (
                    not keep_schedule
                    or stage != "resume"
                    or d["date"] in unavailable
                ):
                    warnings.append("比赛日需重新确认，不自动执行")
                continue
            if stop or d["date"] in unavailable or (day == today and readiness["level"] == "red"):
                restrict(d, "医疗警讯，停训待评估" if stop else "不可训练或红灯", stop=True)
            elif d.get("adjusted_on") == today.isoformat():
                continue
            elif stage != "resume":
                restrict(d, "停训重启，先核实状态", min(scale, 0.8))
            elif day == today and not keep_schedule:
                if d["session_type"] != "easy_run" or not readiness.get("easy_plan_allowed"):
                    restrict(d, "晨检限制", 0.7)
            elif too_much and (d["is_quality"] or d["session_type"] == "long_run"):
                restrict(d, "近期已确认超量，保留课位并降低剂量", 0.7)
                too_much = False
            elif excess > 0 and not d["is_fixed_slot"] and not d["is_quality"]:
                km = d["distance_km"]
                restrict(d, "抵扣近期额外跑量", max(0, 1 - excess / km))
                excess = max(0, excess - (km - d["distance_km"]))
        if not editable:
            continue
        # A change can shrink the denominator. Eliminate an unsafe remaining session
        # rather than adding easy mileage to satisfy a percentage.
        for d in editable:
            t = totals(days)
            if d["session_type"] == "long_run" and d["distance_km"] > t["training_km"] * MAX_LONG_SHARE:
                restrict(d, "调整后长跑占比超限", 0.6)
        for d in editable:
            if (
                d["is_quality"]
                and d["session_type"] != "race"
                and totals(days)["hard_min"]
                > MAX_QUALITY_SHARE * sum(x["duration_min"] for x in days if x["session_type"] != "race")
            ):
                restrict(d, "调整后高强度占比超限")
        for before, after in zip(week["days"], days):
            if before != after:
                after["adjusted_on"] = today.isoformat()
                changes.append(
                    {"date": after["date"], "before": before, "after": after, "reason": after["reason"]}
                )
        projected.append({"week_start": week["week_start"], **totals(days)})
    revision = {
        "start": today.isoformat(),
        "end": end.isoformat(),
        "changes": changes,
        "projected_weeks": projected,
        "warnings": warnings,
        "stage": stage,
        "requires_recheck": stop or bool(warnings) or (restart["confirm_gap"] and bool(changes)),
    }
    return {**revision, **check_revision(plan, revision, done)}


def check_revision(plan, revision, frozen=()):
    """Revisions may only remove training. Original periodization stays immutable."""
    base = {d["date"]: d for w in plan["weeks"] for d in w["days"]}
    errors = []
    if (date.fromisoformat(revision["end"]) - date.fromisoformat(revision["start"])).days not in (6, 13):
        errors.append("调课范围不是 7 或 14 天")
    seen = set()
    for c in revision["changes"]:
        day = c["date"]
        old = base[day]
        new = c["after"]
        if (
            day in seen
            or day in frozen
            or not revision["start"] <= day <= revision["end"]
            or old != c["before"]
            or new["date"] != day
            or new["is_fixed_slot"] != old["is_fixed_slot"]
            or old["session_type"] == "race"
            or new["session_type"] not in ("rest", "easy_run")
            or (new["session_type"] == "rest") != (new["distance_km"] == 0 and new["duration_min"] == 0)
            or new["is_quality"]
            or new["hard_min"]
            or new["intensity"] not in ("easy", "rest")
            or not 0 <= new["distance_km"] <= old["distance_km"]
            or not 0 <= new["duration_min"] <= old["duration_min"]
        ):
            errors.append("调课越界 " + day)
        seen.add(day)
    actual = effective(plan, [revision])
    for w in actual["weeks"]:
        rows = [d for d in w["days"] if d["session_type"] != "race"]
        if any(
            d["session_type"] == "long_run" and d["distance_km"] > w["training_km"] * MAX_LONG_SHARE + 1e-8
            for d in rows
        ):
            errors.append("本周调整后长距离占比超限，需人工复核")
        if w["hard_min"] > sum(d["duration_min"] for d in rows) * MAX_QUALITY_SHARE:
            errors.append("本周调整后质量课占比超限，需人工复核")
    return {"valid": not errors, "errors": errors}


def effective(plan, revisions):
    out = deepcopy(plan)
    lookup = {d["date"]: d for w in out["weeks"] for d in w["days"]}
    for revision in revisions:
        for change in revision["changes"]:
            day = lookup[change["date"]]
            day.clear()
            day.update(change["after"])
    for week in out["weeks"]:
        data = totals(week["days"])
        if data["training_km"] != week["target_km"]:
            week.setdefault("original_target_km", week["target_km"])
            week["target_km"] = data["training_km"]
        week.update(data)
    return out


def versions(action, plan=None, revision=None, root=None, *, preview_id=None, confirm=False, version=None):
    """Bind one reviewed preview to one generation of the saved plan, including after undo."""
    path = home(root) / "active-plan.json"
    with locked(path) as state:
        current_version = state.get("version", "legacy")
        if action == "save":
            result = validate(plan)
            if not result["valid"]:
                return result
            if state.get("base") == plan:
                return {"valid": True, "unchanged": True}
            state.pop("preview", None)
            state = {"base": plan, "revisions": [], "previous": state}
        elif not state:
            raise ValueError("还没有保存计划")
        elif action == "load":
            return {
                "base": state["base"], "version": current_version,
                "revisions": state["revisions"],
                "current": effective(state["base"], state["revisions"]),
            }
        elif action == "undo":
            if state["revisions"]:
                state["revisions"].pop()
            elif state["previous"]:
                state = state["previous"]
            else:
                raise ValueError("无可撤销版本")
        elif action == "preview":
            if version != current_version:
                raise ValueError("计划已变更，请重新预览")
            state.pop("preview", None)
            preview_id = None
            if revision.get("valid") is True and revision.get("requires_recheck") is False and revision.get("changes"):
                preview_id = uuid4().hex
                state["preview"] = {"id": preview_id, "version": version, "revision": revision}
            write_state(path, state)
            return {"preview_id": preview_id, "version": version}
        elif action == "apply":
            preview = state.get("preview")
            if confirm is not True or not preview or preview_id != preview["id"] or preview["version"] != current_version:
                raise ValueError("缺少明确确认或调课预览已失效，请重新预览")
            approved = preview["revision"]
            if json.dumps(revision, sort_keys=True, allow_nan=False) != json.dumps(approved, sort_keys=True):
                raise ValueError("调课内容与预览不一致")
            result = check_revision(effective(state["base"], state["revisions"]), approved)
            if not result["valid"]:
                return result
            state["revisions"].append(approved)
        else:
            raise ValueError("未知计划操作")
        state.pop("preview", None)
        state["version"] = uuid4().hex
        write_state(path, state)
        return {"valid": True, "revision": len(state["revisions"]), "version": state["version"]}
