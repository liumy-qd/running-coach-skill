"""扩充用户画像回归：不同水平/目标/数据完整度/手表形态下的管线适应性。

画像矩阵（水平 × 数据完整度 × 数据形态 × 脏数据），全部合成数据、不触网：
- P1 新手零基础（新表 3 天，仅跑步时戴）
- P2 减重跑者（走跑混合）
- P3 破三全马选手（赛前减量，数据齐全）
- P4 越野跑者（长距离越野，无爬升字段）
- P5 伤后重返（停跑 4 周后 2 次轻松跑）
- P6 佳明国内形态（training-status 无 acuteLoad → 活动级负荷推导，走 garmin_to_bundle 归一）
- P7 不戴表睡觉（仅活动 + 负荷比）
- P8 空数据新用户（全缺失）
- P9 医学警讯（胸痛）/ P10 负荷急升
- P11 脏数据 / P12 元数据缺失（当前行为的已知边界，见各断言注释）
- P13 推导窗口覆盖门：观察不足 28 天时不推导负荷比，走替代评估且不压档
- 校验器 readiness 一致性：处方不得比上下文更乐观（升级拦截）

本文件只新增画像与行为快照，不修改既有测试。
"""
import importlib.util
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TODAY = "2026-11-11"


def load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, str(ROOT / relative))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


garmin_to_bundle = load("personas_garmin", "scripts/garmin_to_bundle.py")
build_athlete_context = load("personas_context", "scripts/build_athlete_context.py")
evaluate_context = load("personas_eval", "scripts/evaluate_context.py")
validate_prescription = load("personas_validate", "scripts/validate_prescription.py")


def days_sequence(end: str, count: int):
    anchor = date.fromisoformat(end)
    return [(anchor - timedelta(days=back)).isoformat() for back in range(count - 1, -1, -1)]


def steady_activities(days_back: int, load_value: float = 80.0, rest_weekdays: tuple = (2, 4)):
    """稳态跑者活动：每周 5 跑（周二/周四休），每次同配同负荷，适合验证负荷推导口径。"""
    end = date.fromisoformat(TODAY)
    activities = []
    for back in range(days_back):
        day = end - timedelta(days=back)
        if day.weekday() in rest_weekdays:
            continue
        activities.append({
            "activityId": 9000 - back,
            "startTimeLocal": day.isoformat() + "T18:00:00",
            "activityType": {"typeKey": "running"},
            "distance": 10000, "duration": 3000, "activityTrainingLoad": load_value,
        })
    return list(reversed(activities))


def full_data_bundle(**overrides):
    """P3 破三选手：7 天连续数据，恢复 92、负荷比 0.9-1.1。"""
    bundle = {
        "as_of": TODAY, "request_type": "race-plan", "timezone": "Asia/Shanghai",
        "sleep": [{"date": day, "duration_hours": 7.5} for day in days_sequence(TODAY, 7)],
        "sleep_hrv": [{"date": day, "average_hrv": 65 + index % 3} for index, day in enumerate(days_sequence(TODAY, 7))],
        "resting_hr": [{"date": day, "resting_hr": 48} for day in days_sequence(TODAY, 7)],
        "stress": [{"date": day, "stress": 25} for day in days_sequence(TODAY, 7)],
        "recovery": {"recovery_percent": 92},
        "training_load": [{"date": day, "load_ratio": 0.9 + index % 3 / 10} for index, day in enumerate(days_sequence(TODAY, 7))],
        "activities": [
            {"date": day, "distance_km": 10 + index % 7, "duration_min": 55, "sport_type": "run"}
            for index, day in enumerate(days_sequence(TODAY, 7))
        ],
        "fitness": {"vo2max": 61.0},
        "goal": {"event": "全马", "date": "2026-12-06", "target": "sub-3"},
    }
    bundle.update(overrides)
    return bundle


def quality_prescription(readiness="green", session_type="interval", intensity="high", confidence=0.85, **session_extra):
    return {
        "decision": "as_planned", "readiness": readiness, "confidence": confidence,
        "session": {"type": session_type, "intensity": intensity, "duration_min": 60, **session_extra},
        "evidence_window": {"start": "2026-11-04", "end": TODAY},
        "evidence": ["近 7 天负荷比 0.9-1.1，同类质量课完成正常"],
        "stop_rules": ["疼痛影响步态、心率异常飙升、头晕胸痛立即停止"],
        "downshift_option": "降级为 30 分钟轻松跑",
        "missing_data": [], "feedback_questions": ["体感 RPE 多少？"],
        "next_checkpoint": "明天晨检",
    }


