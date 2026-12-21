"""COROS scheduling bridge. Preview is read-only. Never retry an ambiguous write."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import date, timedelta, datetime, timezone
from pathlib import Path

from plan_rules import TITLES, QUALITY
from archive_snapshot import scan_violations
from validate_plan import validate


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


def call(tool, args):
    try:
        reply = subprocess.run(
            [
                "coros-mcp",
                "call-tool",
                "--tool",
                tool,
                "--arguments-json",
                json.dumps(args, ensure_ascii=False),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if reply.returncode:
            raise ValueError("COROS 调用失败，请检查授权和目录")
        result = json.loads(reply.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ValueError("COROS 无响应或格式异常，请回读确认") from None
    if (
        not isinstance(result, dict)
        or result.get("isError")
        or result.get("error")
        or not result.get("content")
    ):
        raise ValueError("COROS 未返回有效结果，请回读确认")
    return result


def section(unit, value, zone, kind=2):
    if value <= 0:
        raise ValueError("课段长度必须大于零")
    return {
        "sectionType": kind,
        "targetType": unit,
        "targetValue": int(value),
        "intensityType": 1,
        "sectionIntensity": zone,
    }


def course(day):
    kind = day["session_type"]
    if kind == "rest":
        raise ValueError("休息日无需创建训练")
    if kind not in QUALITY or kind == "race":
        sections = [section(1, round(day["distance_km"] * 1000), 3 if kind == "race" else 2)]
    else:
        reps = day["repeats"]
        if not 1 <= reps <= 20:
            raise ValueError("重复次数超限")
        hard = day["hard_min"] * 60
        recovery = min(90, (day["duration_min"] * 60 - hard) // (reps + 2))
        remaining = day["duration_min"] * 60 - hard - recovery * reps
        work = section(2, hard // reps, {"interval": 5, "threshold": 4, "race_pace": 3, "tempo": 3}[kind])
        sections = [
            section(2, remaining // 2, 2, 1),
            {"intervalGroup": True, "repeats": reps, "sets": [work, section(2, recovery, 1, 3)]},
            section(2, remaining - remaining // 2, 2, 4),
        ]
    return {
        "courseName": TITLES[kind],
        "courseDescription": day["description"],
        "sportType": 1,
        "sections": sections,
    }


def compact(day):
    return day.strftime("%Y%m%d")


def payload(plan, today, day=None):
    result = validate(plan)
    if not result["valid"] or scan_violations(plan):
        raise ValueError("计划未通过校验或包含敏感字段")
    weeks = plan["weeks"]
    if day:
        chosen = date.fromisoformat(day)
        if not 0 <= (chosen - today).days <= 90:
            raise ValueError("单次课须在本地今天起 90 天内")
        found = next((d for w in weeks for d in w["days"] if d["date"] == day), None)
        if not found:
            raise ValueError("不在计划内")
        return "createScheduledWorkout", {"date": compact(chosen), "course": course(found)}
    start = date.fromisoformat(weeks[0]["week_start"])
    if not 0 <= (start - today).days <= 14 or not 4 <= len(weeks) <= 16:
        raise ValueError("周期同步要求 4–16 周且在 14 天内开始")
    periods = []
    courses = []
    for w in weeks:
        monday = date.fromisoformat(w["week_start"])
        phase = {"base": 2, "build": 3, "peak": 4, "taper": 5, "race_week": 5}[w["phase"]]
        if not periods or periods[-1]["phaseType"] != phase:
            periods.append({"phaseType": phase, "startDate": int(compact(monday)), "durationWeeks": 0})
        periods[-1].update(
            endDate=int(compact(monday + timedelta(days=6))), durationWeeks=periods[-1]["durationWeeks"] + 1
        )
        for d in w["days"]:
            if d["session_type"] != "rest":
                courses.append(dict(course(d), dayNo=(date.fromisoformat(d["date"]) - start).days))
    return "createTrainingPlan", {
        "planInfo": {
            "planName": plan["race_name"][:60],
            "planOverview": "分阶段跑步训练。每天按恢复状态复核，必要时减少训练。",
            "planStartDate": int(compact(start)),
            "totalWeeks": len(weeks),
        },
        "phaseInfo": {"periodization": periods},
        "courseList": courses,
    }


def snapshot(tool, args, invoke):
    if tool == "createScheduledWorkout":
        return invoke("queryTrainingSchedule", {"startDate": args["date"], "endDate": args["date"]})
    query = {"statusList": [0, 1]}
    pages = []
    while True:
        page = invoke("queryTrainingPlanLibrary", query)
        pages.append(page)
        structured = page.get("structuredContent") or page
        if not structured.get("hasMore"):
            return pages
        cursor = structured.get("nextCursor")
        if not cursor or cursor == query.get("cursor") or len(pages) >= 50:
            raise ValueError("未能核实全部已有计划")
        query = dict(query, cursor=cursor)


def sync(
    plan, context, day=None, approval=None, acknowledge_overlap=False, invoke=call, root=None, today=None
):
    if today is None:
        try:
            from zoneinfo import ZoneInfo

            today = datetime.now(ZoneInfo(context["timezone"])).date()
        except ImportError:
            if context["timezone"] != "Asia/Shanghai":
                raise ValueError("请安装 zoneinfo 时区支持")
            today = datetime.now(timezone(timedelta(hours=8))).date()
    if context.get("coverage", {}).get("as_of") != today.isoformat():
        raise ValueError("同步前请刷新今日晨检")
    ready = context["readiness"]
    if ready["level"] == "red" or any(f.get("severity") == "high" for f in context["risk_flags"]):
        raise ValueError("红灯暂停同步")
    tool, args = payload(plan, today, day)
    if (not ready.get("quality_allowed") or context["coverage"]["score"] < 0.65) and (
        not day or args["course"]["courseName"] != TITLES["easy_run"]
    ):
        raise ValueError("当前仅允许单次轻松课")
    if day == today.isoformat() and any(
        r["date"] == day for r in context["training_history"]["activities"]
    ):
        raise ValueError("当天已有活动记录，请先复盘，避免重复追加课表")
    before = snapshot(tool, args, invoke)
    prior = json.dumps(before, ensure_ascii=False)
    empty = (
        ("no training" in prior.lower() or "no workouts" in prior.lower())
        if day
        else "no training plans" in prior.lower()
    )
    key = digest([tool, args])
    fingerprint = digest([key, before, today.isoformat()])
    directory = (
        Path(root or os.environ.get("RUNNING_COACH_HOME") or Path.home() / ".running-coach") / "sync"
    )
    receipt = directory / (key + ".json")
    if receipt.exists():
        return {"status": "already_attempted", "receipt": json.loads(receipt.read_text()), "retry": False}
    if not approval:
        return {
            "status": "preview",
            "tool": tool,
            "payload": args,
            "approval_id": fingerprint,
            "overlap_review_required": not empty,
            "notes": [
                "先查看已有日程和可能重叠的计划，核对日期、心率分区、质量课时长及全程安排。",
                "质量课按时间执行，公里为估算。确认后才允许写入。",
            ],
        }
    if fingerprint != approval:
        raise ValueError("日程或待写内容已变化，重新预览")
    if not empty and not acknowledge_overlap:
        raise ValueError("已有日程或无法排除冲突，需核实并单独确认")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with receipt.open("x") as f:
        json.dump({"status": "pending"}, f)
    status = "uncertain"
    try:
        invoke(tool, args)
        after = snapshot(tool, args, invoke)
        name = args["course"]["courseName"] if day else args["planInfo"]["planName"]
        if (
            digest(after) != digest(before)
            and name in json.dumps(after, ensure_ascii=False)
            and name not in prior
        ):
            status = "observed_after_write"
    except (ValueError, OSError, subprocess.TimeoutExpired):
        pass
    result = {"status": status, "retry": False, "check_details": True}
    receipt.write_text(json.dumps(result))
    return result
