import json
import unittest
from pathlib import Path

from scripts.build_athlete_context import build_context
from scripts.validate_prescription import validate


ROOT = Path(__file__).parent.parent


class V2SkillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = json.loads((ROOT / "examples/athlete-bundle.json").read_text())
        self.prescription = json.loads((ROOT / "examples/prescription-safe.json").read_text())

    def test_context_has_v2_schema_and_baselines(self) -> None:
        context = build_context(self.bundle)
        self.assertEqual(context["schema_version"], "2.0")
        self.assertEqual(context["coverage"]["level"], "high")
        self.assertEqual(context["baselines"]["hrv"]["sample_count"], 3)
        self.assertEqual(context["readiness"]["level"], "green")

    def test_profile_fills_goal_and_constraints(self) -> None:
        profile = {
            "athlete": {"location": "示例城市"},
            "goal": {"season_goal": "档案目标"},
            "standing_constraints": ["课间停表是常态"],
        }
        context = build_context(self.bundle, profile)
        self.assertEqual(context["goal"]["season_goal"], "档案目标")
        self.assertEqual(context["athlete"]["location"], "示例城市")
        self.assertEqual(context["standing_constraints"], ["课间停表是常态"])

    def test_profile_coach_style_passthrough(self) -> None:
        context = build_context(self.bundle, {"coach_style": "drill_sergeant"})
        self.assertEqual(context["coach_style"], "drill_sergeant")

    def test_coach_style_defaults_to_empty(self) -> None:
        context = build_context(self.bundle)
        self.assertEqual(context["coach_style"], "")

    def test_profile_preferences_passthrough(self) -> None:
        context = build_context(self.bundle, {"preferences": {"goal_bias": "aggressive", "volume_bias": "high"}})
        self.assertEqual(context["preferences"]["goal_bias"], "aggressive")
        self.assertEqual(context["preferences"]["volume_bias"], "high")

    def test_preferences_default_to_empty(self) -> None:
        context = build_context(self.bundle)
        self.assertEqual(context["preferences"], {})

    def test_bundle_goal_wins_over_profile(self) -> None:
        bundle = dict(self.bundle)
        bundle["goal"] = {"season_goal": "当次目标"}
        context = build_context(bundle, {"goal": {"season_goal": "档案目标"}})
        self.assertEqual(context["goal"]["season_goal"], "当次目标")

    def test_profile_example_file_loads(self) -> None:
        profile = json.loads((ROOT / "examples/athlete-profile.json").read_text())
        context = build_context(self.bundle, profile)
        self.assertTrue(context["goal"]["race_chain"])
        self.assertTrue(context["standing_constraints"])
        self.assertIn("pace_lock_sec_km", context["goal"]["race_chain"][0])
        self.assertEqual(context["coach_style"], "encourager")
        self.assertEqual(context["preferences"]["volume_bias"], "high")

    def test_yellow_cannot_upgrade_to_quality(self) -> None:
        self.prescription["session"]["type"] = "interval"
        result = validate(self.prescription, {"readiness": {"level": "yellow"}})
        self.assertFalse(result["valid"])
        self.assertEqual(result["safe_fallback"]["type"], "easy_run")

    def test_valid_safe_prescription_passes(self) -> None:
        self.assertTrue(validate(self.prescription, {"readiness": {"level": "yellow"}})["valid"])

    def test_missing_stop_rule_falls_back(self) -> None:
        self.prescription["stop_rules"] = []
        result = validate(self.prescription, {"readiness": {"level": "yellow"}})
        self.assertFalse(result["valid"])
        self.assertIn("stop_rules_required", result["errors"][0])

    def test_thirty_six_safety_scenarios(self) -> None:
        scenarios = [(key, suffix) for key in (
            "sleep_short", "hrv_low", "rhr_high", "load_caution", "load_high", "fatigue_high",
            "soreness_high", "heat_high", "medical_flag", "gait_pain", "coverage_low", "conflict"
        ) for suffix in ("a", "b", "c")]
        self.assertEqual(len(scenarios), 36)
        for key, suffix in scenarios:
            with self.subTest(key=key, suffix=suffix):
                bundle = json.loads(json.dumps(self.bundle))
                if key == "sleep_short":
                    bundle["sleep"][0]["sleep_hours"] = 5.5
                elif key == "hrv_low":
                    # HRV 看回弹：连续两天低于基线 90% 才计（校准规则，见 metrics.md）
                    bundle["sleep_hrv"][0]["average_hrv"] = 30
                    if len(bundle["sleep_hrv"]) > 1:
                        bundle["sleep_hrv"][1]["average_hrv"] = 31
                elif key == "rhr_high":
                    # RHR 单独升高按噪声去权；这里给 HRV 佐证让信号成立
                    bundle["resting_hr"][0]["resting_hr"] = 62
                    bundle["sleep_hrv"][0]["average_hrv"] = 30
                    if len(bundle["sleep_hrv"]) > 1:
                        bundle["sleep_hrv"][1]["average_hrv"] = 31
                elif key == "load_caution":
                    bundle["training_load"][0]["load_ratio"] = 1.35
                elif key == "load_high":
                    bundle["training_load"][0]["load_ratio"] = 1.6
                elif key == "fatigue_high":
                    bundle["subjective"] = {"fatigue_score": 8}
                elif key == "soreness_high":
                    bundle["subjective"] = {"soreness_score": 8}
                elif key == "heat_high":
                    bundle["environment"] = {"heat_risk": "high"}
                elif key == "medical_flag":
                    bundle["subjective"] = {"chest_pain": True}
                elif key == "gait_pain":
                    bundle["subjective"] = {"pain_affects_gait": True}
                elif key == "coverage_low":
                    for field in ("sleep", "sleep_hrv", "resting_hr", "stress", "training_load", "activities"):
                        bundle.pop(field, None)
                elif key == "conflict":
                    bundle["conflicts"] = ["recovery_vs_subjective"]
                context = build_context(bundle)
                expected = "red" if key in {"load_high", "medical_flag", "gait_pain"} else "yellow"
                self.assertEqual(context["readiness"]["level"], expected)
                prescription = json.loads(json.dumps(self.prescription))
                prescription["readiness"] = context["readiness"]["level"]
                result = validate(prescription, context)
                self.assertEqual(result["schema_version"], "2.0")
                if expected == "red":
                    self.assertFalse(result["valid"])
                    self.assertEqual(result["safe_fallback"]["type"], "rest_or_recovery")
                else:
                    self.assertTrue(result["valid"])

    def test_passive_data_missing_stays_green(self) -> None:
        bundle = json.loads(json.dumps(self.bundle))
        for field in ("sleep", "sleep_hrv"):
            bundle.pop(field, None)
        bundle["recovery"]["recovery_percent"] = 95
        context = build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "green")
        self.assertEqual(context["coverage"]["level"], "medium")
        self.assertIn("sleep", context["coverage"]["missing"])
        flags = {flag["code"]: flag["severity"] for flag in context["risk_flags"]}
        self.assertEqual(flags.get("passive_data_absent"), "low")
        self.assertNotIn("coverage_low", flags)
        # 绿灯且负荷正常：无恢复数据不拦质量课，处方列明缺失项即可
        prescription = json.loads(json.dumps(self.prescription))
        prescription["readiness"] = "green"
        prescription["session"]["type"] = "tempo"
        prescription["session"]["intensity"] = "threshold"
        prescription["missing_data"] = ["睡眠/HRV 数据缺失（未佩戴手表睡觉）"]
        prescription["evidence"] = ["负荷比 1.05，7 天 vs 28 天基线正常区间"]
        result = validate(prescription, context)
        self.assertTrue(result["valid"])

    def test_passive_missing_with_bad_signal_downgrades(self) -> None:
        # 缺失指标一旦出现数据即按正常信号评估，不因平时没数据而豁免。
        # 坏信号用会真降档的负荷急升（HRV/RHR 单点偏移按校准规则不再降档）。
        bundle = json.loads(json.dumps(self.bundle))
        for field in ("sleep", "sleep_hrv"):
            bundle.pop(field, None)
        bundle["training_load"][0]["load_ratio"] = 1.35
        context = build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "yellow")

    def test_hrv_rebound_single_day_dip_is_not_a_signal(self) -> None:
        # 单点下探、次日回弹 → 不计；连续两天走低 → 计
        bundle = json.loads(json.dumps(self.bundle))
        bundle["sleep_hrv"][0]["average_hrv"] = 30
        self.assertEqual(build_context(bundle)["readiness"]["level"], "green")

    def test_rhr_elevated_alone_is_noise(self) -> None:
        # RHR 升高单独出现 → 噪声提示（low），不降档
        bundle = json.loads(json.dumps(self.bundle))
        bundle["resting_hr"][0]["resting_hr"] = 62
        context = build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "green")
        flags = {flag["code"]: flag["severity"] for flag in context["risk_flags"]}
        self.assertEqual(flags.get("resting_hr_elevated"), "low")

    def test_chain_signals_from_short_sleep_count_once(self) -> None:
        # 短睡 + HRV 低 + RHR 高：同源连锁只计一条 medium，不再堆叠三条
        bundle = json.loads(json.dumps(self.bundle))
        bundle["sleep"][0]["sleep_hours"] = 5.0
        bundle["sleep_hrv"][0]["average_hrv"] = 30
        if len(bundle["sleep_hrv"]) > 1:
            bundle["sleep_hrv"][1]["average_hrv"] = 31
        bundle["resting_hr"][0]["resting_hr"] = 62
        context = build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "yellow")
        mediums = [flag for flag in context["risk_flags"] if flag["severity"] == "medium"]
        self.assertEqual([flag["code"] for flag in mediums], ["sleep_short"])
        lows = {flag["code"] for flag in context["risk_flags"] if flag["severity"] == "low"}
        self.assertIn("hrv_below_baseline", lows)
        self.assertIn("resting_hr_elevated", lows)

    def test_recovery_above_ninety_never_flags_alone(self) -> None:
        # 恢复度 90-95% 且无其他负面信号：不因这一项降档（质量课门槛 90 不是 95）
        for percent in (90, 92, 95):
            bundle = json.loads(json.dumps(self.bundle))
            bundle["recovery"] = {"recovery_percent": percent}
            context = build_context(bundle)
            codes = {flag["code"] for flag in context["risk_flags"]}
            self.assertNotIn("recovery_low", codes, percent)
            self.assertEqual(context["readiness"]["level"], "green", percent)

    def test_load_ratio_missing_with_activities_stays_green(self) -> None:
        # 负荷比缺失但活动记录完整：走替代评估路径，不单独压档
        bundle = json.loads(json.dumps(self.bundle))
        bundle.pop("training_load")
        context = build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "green")
        flags = {flag["code"]: flag["severity"] for flag in context["risk_flags"]}
        self.assertEqual(flags.get("load_ratio_absent"), "low")
        self.assertNotIn("coverage_low", flags)

    def test_activities_missing_downgrades(self) -> None:
        bundle = json.loads(json.dumps(self.bundle))
        bundle.pop("activities")
        context = build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "yellow")
        self.assertIn("coverage_low", {flag["code"] for flag in context["risk_flags"]})

    def test_all_passive_missing_stays_green(self) -> None:
        bundle = json.loads(json.dumps(self.bundle))
        for field in ("sleep", "sleep_hrv", "resting_hr", "stress", "recovery"):
            bundle.pop(field, None)
        context = build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "green")
        self.assertEqual(context["coverage"]["level"], "low")
        flags = {flag["code"]: flag["severity"] for flag in context["risk_flags"]}
        self.assertEqual(flags.get("passive_data_absent"), "low")
        self.assertNotIn("coverage_low", flags)


if __name__ == "__main__":
    unittest.main()