def flags_of(context):
    return {flag["code"]: flag["severity"] for flag in context["risk_flags"]}


class TestPersonaReadiness(unittest.TestCase):
    """画像 → build_athlete_context → evaluate_context 的门控行为。"""

    def evaluate(self, bundle):
        context = build_athlete_context.build_context(bundle)
        evaluation = evaluate_context.build_evaluation(context)
        return context, evaluation

    # --- P1 新手零基础 ------------------------------------------------------
    def test_p1_beginner_stays_green_with_low_coverage(self):
        """活动在、被动指标缺：按数据缺失分级不压档（green），但覆盖度低可见。"""
        bundle = {
            "as_of": TODAY, "request_type": "daily-check",
            "activities": [
                {"date": "2026-11-09", "distance_km": 3.0, "duration_min": 25, "sport_type": "run"},
                {"date": "2026-11-10", "distance_km": 3.5, "duration_min": 28, "sport_type": "run"},
                {"date": TODAY, "distance_km": 4.0, "duration_min": 32, "sport_type": "run"},
            ],
        }
        context, evaluation = self.evaluate(bundle)
        self.assertEqual(context["readiness"]["level"], "green")
        flags = flags_of(context)
        self.assertEqual(flags.get("passive_data_absent"), "low")
        self.assertEqual(flags.get("load_ratio_absent"), "low")
        self.assertNotIn("coverage_low", flags)
        self.assertEqual(context["coverage"]["level"], "low")
        self.assertEqual(evaluation["readiness"]["level"], "green")
        # 绿灯 + 无任何同类训练：质量课处方没有证据窗口，校验器必须拦下
        prescription = quality_prescription()
        prescription.pop("evidence")
        result = validate_prescription.validate(prescription, context)
        self.assertFalse(result["valid"])
        self.assertIn("quality_or_long_session_requires_evidence", ";".join(result["errors"]))

    # --- P2 减重跑者（走跑混合）----------------------------------------------
    def test_p2_walk_run_separate(self):
        context, _ = self.evaluate({
            "as_of": TODAY,
            "sleep": [{"date": "2026-11-10", "duration_hours": 7.2}],
            "training_load": [{"date": TODAY, "load_ratio": 1.25}],
            "activities": [
                {"date": "2026-11-10", "distance_km": 5.0, "duration_min": 60, "sport_type": "walk"},
                {"date": TODAY, "distance_km": 3.0, "duration_min": 30, "sport_type": "run"},
            ],
        })
        training = context["baselines"]["training"]
        self.assertEqual(training["total_distance_km"], 3.0)
        self.assertEqual(training["longest_run_km"], 3.0)
        self.assertEqual(context["readiness"]["level"], "green")

    # --- P3 破三全马（减量期）------------------------------------------------
    def test_p3_sub3_taper_green_allows_quality_with_evidence(self):
        context, evaluation = self.evaluate(full_data_bundle())
        self.assertEqual(context["readiness"]["level"], "green")
        self.assertEqual(flags_of(context), {})
        self.assertEqual(evaluation["readiness"]["level"], "green")
        result = validate_prescription.validate(quality_prescription(), context)
        self.assertTrue(result["valid"], result.get("errors"))

    # --- P4 越野跑者 ---------------------------------------------------------
    def test_p4_trail_long_run_share_triggers(self):
        """25km 越野占窗口 71%：long_run_share 触发（口径不分运动类型）。"""
        context, _ = self.evaluate({
            "as_of": TODAY,
            "sleep": [{"date": "2026-11-10", "duration_hours": 7.0}],
            "training_load": [{"date": TODAY, "load_ratio": 1.15}],
            "activities": [
                {"date": "2026-11-08", "distance_km": 25.0, "duration_min": 210, "sport_type": "trail_run"},
                {"date": "2026-11-10", "distance_km": 10.0, "duration_min": 70, "sport_type": "run"},
            ],
        })
        self.assertEqual(context["readiness"]["level"], "yellow")
        self.assertIn("long_run_share", flags_of(context))

    def test_p4b_race_day_is_not_long_run_share(self):
        """目标赛事当天的长距离是比赛本身：不触发 long_run_share（2026-12 线上：半马后
        一周内 21.2 km 占 62%，被当训练结构失衡一直黄灯）。未登记为目标的同类长跑仍触发，
        且标记写明哪一次、占多少。"""
        bundle = {
            "as_of": TODAY,
            "sleep": [{"date": TODAY, "duration_hours": 7.5}],
            "training_load": [{"date": TODAY, "load_ratio": 0.9}],
            "goal": {"race_date": "2026-11-08", "race_name": "合成半马", "race_type": "half"},
            "activities": [
                {"date": "2026-11-08", "distance_km": 21.2, "duration_min": 86, "sport_type": "run"},
                {"date": "2026-11-10", "distance_km": 8.8, "duration_min": 33, "sport_type": "run"},
                {"date": TODAY, "distance_km": 4.1, "duration_min": 23, "sport_type": "run"},
            ],
        }
        context, evaluation = self.evaluate(bundle)
        self.assertNotIn("long_run_share", flags_of(context))
        self.assertEqual(context["readiness"]["level"], "green")
        # 档案里的目标链（日期键叫 date）同样算登记过
        context, _ = self.evaluate(dict(bundle, goal={
            "race_chain": [{"race": "合成半马", "date": "2026-11-08"}]
        }))
        self.assertNotIn("long_run_share", flags_of(context))
        # 未登记为目标：仍触发，并写明具体日期、距离与占比
        context, _ = self.evaluate(dict(bundle, goal={}))
        share = next(f for f in context["risk_flags"] if f["code"] == "long_run_share")
        self.assertEqual(share["severity"], "medium")
        self.assertIn("2026-11-08", share["detail"])
        self.assertIn("21.2 km", share["detail"])
        self.assertIn("62%", share["detail"])

    # --- P5 伤后重返 ---------------------------------------------------------
    def test_p5_return_from_break_needs_confirmation(self):
        activities = [
            {"date": day, "distance_km": 8.0, "duration_min": 45, "sport_type": "run"}
            for day in ("2026-10-08", "2026-10-10", "2026-10-12", "2026-10-14")
        ]
        activities += [
            {"date": "2026-11-10", "distance_km": 4.0, "duration_min": 28, "sport_type": "run"},
            {"date": TODAY, "distance_km": 5.0, "duration_min": 35, "sport_type": "run"},
        ]
        context, _ = self.evaluate({
            "as_of": TODAY,
            "training_load": [{"date": TODAY, "load_ratio": 0.72}],
            "activities": activities,
        })
        self.assertEqual(context["readiness"]["level"], "yellow")
        self.assertTrue(context["restart"]["confirm_gap"])
        self.assertEqual(flags_of(context).get("passive_data_absent"), "low")

    # --- P6 佳明国内形态（活动级负荷推导）--------------------------------------
    def test_p6_garmin_cn_derivation_steady_full_window(self):
        """全 28 天以上窗口 + 稳态训练：推导负荷比应收敛到 1.0，readiness 保持 green。"""
        raw = {"as_of": TODAY + "T08:00:00", "timezone": "Asia/Shanghai",
               "training_status": {"mostRecentVO2Max": {"generic": {"vo2MaxValue": 52.0}}},
               "training_readiness": {"score": 85}, "activities": steady_activities(35)}
        bundle = garmin_to_bundle.build_bundle(raw)
        rows = bundle["training_load"]
        self.assertTrue(rows)
        self.assertTrue(all(row.get("derived") for row in rows))
        self.assertAlmostEqual(rows[-1]["load_ratio"], 1.0, places=2)  # 稳态 = 1.0，无膨胀
        context = build_athlete_context.build_context(bundle)
        self.assertEqual(context["readiness"]["level"], "green")
        self.assertNotIn("load_ratio_high", flags_of(context))

    # --- P7 不戴表睡觉 --------------------------------------------------------
    def test_p7_no_sleep_data_stays_green(self):
        context, _ = self.evaluate({
            "as_of": TODAY,
            "training_load": [{"date": TODAY, "load_ratio": 1.1}],
            "activities": [{"date": "2026-11-10", "distance_km": 8.0, "duration_min": 50}],
        })
        self.assertEqual(context["readiness"]["level"], "green")
        self.assertEqual(list(flags_of(context)), ["passive_data_absent", "plan_unchanged_with_missing_data"])

    # --- P8 空数据新用户 --------------------------------------------------------
    def test_p8_empty_bundle_downgrades_to_yellow(self):
        context, _ = self.evaluate({"as_of": TODAY, "request_type": "daily-check"})
        self.assertEqual(context["readiness"]["level"], "yellow")
        flags = flags_of(context)
        self.assertEqual(flags.get("coverage_low"), "medium")
        self.assertEqual(flags.get("passive_data_absent"), "low")
        # 处方漏报 readiness 时，校验器应从上下文取 yellow 并拦下间歇课
        prescription = quality_prescription()
        prescription.pop("readiness")
        result = validate_prescription.validate(prescription, context)
        self.assertFalse(result["valid"])
        self.assertIn("yellow_readiness_disallows_quality_or_long_session", " ".join(result["errors"]))

    # --- P9 医学警讯 -----------------------------------------------------------
    def test_p9_chest_pain_forces_red_and_rejects_quality(self):
        context, _ = self.evaluate({
            "as_of": TODAY, "subjective": {"chest_pain": True},
            "activities": [{"date": "2026-11-10", "distance_km": 5.0, "duration_min": 30}],
        })
        self.assertEqual(context["readiness"]["level"], "red")
        result = validate_prescription.validate(quality_prescription(readiness="green"), context)
        self.assertFalse(result["valid"])
        # 校验器多错误时以 ";" 拼接为单元素列表，用子串断言错误码
        self.assertIn("medical_or_gait_risk_requires_recovery", ";".join(result["errors"]))
        # 处方谎报绿灯也不得把红灯场景的兜底抬成跑步
        self.assertEqual(result["safe_fallback"]["type"], "rest_or_recovery")

    # --- P10 负荷急升 ------------------------------------------------------------
    def test_p10_load_spike_over_1_5_is_red(self):
        context, _ = self.evaluate({
            "as_of": TODAY,
            "training_load": [{"date": TODAY, "load_ratio": 1.62}],
            "activities": [{"date": "2026-11-10", "distance_km": 10.0, "duration_min": 60}],
        })
        self.assertEqual(context["readiness"]["level"], "red")
        self.assertEqual(flags_of(context).get("load_ratio_high"), "high")
        # 红灯上下文 + 谎报绿灯的节奏跑：readiness 一致性门必须拦下
        result = validate_prescription.validate(
            quality_prescription(readiness="green", session_type="tempo", intensity="tempo"), context)
        self.assertFalse(result["valid"])
        self.assertIn("readiness_more_optimistic_than_context", result["errors"])

    def test_p10b_load_ratio_caution_boundary(self):
        """负荷比 1.31 进谨慎区（>1.3 medium）；1.3 恰好不触发（「高于 1.3」口径）。"""
        context, _ = self.evaluate({
            "as_of": TODAY,
            "training_load": [{"date": TODAY, "load_ratio": 1.31}],
            "activities": [{"date": "2026-11-10", "distance_km": 10.0, "duration_min": 60}],
        })
        self.assertEqual(flags_of(context).get("load_ratio_caution"), "medium")
        self.assertEqual(context["readiness"]["level"], "yellow")


