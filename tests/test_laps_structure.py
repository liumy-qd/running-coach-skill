#!/usr/bin/env python3
"""圈速结构助手测试：认证距离用时、末段异常、间歇逐组还原（全合成数据）。

这些是「该交给脚本算的数」：2026-11 的真实备赛复盘里，性能读数被当成手表总表显
（多算了终点后摔倒走错的近 500 米），末段摔倒没被发现，间歇课靠模型逐圈心算。
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_laps  # noqa: E402


def lap(index, distance_km, seconds, hr=None):
    return {
        "lapIndex": index,
        "distance": int(distance_km * 100000),
        "time": seconds,
        "avgPace": seconds / distance_km if distance_km else None,
        "avgHr": hr,
    }


class TestCertifiedSplit(unittest.TestCase):
    def test_exact_lap_boundary(self):
        laps = [lap(i, 1.0, 260) for i in range(1, 6)]  # 5km，每公里 4:20
        split = analyze_laps.certified_split(laps, 5.0)
        self.assertEqual(split["elapsed_seconds"], 1300.0)
        self.assertEqual(split["elapsed"], "21:40")

    def test_interpolates_within_lap(self):
        laps = [lap(1, 2.0, 500), lap(2, 2.0, 600)]  # 4km；10km 点不存在
        self.assertIsNone(analyze_laps.certified_split(laps, 10.0))
        split = analyze_laps.certified_split(laps, 3.0)  # 第二圈的中点
        self.assertAlmostEqual(split["elapsed_seconds"], 800.0)

    def test_half_marathon_ignores_gps_surplus(self):
        """手表总距离 21.58km 但认证半马点在 21.0975km：读数用后者（终点后意外不算成绩）。"""
        laps = [lap(i, 1.0, 250) for i in range(1, 22)]  # 21km 整，再加 580m
        laps.append(lap(22, 0.58, 160))
        split = analyze_laps.certified_split(laps, 21.0975)
        # 半马点落在末圈（0.58km/160s）内：前 21km 整 + 0.0975km 按末圈配速内插
        self.assertAlmostEqual(split["elapsed_seconds"], 21 * 250 + 0.0975 * 160 / 0.58, places=1)
        splits = analyze_laps.certified_splits(laps)
        self.assertIn("half_marathon", splits)
        self.assertIn("10km", splits)
        self.assertEqual(splits["half_marathon"]["distance_km"], 21.0975)


class TestFinishAnomaly(unittest.TestCase):
    def _race(self, final_km_seconds):
        """20km 稳定 4:10 + 最后一公里给定配速。"""
        laps = [lap(i, 1.0, 250) for i in range(1, 21)]
        laps.append(lap(21, 1.0, final_km_seconds))
        return laps

    def test_collapse_after_finish_line_is_detected(self):
        """摔倒后走完最后一公里（约 9 分钟）：必须标 stopped，不能当成正常完赛。"""
        result = analyze_laps.finish_anomaly(self._race(540))
        self.assertEqual(result["level"], "stopped")

    def test_normal_finish_kick_does_not_trigger(self):
        """收尾加速（3:53）只检慢不检快，不得报警。"""
        result = analyze_laps.finish_anomaly(self._race(233))
        self.assertEqual(result["level"], "none")

    def test_moderate_slowdown_is_mild(self):
        result = analyze_laps.finish_anomaly(self._race(300))  # 4:10 → 5:00，+20%
        self.assertEqual(result["level"], "mild_slowdown")

    def test_short_run_not_judged(self):
        result = analyze_laps.finish_anomaly([lap(1, 2.0, 600)])
        self.assertFalse(result["available"])


class TestIntervalStructure(unittest.TestCase):
    def _interval_session(self, reps=3):
        """fast 1km 4:00 + 恢复 400m 慢跑 3:00，交替。"""
        laps, index = [], 1
        for _ in range(reps):
            laps.append(lap(index, 1.0, 240, hr=170)); index += 1
            laps.append(lap(index, 0.4, 180, hr=130)); index += 1
        return laps

    def test_groups_reps_with_recovery(self):
        structure = analyze_laps.interval_structure(self._interval_session())
        self.assertTrue(structure["available"])
        self.assertEqual(structure["rep_count"], 3)
        first = structure["reps"][0]
        self.assertEqual(first["kind"], "fast")
        self.assertEqual(first["pace"], "4:00/km")
        self.assertEqual(first["recovery_after"]["pace"], "7:30/km")
        self.assertEqual(first["recovery_after"]["distance_km"], 0.4)

    def test_consecutive_fast_laps_merge_into_one_rep(self):
        """800m 快 + 立刻接 400m 快（组内不停）：应算一组，不是两组。"""
        laps = [lap(1, 0.8, 190, hr=168), lap(2, 0.4, 88, hr=175),
                lap(3, 0.5, 210, hr=140),
                lap(4, 0.8, 192, hr=170), lap(5, 0.4, 90, hr=176),
                lap(6, 0.5, 212, hr=142)]
        structure = analyze_laps.interval_structure(laps)
        self.assertTrue(structure["available"])
        self.assertEqual(structure["rep_count"], 2)
        self.assertEqual(structure["reps"][0]["distance_km"], 1.2)
        self.assertEqual(structure["reps"][0]["recovery_after"]["distance_km"], 0.5)

    def test_float_session_pairs_fast_and_slow_laps(self):
        """800@10K + 800@L 连续 float 课：快慢圈都长，靠相对中位配速分类。"""
        laps = []
        for i in range(6):
            laps.append(lap(i * 2 + 1, 0.8, 188, hr=172))  # 3:55/km
            laps.append(lap(i * 2 + 2, 0.83, 240, hr=160))  # 4:49/km float
        structure = analyze_laps.interval_structure(laps)
        self.assertTrue(structure["available"])
        self.assertEqual(structure["rep_count"], 6)
        self.assertEqual(structure["reps"][0]["recovery_after"]["pace"], "4:49/km")

    def test_steady_run_has_no_reps(self):
        laps = [lap(i, 1.0, 300 + i) for i in range(1, 7)]  # 匀速渐进，无快慢差
        structure = analyze_laps.interval_structure(laps)
        self.assertFalse(structure["available"])


class TestRaceSessionEndToEnd(unittest.TestCase):
    """合成半马：4 圈逐段 + 末圈摔倒，走 build_analysis 全链路。"""

    def test_build_analysis_exposes_all_three(self):
        data = {"labelId": "synthetic", "sportType": 100, "lapGroups": [{"type": -1, "laps": [
            lap(1, 5.0, 1250), lap(2, 5.0, 1260), lap(3, 5.0, 1270),
            lap(4, 5.0, 1280), lap(5, 1.58, 500),
        ]}]}
        analysis = analyze_laps.build_analysis(data)
        self.assertIn("half_marathon", analysis["certified_splits"])
        split = analysis["certified_splits"]["half_marathon"]
        # 4×5km 共 5060s 到 20km，半马点在末圈 1.0975km 处（末圈配速 500/1.58）
        self.assertAlmostEqual(split["elapsed_seconds"], 5060.0 + 1.0975 * 500 / 1.58, delta=2.0)
        # 末圈 1.58km @5:16 对比前 3km 均 4:16 → +23.6%：mild（slow/stopped 由专项用例覆盖）
        self.assertEqual(analysis["finish_anomaly"]["level"], "mild_slowdown")


if __name__ == "__main__":
    unittest.main()
