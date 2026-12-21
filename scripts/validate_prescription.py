#!/usr/bin/env python3
"""Validate a TrainingPrescription against deterministic safety gates."""

from __future__ import annotations

import argparse
import json
import math
from datetime import date
from pathlib import Path
from typing import Any


QUALITY_TYPES = {"workout", "interval", "threshold", "tempo", "race_pace", "race"}
LONG_TYPES = {"long_run", "long"}
HARD_INTENSITIES = {"threshold", "interval", "hard", "tempo", "race", "race_pace", "high"}
DECISIONS = {"as_planned", "downshift", "rest_or_recovery", "ask"}
RECOVERY_SESSIONS = {"rest", "rest_or_recovery", "walk", "recovery"}
READINESS_RANK = {"green": 1, "yellow": 2, "red": 3}


def conservative(reason: str, readiness: str = "red") -> dict[str, Any]:
    return {
        "schema_version": "2.0",
        "valid": False,
        "decision": "rest_or_recovery" if readiness == "red" else "downshift",
        "readiness": readiness,
        "errors": [reason],
        "safe_fallback": {
            "type": "rest_or_recovery" if readiness == "red" else "easy_run",
            "duration_min": 20 if readiness == "red" else 30,
            "intensity": "low",
            "stop_rules": ["疼痛影响步态、头晕胸痛、异常气短或热湿不适时立即停止。"],
        },
    }


def check_session(item, level, errors, depth=0, parent_easy=False):
    if not isinstance(item, dict) or depth > 3:
        errors.append("invalid_session_structure")
        return
    kind = item.get("type")
    intensity = item.get("intensity")
    allowed = (
        QUALITY_TYPES | LONG_TYPES | RECOVERY_SESSIONS | {"easy_run", "easy", "steady", "recovery_run"}
    )
    if depth:
        allowed = allowed | {"warmup", "cooldown", "repeat", "jog"}
    if not isinstance(kind, str) or kind not in allowed:
        errors.append("unknown_session_type")
        return
    easy = (
        parent_easy or level != "green" or kind in RECOVERY_SESSIONS | {"easy_run", "easy", "recovery_run"}
    )
    light = {"low", "easy", "recovery", "rest"}
    if kind == "rest" and intensity is None:
        intensity = "rest"
    if not isinstance(intensity, str) or intensity not in light | HARD_INTENSITIES | {"moderate", "steady"}:
        errors.append("unknown_intensity")
    elif easy and (intensity not in light or kind in QUALITY_TYPES | LONG_TYPES | {"steady"}):
        errors.append("session_exceeds_easy_limit")
    steps = item.get("steps", [])
    if any(k in item for k in ("intervals", "sets", "segments", "workouts", "exercises")):
        errors.append("unsupported_session_structure")
    if not isinstance(steps, list):
        errors.append("invalid_steps")
        return
    if (
        not steps
        and kind not in {"rest", "rest_or_recovery"}
        and not any(item.get(k) for k in ("duration_min", "distance_km"))
    ):
        errors.append("dose_required")
    if kind == "rest" and (steps or item.get("duration_min") or item.get("distance_km")):
        errors.append("rest_has_training")
    for key in (
        "duration_min",
        "distance_km",
        "pace_low",
        "pace_high",
        "hr_low",
        "hr_high",
        "rpe_low",
        "rpe_high",
        "rpe",
        "repeat",
    ):
        val = item.get(key)
        if val is None or (kind == "rest" and val == 0):
            continue
        if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
            errors.append("invalid_" + key)
        elif key.startswith("rpe") and val > (4 if easy else 10):
            errors.append("rpe_exceeds_limit")
        elif key == "repeat" and type(val) is not int:
            errors.append("invalid_repeat")
    for key in ("pace", "hr", "rpe"):
        low, high = item.get(key + "_low"), item.get(key + "_high")
        if isinstance(low, (int, float)) and isinstance(high, (int, float)) and low > high:
            errors.append("inverted_" + key)
    for child in steps:
        check_session(child, level, errors, depth + 1, easy)


