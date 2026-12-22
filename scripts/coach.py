#!/usr/bin/env python3
"""CLI and MCP entry point for planning, reconciliation, insights and reviewed sync."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_athlete_context import build_context
from build_training_plan import generate
from validate_plan import validate
from adaptive import reconcile, adjust, versions
from training_insights import abilities, race_outlook
from coros_sync import sync
from archive_snapshot import read_archive, resolve_archive_dir
from validate_prescription import easy_dose_exceeded, session_from_plan, validate as validate_prescription
from evaluate_context import build_evaluation
from coaching_v3 import diagnose, goal_history, update_focus, adjustment
from coaching_store import persist as persist_coaching_state, read_saved


def daily(plan, context, review):
    """Reconcile the scheduled day with current readiness before proposing any training."""
    date = context["coverage"]["as_of"]
    session = next((d for w in plan["weeks"] for d in w["days"] if d["date"] == date), None)
    evaluation = build_evaluation(context)
    ready = context["readiness"]
    medical = evaluation["readiness"]["action"] == "stop"
    done = any(s["date"] == date and s["km"] is not None for s in review["sessions"])
    keep_easy = (
        session
        and session["session_type"] == "easy_run"
        and ready["easy_plan_allowed"]
        and not easy_dose_exceeded(session, "yellow")
    )
    restricted = not (ready["quality_allowed"] or keep_easy or ready["existing_plan_allowed"])
    reasons = [f["detail"] for f in context["risk_flags"] if f.get("detail")]
    if not session or medical or done or ready["level"] == "red" or session["session_type"] == "rest":
        candidate = {"type": "rest", "intensity": "rest"}
        if not session:
            reasons.append("该日期不在计划内，先确认安排。")
        if done:
            reasons.append("今天已有活动记录，先复盘，不自动追加训练。")
    elif restricted:
        candidate = {
            "type": "easy_run",
            "intensity": "easy",
            "duration_min": min(30, session["duration_min"] or 30),
        }
        if session["session_type"] == "race" or context["restart"]["injury"]:
            candidate = {"type": "rest", "intensity": "rest"}
    else:
        candidate = session_from_plan(session)
    window = context["baselines"]["by_days"]["7"]
    rx = {
        "schema_version": "2.0",
        "decision": "rest_or_recovery"
        if candidate["type"] == "rest"
        else "downshift"
        if restricted
        else "as_planned",
        "readiness": ready["level"],
        "confidence": context["coverage"]["score"],
        "session": candidate,
        "evidence_window": {"start": window["start"], "end": date},
        "evidence": [
            {
                "source": context["baselines"]["source"],
                "training": window["training"],
                "load_ratio": context["baselines"]["training"]["latest_load_ratio"],
                "quality_basis": ready["quality_evidence"],
            }
        ],
        "stop_rules": [evaluation["next_action"]["stop_rule"]],
        "downshift_option": evaluation["next_action"]["downshift_option"],
        "missing_data": context["coverage"]["missing"],
        "feedback_questions": evaluation["next_action"]["feedback_questions"],
        "next_checkpoint": "完成后核对实跑，次日重新晨检",
    }
    checked = validate_prescription(rx, context, planned_day=session)
    return {
        "date": date,
        "readiness": ready,
        "coverage": context["coverage"],
        "reasons": reasons,
        "checked": checked,
        "action": checked["prescription"]["session"] if checked["valid"] else checked["safe_fallback"],
    }


def run(action, data):
    if action == "generate":
        spec = dict(data["spec"])
        ctx = build_context(data["bundle"], data.get("profile")) if data.get("bundle") else None
        if ctx:
            w = ctx["baselines"]["by_days"]["28"]["training"]
            if "start_week_km" not in spec:
                if not data.get("complete_28d") or not w["total_distance_km"]:
                    raise ValueError("请提供起始周量或确认近 28 天完整覆盖")
                spec["start_week_km"] = round(w["total_distance_km"] / 4, 1)
            threshold = ctx["fitness"].get("threshold_pace_sec_km")
            if threshold:
                spec.setdefault("threshold_pace_sec_km", threshold)
        result = generate(spec)
        if ctx and result.get("valid") and result.get("plan"):
            result["diagnosis"] = diagnose(ctx, data.get("records", []), "progression", result["plan"])
        return result
    if action == "validate":
        return validate(data["plan"])
    if action in ("load", "save", "apply", "undo"):
        return versions(
            action,
            data.get("plan"),
            data.get("revision"),
            preview_id=data.get("preview_id"),
            confirm=data.get("confirm"),
        )
    context = data.get("context") if action in ("diagnose", "goal-history", "focus", "adjustment") else None
    if not context:
        context = build_context(data["bundle"], data.get("profile"))
    history = data.get("records", [])
    if data.get("use_archive"):
        history = read_archive(resolve_archive_dir(None), 90, today=context["coverage"]["as_of"])
    history = [r for r in history if not r.get("sources") or context["baselines"]["source"] in r["sources"]]
    if action == "diagnose":
        return diagnose(context, history, data.get("question", "readiness"), data.get("plan"))
    if action in ("goal-history", "focus") and data.get("persist") is True:
        return persist_coaching_state(action, context, data, history)
    if action in ("goal-history", "focus"):
        goals, items = read_saved(context) if data.get("use_saved") is True else ([], [])
        if action == "goal-history":
            return goal_history(context, data["spec"], data.get("history", goals), history)
        return update_focus(context, data.get("items", items), data.get("event"))
    if action == "adjustment":
        if "revision" in data:
            return adjustment(
                context, data["revision"], data.get("decision", "pending"), data.get("review")
            )
        active = versions("load")
        if not active["revisions"]:
            raise ValueError("没有已应用的调课记录")
        review = reconcile(
            active["current"], context, data.get("observed_dates", []), data.get("assignments")
        )
        return adjustment(context, active["revisions"][-1], "confirmed", review)
    if action in ("daily", "insights", "race", "review", "adjust") and history:
        # Enrich existing samples without counting overlapping weekly snapshots twice.
        merged = {}
        standalone = []
        origin = context["baselines"]["source"]
        for item in [a for r in history for a in r.get("activities", [])] + context["training_history"][
            "activities"
        ]:
            if item.get("source_device", origin) != origin:
                continue
            ident = str(item.get("label_id") or item.get("labelId") or item.get("activityId") or "")
            if ident:
                merged.setdefault(ident, {}).update(item)
            elif item in context["training_history"]["activities"]:
                standalone.append(item)
        enriched = build_context(dict(data["bundle"], activities=list(merged.values()) + standalone))
        context["training_history"]["activities"] = enriched["training_history"]["activities"]
    if action == "insights":
        return abilities(context, history)
    if action == "race":
        return race_outlook(context, data["spec"], data.get("analysis"))
    plan = data.get("plan")
    active = None
    if not plan:
        active = versions("load")
        plan = active["current"]
    if action == "sync":
        if active and active["revisions"]:
            raise ValueError("已有局部调课，先按变更重建并校验完整计划")
        return sync(
            plan,
            context,
            data.get("date"),
            data.get("approval_id"),
            data.get("acknowledge_overlap") is True,
        )
    prescriptions = {
        r["date"]: r["prescription"]
        for r in history
        if r.get("record_type") == "daily_check" and r.get("prescription")
    }
    review = reconcile(
        plan, context, data.get("observed_dates", []), data.get("assignments"), prescriptions
    )
    if action == "daily":
        result = validate(active["base"] if active else plan)
        if not result["valid"]:
            return result
        return daily(plan, context, review)
    if action == "review":
        return review
    if action == "adjust":
        revision = adjust(
            plan,
            context,
            review,
            data.get("horizon", 14),
            data.get("unavailable", []),
            base=active["base"] if active else None,
        )
        preview = versions("preview", revision=revision, version=active["version"]) if active else {}
        return {"review": review, "revision": revision, **preview}
    raise ValueError("未知操作")


def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "action",
        choices="generate validate save load apply undo daily review adjust insights race sync diagnose goal-history focus adjustment".split(),
    )
    p.add_argument("--input")
    args = p.parse_args()
    try:
        raw = (
            Path(args.input).read_text()
            if args.input
            else ("" if args.action in ("load", "undo") else sys.stdin.read())
        )
        result = run(args.action, json.loads(raw or "{}"))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return (
            0
            if result.get("valid", True)
            and (not isinstance(result.get("revision"), dict) or result["revision"].get("valid", True))
            and result.get("status") != "uncertain"
            else 1
        )
    except (ValueError, KeyError, TypeError, OSError) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