class TestPrescriptionReadinessConsistency(unittest.TestCase):
    """处方 readiness 只许比上下文更保守，不许更乐观（防谎报绕过安全上限）。"""

    def test_optimistic_claim_is_rejected(self):
        context = build_athlete_context.build_context(full_data_bundle(
            recovery={"recovery_percent": 40},
            training_load=[{"date": day, "load_ratio": 1.7} for day in days_sequence(TODAY, 7)],
        ))
        self.assertEqual(context["readiness"]["level"], "red")
        # green 伪装 → 拦；yellow 伪装 → 拦（都比 red 乐观）
        for claimed in ("green", "yellow"):
            result = validate_prescription.validate(quality_prescription(readiness=claimed), context)
            self.assertFalse(result["valid"], claimed)
            self.assertIn("readiness_more_optimistic_than_context", ";".join(result["errors"]))
        # 如实报 red + 恢复课 → 通过
        honest = quality_prescription(readiness="red", session_type="rest_or_recovery", intensity="low")
        honest["decision"] = "rest_or_recovery"
        result = validate_prescription.validate(honest, context)
        self.assertTrue(result["valid"], result.get("errors"))

    def test_conservative_downgrade_is_allowed(self):
        """绿灯上下文但用户口头反馈疼痛 → 处方主动降档（yellow）必须被允许。"""
        context = build_athlete_context.build_context(full_data_bundle())
        downgraded = quality_prescription(readiness="yellow", session_type="easy_run", intensity="easy")
        downgraded["decision"] = "downshift"
        result = validate_prescription.validate(downgraded, context)
        self.assertTrue(result["valid"], result.get("errors"))