def easy_dose_exceeded(session, level):
    if level == "green":
        return False

    def total(item, field, depth=0):
        if depth > 3 or not isinstance(item, dict):
            return 0
        own = item.get(field) or 0
        repeat = item.get("repeat", 1)
        children = item.get("steps", [])
        if type(own) not in (int, float) or type(repeat) != int or not isinstance(children, list):
            return 0
        return max(own, sum(total(child, field, depth + 1) for child in children)) * repeat

    return total(session, "duration_min") >= 90 or total(session, "distance_km") >= 18


def session_from_plan(day):
    session = {
        "type": day["session_type"],
        "intensity": day["intensity"],
        "duration_min": day["duration_min"],
        "distance_km": day["distance_km"],
        "purpose": day["description"],
    }
    for field in ("hard_min", "repeats", "goal_pace_sec_km", "reference_pace_sec_km"):
        if day.get(field) is not None:
            session[field] = day[field]
    return session


def validate(
    prescription: dict[str, Any],
    context: dict[str, Any] | None = None,
    *,
    planned_day: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(prescription, dict):
        return conservative("invalid_prescription")
    context = context or {}
    errors: list[str] = []
    readiness = str(
        prescription.get("readiness") or context.get("readiness", {}).get("level") or "yellow"
    ).lower()
    decision = str(prescription.get("decision") or "ask")
    session = prescription.get("session") if isinstance(prescription.get("session"), dict) else {}
    session_type = str(session.get("type") or "")
    required = [
        "decision",
        "readiness",
        "confidence",
        "session",
        "evidence_window",
        "stop_rules",
        "downshift_option",
        "missing_data",
        "feedback_questions",
        "next_checkpoint",
    ]
    context_readiness = context.get("readiness") or {}
    context_level = str(context_readiness.get("level") or "").lower()
    # The plan workflow passes a validated day separately. An LLM-provided
    # prescription alone cannot turn missing data into a quality session.
    keeping_plan = (
        planned_day is not None
        and readiness == context_level
        and readiness in {"green", "yellow"}
        and decision == "as_planned"
        and context_readiness.get("existing_plan_allowed") is True
        and planned_day["date"] == context.get("coverage", {}).get("as_of")
        and session == session_from_plan(planned_day)
    )
    check_session(session, "green" if keeping_plan else readiness, errors)
    try:
        window = prescription["evidence_window"]
        if date.fromisoformat(window["start"]) > date.fromisoformat(window["end"]):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        errors.append("invalid_evidence_window")
    errors.extend(f"missing:{key}" for key in required if key not in prescription)
    confidence = prescription.get("confidence")
    if type(confidence) not in (int, float) or not 0 <= float(confidence) <= 1:
        errors.append("confidence must be between 0 and 1")
    if readiness not in {"green", "yellow", "red"}:
        errors.append("readiness must be green, yellow, or red")
    # 处方 readiness 只允许比上下文更保守（如用户口头反馈疼痛时主动降档），
    # 不得更乐观：防止模型谎报/漏写 readiness 绕过 yellow/red 强度上限。
    if (
        context_level in READINESS_RANK
        and readiness in READINESS_RANK
        and READINESS_RANK[readiness] < READINESS_RANK[context_level]
    ):
        errors.append("readiness_more_optimistic_than_context")
    if decision not in DECISIONS:
        errors.append("decision must be one of as_planned, downshift, rest_or_recovery, ask")
    if decision == "rest_or_recovery" and session_type not in RECOVERY_SESSIONS:
        errors.append("decision_session_mismatch")
    if readiness == "red" and decision not in {"rest_or_recovery", "ask"}:
        errors.append("red_decision_requires_recovery")
    if readiness == "red" and session_type not in RECOVERY_SESSIONS:
        errors.append("red_readiness_allows_recovery_only")
    if not keeping_plan and readiness == "yellow" and session_type in QUALITY_TYPES | LONG_TYPES:
        errors.append("yellow_readiness_disallows_quality_or_long_session")
    intensity = str(session.get("intensity") or "").lower()
    if readiness == "red" and intensity and intensity not in {"low", "recovery", "easy", "rest"}:
        errors.append("red_readiness_disallows_hard_intensity")
    if not keeping_plan and readiness == "yellow" and intensity in HARD_INTENSITIES:
        errors.append("yellow_readiness_disallows_hard_intensity")
    has_alternative_evidence = (
        context_readiness.get("quality_allowed") is True
        and context_readiness.get("quality_evidence") == "training_load_and_self_report"
        and confidence == context.get("coverage", {}).get("score")
    )
    if (
        session_type in QUALITY_TYPES | LONG_TYPES
        and isinstance(confidence, (int, float))
        and float(confidence) < 0.65
        and not has_alternative_evidence
        and not keeping_plan
    ):
        errors.append("quality_or_long_session_requires_higher_confidence")
    if session_type in QUALITY_TYPES | LONG_TYPES and (
        not isinstance(prescription.get("evidence"), list) or not any(prescription.get("evidence") or [])
    ):
        errors.append("quality_or_long_session_requires_evidence")
    if (
        not isinstance(prescription.get("stop_rules"), list)
        or not prescription.get("stop_rules")
        or not all(isinstance(rule, str) and rule.strip() for rule in prescription["stop_rules"])
    ):
        errors.append("stop_rules_required")
    if (
        not isinstance(prescription.get("downshift_option"), str)
        or not prescription.get("downshift_option").strip()
    ):
        errors.append("downshift_option_required")
    if not isinstance(prescription.get("feedback_questions"), list) or not prescription.get(
        "feedback_questions"
    ):
        errors.append("feedback_questions_required")
    if (
        not isinstance(prescription.get("next_checkpoint"), str)
        or not prescription.get("next_checkpoint").strip()
    ):
        errors.append("next_checkpoint_required")
    flags = context.get("risk_flags") or []
    medical = any(
        isinstance(f, dict) and f.get("code") in {"medical_red_flag", "gait_altering_pain"} for f in flags
    )
    if medical:
        result = conservative("medical_or_gait_risk_requires_recovery")
        result["safe_fallback"].update(
            duration_min=0, stop_only=True, stop_rules=["立即停止训练，寻求专业评估。"]
        )
        return result
    if (
        not keeping_plan
        and context_level == "green"
        and context_readiness.get("quality_allowed") is False
        and session_type in QUALITY_TYPES | LONG_TYPES
    ):
        errors.append("quality_not_cleared")
    if (
        session_type in QUALITY_TYPES | LONG_TYPES
        and context
        and context.get("coverage", {}).get("as_of")
        and not errors
    ):
        if window["end"] != context["coverage"]["as_of"]:
            errors.append("stale_evidence_window")
    if not keeping_plan and easy_dose_exceeded(
        session, "yellow" if context_readiness.get("quality_allowed") is False else readiness
    ):
        errors.append("easy_dose_exceeded")
    if errors:
        level = max((context_level, readiness), key=lambda v: READINESS_RANK.get(v, 0))
        return conservative(";".join(errors), level if level in {"red", "yellow"} else "red")
    return {"schema_version": "2.0", "valid": True, "errors": [], "prescription": prescription}


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a running-coach TrainingPrescription.")
    parser.add_argument("--input", required=True, help="Prescription JSON path.")
    parser.add_argument("--context", help="Optional AthleteContext JSON path.")
    args = parser.parse_args()
    prescription = json.loads(Path(args.input).read_text(encoding="utf-8"))
    context = json.loads(Path(args.context).read_text(encoding="utf-8")) if args.context else {}
    result = validate(prescription, context)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
