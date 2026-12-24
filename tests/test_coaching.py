"""Offline end-to-end acceptance. All sessions and calendar replies are synthetic."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from itertools import product
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_athlete_context import build_context
from build_training_plan import build_plan, generate
from validate_plan import validate
from validate_prescription import session_from_plan, validate as check
from evaluate_context import build_evaluation
from garmin_to_bundle import build_bundle
from coros_sync import sync
from archive_snapshot import build_record, scan_violations, upsert, load_month
from coach import run
from gating_mcp import dispatch
from analyze_laps import build_analysis
from adaptive import reconcile, adjust
from training_insights import abilities, race_outlook


def example(name):
    return json.loads((ROOT / "examples" / (name + ".json")).read_text())


def bundle(day="2026-12-30", **changes):
    return {
        "as_of": day,
        "activities": [
            {"date": day, "label_id": "a", "distance_km": 8, "duration_min": 40, "session_type": "easy_run"}
        ],
        "recovery": {"recovery_percent": 95},
        **changes,
    }


def plan():
    return build_plan(example("plan-spec"))


class Safety(unittest.TestCase):
    def test_all_color_combinations(self):
        levels = ["green", "yellow", "red"]
        for ctx, claim in product(levels, repeat=2):
            rx = dict(example("prescription-safe"), readiness=claim)
            result = check(rx, {"readiness": {"level": ctx}})
            if "red" in (ctx, claim):
                self.assertFalse(result["valid"])
                self.assertEqual(result["readiness"], "red")
            elif ctx == "yellow" and claim == "green":
                self.assertFalse(result["valid"])
            else:
                self.assertTrue(result["valid"])

    def test_stop_only(self):
        for symptom in ("chest_pain", "pain_affects_gait", "pain_worsening"):
            ctx = build_context(bundle(subjective={symptom: True}))
            rx = example("prescription-safe")
            result = dispatch("validate_prescription", {"context": ctx, "prescription": rx})
            self.assertTrue(result["safe_fallback"]["stop_only"])
            self.assertNotIn("轻松跑", build_evaluation(ctx)["next_action"]["downshift_option"])

    def test_hidden_hard_and_empty(self):
        for s in [
            None,
            {},
            {"type": "unknown", "intensity": "easy"},
            {"type": "easy_run", "intensity": "easy", "duration_min": -1},
            {"type": "easy_run", "intensity": "easy", "duration_min": 30, "rpe_high": 9},
            {
                "type": "easy_run",
                "intensity": "easy",
                "steps": [{"type": "interval", "duration_min": 1, "intensity": "hard"}],
            },
        ]:
            self.assertFalse(check(dict(example("prescription-safe"), session=s))["valid"])

    def test_coverage_zero_and_old(self):
        zero = build_context(bundle(recovery={"recovery_percent": 0}))
        self.assertEqual(zero["readiness"]["level"], "yellow")
        stale = build_context(dict(example("athlete-bundle"), as_of="2026-12-21"))
        self.assertEqual(stale["coverage"]["level"], "low")
        self.assertFalse(stale["readiness"]["quality_allowed"])

    def test_hrv_and_windows(self):
        ctx = build_context(
            bundle(
                sleep_hrv=[
                    {"date": day, "average_hrv": v}
                    for day, v in [
                        ("2026-12-05", 70),
                        ("2026-12-10", 42),
                        ("2026-12-30", 40),
                        ("2026-12-30", 43),
                        ("2026-12-31", 35),
                    ]
                ]
            )
        )
        self.assertEqual(ctx["readiness"]["level"], "green")
        self.assertEqual(ctx["baselines"]["by_days"]["7"]["hrv"]["sample_count"], 1)
        self.assertEqual(ctx["baselines"]["by_days"]["28"]["hrv"]["sample_count"], 3)

    def test_source_and_tz(self):
        ctx = build_context(
            bundle(
                "2026-12-30T20:00:00Z",
                sleep=[
                    {"date": "2026-12-31", "source": "garmin", "duration_hours": 2},
                    {"date": "2026-12-30", "source": "coros", "duration_hours": 8},
                ],
            )
        )
        self.assertEqual(ctx["coverage"]["as_of"], "2026-12-31")
        self.assertEqual(ctx["baselines"]["sleep"]["median"], 8)

    def test_recent_quality_sleep_score(self):
        for data in [
            bundle(activities=[{"date": "2026-12-29", "session_type": "interval", "distance_km": 5}]),
            bundle(sleep=[{"date": "2026-12-30", "score": 40, "duration_hours": 7}]),
        ]:
            self.assertEqual(build_context(data)["readiness"]["level"], "yellow")

    def test_garmin_units_and_partial(self):
        raw = {
            "as_of": "2026-12-30",
            "activities": [
                {"date": "2026-12-30", "activityType": "running", "distance": 80},
                {"date": "2026-12-29", "activityType": "cycling", "distance": 60000},
            ],
            "endpoint_status": {"get_hrv_data": "failed"},
        }
        ctx = build_context(build_bundle(raw))
        self.assertEqual(ctx["baselines"]["training"]["total_distance_km"], 0.08)
        self.assertEqual(ctx["sources"][0]["status"], "partial")

    def test_archive_double_run(self):
        analysis = build_analysis(example("laps-marathon"))
        with tempfile.TemporaryDirectory() as tmp:
            for label in ("a", "b", "a"):
                analysis["activity"]["labelId"] = label
                rec = build_record(bundle(), None, None, analysis, "race_review", None, None)
                self.assertIn("slowdown_episodes", rec["analysis"])
                upsert(Path(tmp), rec)
            self.assertEqual(len(load_month(Path(tmp) / "2026-12.jsonl")), 2)
        self.assertTrue(scan_violations({"notes": "password=[placeholder]"}))


class Plans(unittest.TestCase):
    def test_grid_252(self):
        for kind, weeks, d, q in product(("full", "half", "5k", "10k"), (8, 12, 16), range(7), (1, 2, 3)):
            with self.subTest(kind=kind, weeks=weeks, weekday=d, q=q):
                spec = dict(
                    example("plan-spec"),
                    race_type=kind,
                    weeks=weeks,
                    fixed_slots=[],
                    quality_days=q,
                    race_date=str(date(2027, 3, 15) + timedelta(days=d)),
                )
                p = build_plan(spec)
                result = validate(p)
                self.assertTrue(result["valid"], result["errors"])
                for week in p["weeks"]:
                    self.assertAlmostEqual(sum(x["distance_km"] for x in week["days"]), week["total_km"])
                    self.assertEqual(week["training_km"], week["target_km"])

    def test_race_time_and_slot(self):
        p = plan()
        self.assertEqual(p["weeks"][-1]["days"][-1]["duration_min"], 180)
        self.assertEqual(p["weeks"][0]["days"][1]["session_type"], "interval")
        with self.assertRaises(ValueError):
            generate(dict(example("plan-spec"), race_type="ultra"))

    def test_broken_totals_spacing_and_hard_minutes(self):
        p = plan()
        p["weeks"][0]["days"][2]["distance_km"] += 2
        self.assertFalse(validate(p)["valid"])
        p = plan()
        p["weeks"][0]["days"][1]["hard_min"] = 200
        self.assertFalse(validate(p)["valid"])
        p = plan()
        p["weeks"][0]["days"][-1]["is_quality"] = True
        p["weeks"][1]["days"][0]["is_quality"] = True
        self.assertIn("间隔", str(validate(p)["errors"]))

    def test_unresolved_multiple_runs_and_coverage(self):
        p = plan()
        c = build_context(
            bundle(
                activities=[
                    {"date": "2026-12-29", "label_id": k, "distance_km": 5} for k in ("a", "b", "a")
                ]
            )
        )
        report = reconcile(p, c)
        self.assertEqual(report["sessions"][0]["status"], "confirm_match")
        self.assertEqual(report["sessions"][1]["status"], "unknown")
        report = reconcile(p, c, ["2026-12-30"], {"a": "2026-12-29", "b": "2026-12-29"})
        self.assertEqual(report["sessions"][0]["km"], 10)
        self.assertEqual(report["sessions"][1]["status"], "missed")

    def test_roll_forward_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"RUNNING_COACH_HOME": tmp}):
            p = plan()
            run("save", {"plan": p})
            data = bundle(
                activities=[
                    {"date": "2026-12-29", "label_id": "x", "distance_km": 14, "session_type": "interval"}
                ]
            )
            preview = run("adjust", {"bundle": data})
            rev = preview["revision"]
            self.assertTrue(rev["valid"], rev)
            self.assertTrue(rev["changes"])
            self.assertTrue(all(c["date"] >= "2026-12-30" for c in rev["changes"]))
            run("apply", {"revision": rev, "preview_id": preview["preview_id"], "confirm": True})
            self.assertNotEqual(run("load", {})["current"], p)
            with self.assertRaises(ValueError):
                run("apply", {"revision": rev, "preview_id": preview["preview_id"], "confirm": True})
            run("undo", {})
            self.assertEqual(run("load", {})["current"], p)

    def test_daily_checks_plan_and_medical_override(self):
        data = {
            "bundle": bundle(
                "2026-12-29",
                activities=[{"date": "2026-12-28", "distance_km": 3}],
                sleep=[{"date": "2026-12-29", "duration_hours": 8}],
                stress=[{"date": "2026-12-29", "stress": 25}],
                resting_hr=[{"date": "2026-12-29", "resting_hr": 50}],
            ),
            "plan": plan(),
        }
        self.assertEqual(run("daily", data)["action"]["type"], "interval")
        data["bundle"]["recovery"]["recovery_percent"] = 78
        self.assertEqual(run("daily", data)["action"]["type"], "easy_run")
        data["bundle"]["subjective"] = {"chest_pain": True}
        self.assertTrue(run("daily", data)["action"]["stop_only"])

    def test_missing_or_bad_watch_data_preserves_easy_run(self):
        p = plan()
        planned = p["weeks"][0]["days"][2]
        self.assertEqual(planned["session_type"], "easy_run")
        for readings in (
            {"activities": [], "recovery": {}},
            {
                "activities": [{"date": "2026-12-29", "distance_km": 6}],
                "recovery": {"recovery_percent": 78},
            },
            {
                "activities": [{"date": "2026-12-29", "distance_km": 6}],
                "recovery": {"recovery_percent": 125},
            },
            {"activities": [{"date": "2026-12-20", "distance_km": 6}], "recovery": {}},
        ):
            with self.subTest(readings=readings):
                data = bundle(planned["date"], **readings)
                result = run("daily", {"bundle": data, "plan": p})
                self.assertTrue(result["checked"]["valid"])
                self.assertEqual(result["action"]["duration_min"], planned["duration_min"])
                self.assertFalse(result["readiness"]["quality_allowed"])
                self.assertNotEqual(result["readiness"]["level"], "red")
                revision = run("adjust", {"bundle": data, "plan": p})["revision"]
                self.assertTrue(revision["valid"])
                self.assertEqual(revision["changes"], [])
        invalid = build_context(bundle(recovery={"recovery_percent": 125}))
        self.assertIn("recovery", invalid["coverage"]["missing"])
        self.assertEqual(invalid["readiness"]["level"], "green")

    def test_partial_coverage_keeps_planned_workout_and_actual_risk_can_override(self):
        day = "2026-12-29"
        data = {
            "bundle": bundle(
                day,
                activities=[{"date": "2026-12-28", "distance_km": 6}],
                recovery={},
                training_load=[{"date": "2026-12-28", "load_ratio": 1.05}],
            ),
            "plan": plan(),
        }
        result = run("daily", data)
        self.assertEqual(result["action"], session_from_plan(data["plan"]["weeks"][0]["days"][1]))
        self.assertTrue(result["readiness"]["existing_plan_allowed"])
        self.assertFalse(result["readiness"]["quality_allowed"])
        data["bundle"]["subjective"] = {"feels_normal": True}
        result = run("daily", data)
        self.assertLess(result["coverage"]["score"], 0.65)
        self.assertEqual(result["action"]["type"], "interval")
        self.assertEqual(result["readiness"]["quality_evidence"], "training_load_and_self_report")
        data["bundle"]["subjective"]["fatigue_score"] = 8
        self.assertEqual(run("daily", data)["action"]["type"], "easy_run")
        data["bundle"]["subjective"] = {"feels_normal": True, "pain_affects_gait": True}
        self.assertTrue(run("daily", data)["action"]["stop_only"])

    def test_sync_gap_preserves_workout_and_blocks_dose_increase(self):
        day = "2026-12-29"
        p = plan()
        scheduled = p["weeks"][0]["days"][1]
        for readings in (
            {"activities": [], "activity_status": "failed"},
            {"activities": [{"date": "2026-12-20", "distance_km": 6}]},
            {"activities": [{"date": "2026-12-27", "distance_km": 6}], "sleep": [], "sleep_hrv": []},
        ):
            with self.subTest(readings=readings):
                data = bundle(day, recovery={}, **readings)
                result = run("daily", {"bundle": data, "plan": p})
                self.assertTrue(result["checked"]["valid"])
                self.assertEqual(result["action"], session_from_plan(scheduled))
                self.assertFalse(run("adjust", {"bundle": data, "plan": p})["revision"]["changes"])
                ctx = build_context(data)
                rx = result["checked"]["prescription"]
                self.assertFalse(check(rx, ctx)["valid"])
                rx["session"]["duration_min"] += 10
                self.assertFalse(check(rx, ctx, planned_day=scheduled)["valid"])

    def test_missing_data_keeps_long_run_dose(self):
        p = plan()
        scheduled = next(day for day in p["weeks"][0]["days"] if day["session_type"] == "long_run")
        data = bundle(scheduled["date"], activities=[], recovery={})
        result = run("daily", {"bundle": data, "plan": p})
        self.assertEqual(result["action"], session_from_plan(scheduled))
        self.assertFalse(run("adjust", {"bundle": data, "plan": p})["revision"]["changes"])

    def test_unresolved_run_matching_does_not_reduce_future_workouts(self):
        p = plan()
        data = bundle(
            "2026-12-30",
            activities=[
                {"date": "2026-12-29", "label_id": "first", "distance_km": 6},
                {"date": "2026-12-29", "label_id": "second", "distance_km": 6},
            ],
            recovery={},
        )
        result = run("adjust", {"bundle": data, "plan": p})
        self.assertEqual(result["review"]["sessions"][-2]["status"], "confirm_match")
        self.assertEqual(result["revision"]["changes"], [])

    def test_confirmed_break_does_not_use_missing_data_exception(self):
        data = bundle("2026-12-29", activities=[], recovery={}, subjective={"break_days": 10})
        report = run("daily", {"bundle": data, "plan": plan()})
        self.assertFalse(report["readiness"]["existing_plan_allowed"])
        self.assertEqual(report["action"]["type"], "easy_run")

    def test_missing_data_does_not_hide_known_risk(self):
        day = "2026-12-30"
        p = plan()
        data = bundle(
            day,
            activities=[],
            recovery={},
            training_load=[{"date": day, "load_ratio": 1.7}],
        )
        self.assertEqual(run("daily", {"bundle": data, "plan": p})["action"]["type"], "rest")

    def test_race_segments_and_station(self):
        report = race_outlook(
            build_context(bundle()),
            {
                "race_type": "10k",
                "target_time_sec": 3000,
                "scenarios": [
                    {
                        "name": "坡道",
                        "segments": [{"from_km": 3, "to_km": 5, "extra_sec_per_km": 7}],
                        "stations": [{"km": 5, "seconds": 12}],
                    }
                ],
            },
        )
        self.assertEqual(report["scenarios"][0]["splits"][-1]["elapsed_sec"], 3026)

    def test_avoid_duplicate_adjustment(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"RUNNING_COACH_HOME": tmp}):
            run("save", {"plan": plan()})
            data = {
                "bundle": bundle(
                    activities=[{"date": "2026-12-29", "distance_km": 14, "session_type": "interval"}]
                )
            }
            preview = run("adjust", data)
            rev = preview["revision"]
            run("apply", {"revision": rev, "preview_id": preview["preview_id"], "confirm": True})
            self.assertEqual(run("adjust", data)["revision"]["changes"], [])

    def test_restart_after_injury(self):
        c = build_context(bundle(subjective={"break_days": 2, "injury_break": True}))
        p = plan()
        rev = adjust(p, c, reconcile(p, c))
        self.assertEqual(rev["stage"], "base")
        self.assertTrue(rev["changes"])

    def test_forecast_and_trends(self):
        rows = [
            {"date": "2026-12-" + day, "session_type": "race", "distance_km": 5, "elapsed_sec": v}
            for day, v in [("01", 1200), ("20", 1260)]
        ]
        for month, minutes in (("11", 30), ("12", 28)):
            for day in ("18", "22"):
                rows.append(
                    {
                        "date": f"2026-{month}-{day}",
                        "distance_km": 5,
                        "duration_min": minutes,
                        "avg_hr": 142,
                    }
                )
        ctx = build_context(bundle(activities=rows))
        report = race_outlook(ctx, {"race_type": "5k", "target_time_sec": 1200})
        self.assertEqual(report["forecast"]["goal_gap_sec"], 30)
        self.assertEqual(report["scenarios"][0]["splits"][-1]["elapsed_sec"], 1200)
        self.assertIsNone(race_outlook(ctx, {"race_type": "full"})["forecast"])
        self.assertEqual(abilities(ctx)["aerobic_pace_sec_km"]["delta"], -24)

    def test_aerobic_pace_excludes_trail_runs(self):
        """越野跑（数值 102 或字符串 trail_running）不参与有氧配速对比。
        2026-12 线上：app 把所有跑步的 sport_type 写成 100，35 km 越野赛被当成有氧跑，
        对比出「有氧配速快 4 分钟」的假进步。"""
        rows = []
        for month, minutes in (("11", 30), ("12", 28)):
            for day in ("18", "22"):
                rows.append(
                    {
                        "date": f"2026-{month}-{day}",
                        "distance_km": 5,
                        "duration_min": minutes,
                        "avg_hr": 142,
                    }
                )
        trail = {
            "date": "2026-11-20", "distance_km": 35, "duration_min": 420,
            "avg_hr": 141, "sport_type": 102,
        }
        for kind in (102, "102", "trail_running", "trail_run"):
            ctx = build_context(bundle(activities=rows + [dict(trail, sport_type=kind)]))
            aerobic = abilities(ctx)["aerobic_pace_sec_km"]
            self.assertEqual(aerobic["previous"]["n"], 2, kind)
            self.assertEqual(aerobic["current"]["n"], 2, kind)
            self.assertEqual(aerobic["delta"], -24, kind)


class Calendar(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.remote = "No training scheduled. No training plans"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.kw = {"root": tmp.name, "today": date(2026, 12, 25), "invoke": self.fake}
        self.ctx = build_context(
            bundle(
                "2026-12-25",
                sleep=[{"date": "2026-12-25", "duration_hours": 8}],
                stress=[{"date": "2026-12-25", "stress": 25}],
                resting_hr=[{"date": "2026-12-25", "resting_hr": 50}],
            )
        )
        self.plan = plan()

    def fake(self, tool, args):
        self.calls.append(tool)
        if tool.startswith("create"):
            self.remote = args["course"]["courseName"] if "course" in args else args["planInfo"]["planName"]
        return {"content": [{"text": self.remote}]}

    def test_preview_and_idempotent_commit(self):
        for day in ("2026-12-29", None):
            self.remote = "No training scheduled. No training plans"
            self.calls.clear()
            preview = sync(self.plan, self.ctx, day, **self.kw)
            self.assertEqual(len(self.calls), 1)
            self.assertTrue(self.calls[0].startswith("query"))
            result = sync(self.plan, self.ctx, day, preview["approval_id"], **self.kw)
            self.assertEqual(result["status"], "observed_after_write")
            self.assertEqual(
                sync(self.plan, self.ctx, day, preview["approval_id"], **self.kw)["status"],
                "already_attempted",
            )
            self.assertEqual(sum(t.startswith("create") for t in self.calls), 1)

    def test_calendar_changed_or_overlap(self):
        prev = sync(self.plan, self.ctx, **self.kw)
        self.remote = "Other plan"
        with self.assertRaises(ValueError):
            sync(self.plan, self.ctx, approval=prev["approval_id"], **self.kw)
        prev = sync(self.plan, self.ctx, **self.kw)
        with self.assertRaises(ValueError):
            sync(self.plan, self.ctx, approval=prev["approval_id"], **self.kw)
        self.assertTrue(all(t.startswith("query") for t in self.calls))

    def test_red_never_queries_calendar(self):
        self.ctx["readiness"]["level"] = "red"
        with self.assertRaises(ValueError):
            sync(self.plan, self.ctx, **self.kw)
        self.assertEqual(self.calls, [])

    def test_timeout_blocks_repeat(self):
        prev = sync(self.plan, self.ctx, **self.kw)

        def fail(tool, args):
            if tool.startswith("create"):
                raise OSError
            return self.fake(tool, args)

        self.kw["invoke"] = fail
        result = sync(self.plan, self.ctx, approval=prev["approval_id"], **self.kw)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(sync(self.plan, self.ctx, **self.kw)["status"], "already_attempted")