class TestPersonaRobustness(unittest.TestCase):
    """脏数据与元数据缺失：不崩溃 + 行为快照。"""

    def test_p11_dirty_values_do_not_crash(self):
        """字符串负荷比可解析；短距离误判与负距离为已知口径问题（见注释）。"""
        context = build_athlete_context.build_context({
            "as_of": TODAY,
            "training_load": [{"date": TODAY, "load_ratio": "1.2"}],  # 字符串数字
            "activities": [
                # 80m 热身走经 garmin 归一（<100 按公里）会变成 80km：污染 longest_run 与 long_run_share
                {"date": "2026-11-10", "distance_km": 80.0, "duration_min": 1, "sport_type": "walk"},
                {"date": TODAY, "distance_km": -3.0, "duration_min": 30, "sport_type": "run"},  # 负距离
            ],
        })
        training = context["baselines"]["training"]
        self.assertEqual(training["latest_load_ratio"], 1.2)
        self.assertEqual(training["total_distance_km"], 0)
        self.assertEqual(training["longest_run_km"], 0)
        self.assertNotIn("long_run_share", flags_of(context))

    def test_future_activities_excluded(self):
        context = build_athlete_context.build_context({
            "as_of":TODAY,
            "training_load": [{"date": TODAY, "load_ratio": 1.0}],
            "activities": [
                {"date": "2026-11-10", "distance_km": 5.0, "duration_min": 30},
                {"date": "2026-11-12", "distance_km": 30.0, "duration_min": 180},  # 明天的计划课
            ],
        })
        self.assertIn(context["readiness"]["level"], {"green", "yellow"})
        self.assertEqual(context["baselines"]["training"]["total_distance_km"], 5.0)


