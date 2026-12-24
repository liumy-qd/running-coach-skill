#!/usr/bin/env python3
"""训练计划脚本测试：build_training_plan.py 的确定性数学 + validate_plan.py 的阈值执法。

背景：周期倒排、增幅护栏、taper、质量课间隔在全部竞品里都是确定性数学
（见 sprots/竞品调研-训练计划生成.md），没有一家交给 LLM 自由发挥。
校验器独立于生成器：生成器自己取整越界，都被校验器当场抓住过。
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_plan_mod = load("build_training_plan")
validate_plan_mod = load("validate_plan")

SPEC = {
    "race_date": "2027-03-21",
    "race_name": "春季全马（合成）",
    "race_type": "full",
    "weeks": 12,
    "start_week_km": 50,
    "peak_week_km": 70,
    "fixed_slots": [{"weekday": "周二", "type": "间歇", "venue": "训练营"}],
    "quality_days": 2,
}


class TestBuildPlan(unittest.TestCase):
    def setUp(self):
        self.plan = build_plan_mod.build_plan(SPEC)

    def test_race_day_is_marked_race(self):
        race_days = [d for w in self.plan["weeks"] for d in w["days"]
                     if d["session_type"] == "race"]
        self.assertEqual(len(race_days), 1)
        self.assertEqual(race_days[0]["date"], SPEC["race_date"])

    def test_weekly_increase_never_breaks_cap(self):
        """生成器自己就不得突破 +10%：取整向下，减量周后的 current 同步取整。"""
        targets = [w["target_km"] for w in self.plan["weeks"]]
        for prev, cur in zip(targets, targets[1:]):
            if cur > prev:
                self.assertLessEqual((cur - prev) / prev, 0.10 + 1e-9, f"{prev} → {cur}")

    def test_taper_relative_to_achieved_peak(self):
        targets = [w["target_km"] for w in self.plan["weeks"]]
        peak = max(targets)
        last_two = targets[-3:-1]  # 比赛周不计入常规 taper
        self.assertLessEqual(targets[-1],peak*.30)
        for t in last_two:
            self.assertLessEqual(t / peak, 0.70 + 1e-9)
            self.assertGreaterEqual(t / peak, 0.55 - 1e-9)

    def test_fixed_slots_land_on_their_weekday(self):
        """固定课是硬槽位：每个周二都有课，且标 is_fixed_slot。"""
        for week in self.plan["weeks"]:
            tuesdays = [d for d in week["days"] if d["weekday"] == "周二"]
            self.assertEqual(len(tuesdays), 1)
            self.assertTrue(tuesdays[0]["is_fixed_slot"])
            self.assertNotEqual(tuesdays[0]["session_type"], "rest")

    def test_long_run_share_within_cap(self):
        for week in self.plan["weeks"]:
            week_km = week["target_km"]
            for d in week["days"]:
                if d["session_type"] == "long_run":
                    self.assertLessEqual(d["distance_km"] / week_km, 0.35 + 1e-9)


class TestValidatePlan(unittest.TestCase):
    def _valid_plan(self):
        return build_plan_mod.build_plan(SPEC)

    def test_generated_plan_passes(self):
        result = validate_plan_mod.validate(self._valid_plan())
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["errors"], [])

    def test_catches_over_increase(self):
        plan = self._valid_plan()
        weeks = plan["weeks"]
        for w in weeks[3:]:
            w["phase"] = "build"
        weeks[4]["target_km"] = round(weeks[3]["target_km"] * 1.35, 1)
        result = validate_plan_mod.validate(plan)
        self.assertFalse(result["valid"])
        self.assertTrue(any("增幅" in e for e in result["errors"]))

    def test_catches_quality_gap(self):
        plan = self._valid_plan()
        week = plan["weeks"][2]
        # 把质量课硬塞到相邻两天
        qdays = [d for d in week["days"] if d["is_quality"]]
        if len(qdays) >= 2:
            qdays[1]["date"] = (date.fromisoformat(qdays[0]["date"]) + timedelta(days=1)).isoformat()
            qdays[1]["weekday"] = build_plan_mod.weekday_cn(date.fromisoformat(qdays[1]["date"]))
            result = validate_plan_mod.validate(plan)
            self.assertFalse(result["valid"])
            self.assertTrue(any("间隔" in e for e in result["errors"]))
        else:
            # 用例前提不满足时给质量课手动加一天
            week["days"].append(build_plan_mod._day(
                date.fromisoformat(qdays[0]["date"]) + timedelta(days=1),
                "threshold", True, week["phase"], 8.0, "阈值"))
            result = validate_plan_mod.validate(plan)
            self.assertTrue(any("间隔" in e for e in result["errors"]))

    def test_catches_missing_race_day(self):
        plan = self._valid_plan()
        for week in plan["weeks"]:
            for d in week["days"]:
                if d["session_type"] == "race":
                    d["session_type"] = "long_run"
        result = validate_plan_mod.validate(plan)
        self.assertFalse(result["valid"])
        self.assertTrue(any("race" in e for e in result["errors"]))


class TestDynamicPlan(unittest.TestCase):
    three = ["周二", "周四", "周日"]

    def plan(self, **options):
        spec = dict(mode="base", start_date="2026-12-21", start_week_km=30)
        spec.update(options)
        p = build_plan_mod.build_plan(spec)
        result = validate_plan_mod.validate(p)
        self.assertTrue(result["valid"], result["errors"])
        return p

    def rejected(self, plan, reason):
        result = validate_plan_mod.validate(plan)
        self.assertFalse(result["valid"])
        self.assertIn(reason, str(result["errors"]))

    def test_rolling_calendar_and_no_race(self):
        for mode in ("base", "maintain", "restart"):
            for offset in range(7):
                anchor = str(date(2026, 12, 21) + timedelta(days=offset))
                p = self.plan(mode=mode, start_date=anchor, race_date=None,
                              race_type="full", target_time_sec=10000, race_name="合成赛事")
                self.assertEqual((p["mode"], len(p["weeks"]), p["end_date"]), (mode, 4, "2027-01-17"))
                self.assertEqual((p["race_date"], p["race_type"], p["target"]), (None, "", {}))
                self.assertNotEqual(p["race_name"], "合成赛事")
                for week in p["weeks"]:
                    for d in week["days"]:
                        self.assertNotIn(d["session_type"], ("race", "race_pace"))
                        if d["date"] < anchor:
                            self.assertEqual(d["distance_km"], 0)

    def test_no_remaining_days_in_partial_week(self):
        p = self.plan(start_date="2026-12-27", available_days=["周一", "周三", "周五"])
        self.assertEqual(p["weeks"][0]["training_km"], 0)
        self.assertLessEqual(p["weeks"][1]["training_km"], 31.5)

    def test_low_frequency_both_paths(self):
        for mode in ("base", "race"):
            for q in (None, 0, 1, 2):
                spec = dict(mode=mode, available_days=self.three, long_day="周日",
                            race_date="2027-03-14" if mode == "race" else "",
                            weekday_minutes=30, weekend_minutes=90, easy_pace_sec_km=360)
                if q is not None:
                    spec["quality_days"] = q
                p = self.plan(**spec)
                self.assertIn("3跑", str(p["notes"]))
                self.assertEqual(p["weeks"][0]["quality_count"], int(bool(q)))
                for w in p["weeks"]:
                    if w["phase"] == "race_week":
                        continue
                    self.assertLessEqual(w["quality_count"], int(bool(q)))
                    self.assertLessEqual(w["training_km"], 15.3)
                    long = w["days"][-1]
                    self.assertEqual(long["session_type"], "long_run")
                    self.assertLessEqual(long["distance_km"], w["training_km"] * 0.35 + 1e-8)
                    self.assertEqual(long["distance_km"], max(d["distance_km"] for d in w["days"]))

    def test_strategy_and_recovery_volume(self):
        plans = {s: self.plan(strategy=s) for s in ("balanced", "foundation", "endurance", "recovery")}
        self.assertEqual(plans["foundation"]["weeks"][0]["quality_count"], 0)
        self.assertIn("tempo", [d["session_type"] for d in plans["endurance"]["weeks"][0]["days"]])
        self.assertGreater(plans["endurance"]["weeks"][0]["days"][-1]["distance_km"],
                           plans["balanced"]["weeks"][0]["days"][-1]["distance_km"])
        for plan, km in ((plans["recovery"], 24), (self.plan(mode="restart"), 15),
                         (self.plan(mode="restart", strategy="recovery"), 15)):
            self.assertEqual(plan["weeks"][0]["training_km"], km)
            self.assertFalse(any(w["quality_count"] for w in plan["weeks"]))
        p = self.plan(mode="maintain", weekday_minutes=120, weekend_minutes=180)
        self.assertEqual([w["training_km"] for w in p["weeks"]], [30, 30, 30, 23.4])

    def test_race_partial_start_and_slots(self):
        p = self.plan(mode="race", race_date="2027-03-14", start_date="2026-12-24",
                      available_days=self.three, long_day="周日", weekday_minutes=35,
                      weekend_minutes=50, threshold_pace_sec_km=300,
                      fixed_slots=[{"weekday": "周二", "type": "阈值"}])
        self.assertEqual(p["weeks"][0]["days"][1]["session_type"], "rest")
        self.assertEqual(p["weeks"][1]["days"][1]["reference_pace_sec_km"], 300)
        self.assertEqual(p["fixed_slots"], p["fixed"])
        for w in p["weeks"]:
            for j, d in enumerate(w["days"]):
                if d["session_type"] != "race":
                    self.assertLessEqual(d["distance_km"] * 375, (35 if j < 5 else 50) * 60)

    def test_conflicts_rejected(self):
        hard = [{"weekday": "周二", "type": "间歇"}]
        for opts in (dict(weekday_minutes=0), dict(weekend_minutes=True), dict(weekday_minutes=30.5),
                     dict(weekday_minutes=1), dict(quality_days=0, fixed_slots=hard),
                     dict(fixed_slots=hard + [{"weekday": "周四", "type": "阈值"}]),
                     dict(long_day="周二", fixed_slots=hard), dict(long_day="周一"),
                     dict(race_date="2027-03-14"), dict(mode="race", race_date="2026-12-30"),
                     dict(fixed_slots=[{"weekday": "周二", "type": "马配"}])):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.plan(available_days=self.three, **opts)

    def test_independent_calendar_slot_and_time_checks(self):
        p = self.plan()
        p["target"] = {"time_sec": 3000}
        self.rejected(p, "比赛目标")
        p = self.plan()
        p["end_date"] = "2027-01-18"
        self.rejected(p, "起止日期")
        p = self.plan(fixed_slots=[{"weekday": "周二", "type": "间歇"}])
        p["weeks"][0]["days"][1]["session_type"] = "threshold"
        self.rejected(p, "固定课型")
        p = self.plan()
        p["weekday_minutes"] = 10
        self.rejected(p, "分钟数")
        p = self.plan()
        p["weeks"][0]["days"][1]["duration_min"] -= 1
        self.rejected(p, "配速不符")

    def test_recomputed_totals_do_not_hide_short_long_or_two_hard_days(self):
        p = self.plan(available_days=self.three)
        days = p["weeks"][0]["days"]
        for j, km in ((1, 10.5), (6, 9.5)):
            days[j].update(distance_km=km, duration_min=round(km * 6))
        self.rejected(p, "短于")
        p = self.plan(available_days=self.three, quality_days=1)
        w = p["weeks"][0]
        w["days"][3].update(session_type="threshold", hard_min=3, repeats=1,
                            is_quality=True, intensity="high")
        w.update(build_plan_mod.totals(w["days"]))
        self.rejected(p, "质量课超过上限")


class TestTransitionWeek(unittest.TestCase):
    def test_bridge_scales_time_limited_week(self):
        data = dict(mode="race", race_date="2027-04-11", weeks=16, start_week_km=40,
                    available_days=["周二", "周四", "周日"], weekday_minutes=60, weekend_minutes=105)
        normal = build_plan_mod.build_plan(data)["weeks"][0]
        light = build_plan_mod.build_plan(dict(data, transition_week=True))["weeks"][0]
        self.assertLessEqual(light["training_km"], normal["training_km"] * .8)
        self.assertEqual(light["quality_count"], 0)

    def test_only_first_week_is_a_bridge(self):
        ordinary = build_plan_mod.build_plan(SPEC)
        adjusted = build_plan_mod.build_plan(dict(SPEC, transition_week=True))
        first = adjusted["weeks"][0]
        self.assertLess(first["training_km"], ordinary["weeks"][0]["training_km"])
        self.assertTrue(all(d["session_type"] in ("easy_run", "rest") for d in first["days"]))
        self.assertGreater(adjusted["weeks"][1]["quality_count"], 0)
        self.assertTrue(validate_plan_mod.validate(adjusted)["valid"])
        ordinary["transition_week"] = True
        self.assertFalse(validate_plan_mod.validate(ordinary)["valid"])


if __name__ == "__main__":
    unittest.main()
