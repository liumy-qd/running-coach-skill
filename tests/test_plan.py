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


if __name__ == "__main__":
    unittest.main()