class TestDerivationWindowGate(unittest.TestCase):
    """推导负荷比的窗口覆盖门。

    抓取窗口不足 28 天时，chronic 分母把没观察到的天填 0，稳态跑者的负荷比被放大
    （只抓 7 天 → 4 倍 → 永久红灯）。窗口门：某一天的 28 天慢性窗口被完整观察到才推导，
    否则不算，由 build_athlete_context 走负荷缺失的替代评估（不压档）。app 端
    service/app/bundle.py 是同一口径，改这里要一起改。"""

    def _bundle(self, days_back: int):
        raw = {"as_of": TODAY + "T08:00:00", "training_status": {}, "activities": steady_activities(days_back)}
        return garmin_to_bundle.build_bundle(raw)

    def test_short_observation_windows_do_not_derive(self):
        for days_back in (7, 14, 27):
            self.assertNotIn("training_load", self._bundle(days_back), f"{days_back} 天窗口不该推导")

    def test_missing_derivation_does_not_gate_readiness(self):
        """历史不足 28 天的新用户：没有负荷比也不该被压成黄灯，有活动记录就走替代评估。"""
        context = build_athlete_context.build_context(self._bundle(14), None)
        self.assertEqual(flags_of(context).get("load_ratio_absent"), "low")
        self.assertEqual(context["readiness"]["level"], "green")

    def test_full_window_still_derives_steady_state(self):
        rows = self._bundle(35)["training_load"]
        self.assertTrue(rows)
        self.assertAlmostEqual(rows[-1]["load_ratio"], 1.0, places=2)


class TestArchiveRobustness(unittest.TestCase):
    """空数据画像走归档链路：可构建记录、无敏感字段。"""

    def test_archive_empty_persona_record_is_sanitized(self):
        archive = load("personas_archive", "scripts/archive_snapshot.py")
        bundle = {"as_of": TODAY, "request_type": "daily-check"}
        context = build_athlete_context.build_context(bundle)
        prescription = validate_prescription.conservative("persona smoke", "yellow")
        record = archive.build_record(bundle, context, prescription, None, "daily_check", None, "画像扩充回归")
        text = json.dumps(record, ensure_ascii=False)
        for banned in ("latitude", "longitude", "gps", "token", "oauth", "password"):
            self.assertNotIn(banned, text.lower())


if __name__ == "__main__":
    unittest.main()
