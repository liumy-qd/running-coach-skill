from __future__ import annotations

import json
import os
import sys
from datetime import date, timedelta
from copy import deepcopy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_training_plan import build_plan
from adaptive import versions
from build_athlete_context import build_context
from coach import run
from garmin_to_bundle import build_bundle


def sample(name="coaching-v3"):
    return json.loads((ROOT / "examples" / (name + ".json")).read_text())


class V3Core(unittest.TestCase):
    def setUp(self):
        self.data = sample()
        self.context = build_context(self.data["bundle"])

    def test_read_saved_after_reopen_has_no_write_side_effect(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'RUNNING_COACH_HOME': tmp}):
            query = dict(bundle={'as_of': '2026-12-20'}, use_saved=True)
            self.assertFalse(run('focus', query)['items'])
            self.assertFalse(list(Path(tmp).iterdir()))
            for action in ('open', 'act', 'resolve', 'reopen'):
                run('focus', dict(query, persist=True, event={'key': 'load', 'action': action}))
            spec = {'race_type': '10k', 'race_date': '2027-01-10', 'target_time_sec': 3000}
            run('goal-history', dict(query, spec=spec, persist=True))
            path = Path(tmp) / 'coaching-v3.json'
            before = path.read_bytes(), path.stat().st_mtime_ns
            tomorrow = dict(query, bundle={'as_of': '2026-12-21'})
            self.assertEqual(len(run('goal-history', dict(tomorrow, spec=spec))['history']), 2)
            reopened = run('focus', tomorrow)['items'][0]
            self.assertEqual(reopened['status'], 'active')
            self.assertEqual(len(reopened['events']), 4)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_time_trial_cannot_settle_official_criterion(self):
        spec = dict(race_type='10k', race_date='2026-12-21', target_time_sec=3000)
        rows = [dict(session_type='time_trial', distance_km=10, date=day, elapsed_sec=2950,
                     official_verified=True, official_net_sec=2890, official_race_type='10k')
                for day in ('2026-12-15', '2026-12-21')]
        data = dict(bundle=dict(as_of='2026-12-21', activities=rows), spec=spec)
        point = run('goal-history', data)['current']
        self.assertEqual((point['status'], point['official']['status']), ('ahead', 'unknown'))
        rows[-1].update(session_type='race', official_net_sec=3001)
        self.assertEqual(run('goal-history', data)['current']['official']['status'], 'not_met')
        rows.append(dict(rows[-1], official_net_sec=2999))
        self.assertTrue(run('goal-history', data)['current']['official']['conflict'])

    def test_diagnose_missing_is_not_zero_and_has_three_layers(self):
        result = run("diagnose", {"context": self.context, "question": "readiness"})
        self.assertEqual(result["restart_stage"], "resume")
        self.assertIn(result["adaptation_stage"], ("recovery", "base", "progress"))
        self.assertEqual(result["cycle_phase"], None)
        self.assertEqual(result["readiness"], self.context["readiness"]["level"])
        self.assertTrue(
            any(
                x["metric"] == "load_ratio" and x["value"] is None and x["missing"]
                for x in result["evidence"]
            )
        )

    def test_rhr_latest_excluded_and_isolated_flag_is_low(self):
        obs = self.context["baselines"]["observations"]["resting_hr"]
        self.assertEqual((obs["baseline"], obs["latest"]), (50, 55))
        flag = next(f for f in self.context["risk_flags"] if f["code"] == "resting_hr_elevated")
        self.assertEqual(flag["severity"], "low")
        self.data["bundle"]["resting_hr"][-1]["resting_hr"] = 54
        ctx = build_context(self.data["bundle"])
        self.assertNotIn("resting_hr_elevated", [f["code"] for f in ctx["risk_flags"]])

    def test_goal_and_focus_are_repeatable(self):
        goal = run("goal-history", {"context": self.context, "spec": self.data["spec"]})
        self.assertIn(goal["current"]["status"], ("insufficient_data", "within_range", "ahead", "behind"))
        focus = run("focus", {"context": self.context, "event": self.data["event"]})
        self.assertEqual(focus["items"][0]["status"], "active")
        self.assertEqual(
            run(
                "focus",
                {
                    "context": self.context,
                    "items": focus["items"],
                    "event": {"key": "recovery", "action": "resolve"},
                },
            )["items"][0]["status"],
            "resolved",
        )

    def test_history_and_focus_persistence_is_explicit_and_local(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"RUNNING_COACH_HOME": tmp}):
            request = {"context": self.context, "spec": self.data["spec"], "persist": True}
            first = run("goal-history", request)
            second = run("goal-history", request)
            path = Path(tmp) / "coaching-v3.json"
            self.assertEqual(len(json.loads(path.read_text())["goals"]), 1)
            self.assertEqual(first["current"], second["current"])
            focus = run("focus", {"context": self.context, "event": self.data["event"], "persist": True})
            self.assertEqual(focus["items"][0]["key"], "recovery")
            later = dict(self.data["bundle"], as_of="2026-12-31")
            later.pop("resting_hr")
            due = run("focus", {"bundle": later, "persist": True})
            self.assertEqual(due["items"][0]["status"], "due")
            other = run("focus", {"bundle": dict(later, source_device="garmin"), "persist": True})
            self.assertFalse(other["items"])
            next_goal = run("goal-history", {"bundle": later, "spec": self.data["spec"], "persist": True})
            self.assertEqual(len(next_goal["history"]), 2)
            changed = run(
                "goal-history",
                {"bundle": later, "spec": dict(self.data["spec"], target_time_sec=1390), "persist": True},
            )
            self.assertEqual(len(changed["history"]), 1)
            self.assertNotIn("sample-a", path.read_text())
            self.assertNotIn("activities", path.read_text())

    def test_preview_requires_matching_explicit_confirm_and_cannot_replay(self):
        plan = build_plan(sample("plan-spec"))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"RUNNING_COACH_HOME": tmp}):
            saved = run("save", {"plan": plan})
            data = {
                "bundle": {"as_of": "2026-12-30", "activities": [self.data["bundle"]["activities"][-1]]}
            }
            first = run("adjust", data)
            preview = run("adjust", data)
            self.assertTrue(preview["preview_id"])
            request = {
                "revision": preview["revision"],
                "preview_id": preview["preview_id"],
                "confirm": True,
            }
            changed = deepcopy(request["revision"])
            changed["changes"][0]["reason"] = "altered"
            for bad in (
                dict(request, confirm=1),
                dict(request, preview_id=first["preview_id"]),
                dict(request, revision=changed),
                {"revision": request["revision"]},
            ):
                with self.assertRaises(ValueError):
                    run("apply", bad)
            self.assertEqual(run("load", {})["current"], plan)
            run("apply", request)
            self.assertEqual(run("adjustment", data)["status"], "confirmed")
            with self.assertRaises(ValueError):
                run("apply", request)
            run("undo", {})
            self.assertNotEqual(run("load", {})["version"], saved["version"])
            with self.assertRaises(ValueError):
                versions("preview", revision=preview["revision"], version=saved["version"])
            with self.assertRaises(ValueError):
                run("apply", request)

    def test_medical_recheck_invalidates_old_preview(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"RUNNING_COACH_HOME": tmp}):
            run("save", {"plan": build_plan(sample("plan-spec"))})
            data = {
                "bundle": {"as_of": "2026-12-30", "activities": [self.data["bundle"]["activities"][-1]]}
            }
            preview = run("adjust", data)
            data["bundle"]["subjective"] = {"pain_affects_gait": True}
            self.assertIsNone(run("adjust", data)["preview_id"])
            with self.assertRaises(ValueError):
                run("apply", dict(preview, confirm=True))

    def test_garmin_dedup_before_load_derive_and_preserve_derived_marks(self):
        as_of = "2026-12-30"
        activities = []
        for back in range(28):
            day = (date.fromisoformat(as_of) - timedelta(days=back)).isoformat()
            activities.append(
                {
                    "activityId": "same-" + day,
                    "calendarDate": day,
                    "distance": 10000,
                    "duration": 3600,
                    "activityTrainingLoad": 100,
                }
            )
        duplicate = dict(activities[-1])
        activities.append(duplicate)
        result = build_bundle({"as_of": as_of, "activities": activities})
        self.assertEqual(len(result["activities"]), 28)
        derived = result["training_load"]
        self.assertTrue(derived)
        self.assertTrue(all(row["method"] == "activity_derived" for row in derived))
        self.assertEqual(derived[-1]["load_ratio"], 1.0)
        direct = build_bundle(
            {"as_of": as_of, "training_load": {"loadRatio": 1.1}, "activities": activities}
        )
        self.assertEqual(direct["training_load"][0]["method"], "device")
        sparse = build_bundle({"as_of": as_of, "activities": activities[:7]})
        self.assertNotIn("training_load", sparse)
        partial = build_bundle({"as_of": as_of, "activities": activities, "activity_status": "partial"})
        self.assertNotIn("training_load", partial)
        chronic = build_bundle(
            {"as_of": as_of, "training_load": {"acute": 100, "chronic": 80}, "activities": activities}
        )
        self.assertEqual(chronic["training_load"][0]["method"], "acute_chronic")
        self.assertEqual(chronic["training_load"][0]["load_ratio"], 1.25)
        old = [{"calendarDate": d, "activityTrainingLoad": 100} for d in ("2026-10-01", "2026-10-02")]
        self.assertNotIn(
            "training_load", build_bundle({"as_of": as_of, "activities": old + activities[:1]})
        )
        doubles = [dict(activities[0], activityId="second")] + activities
        self.assertEqual(len(build_bundle({"as_of": as_of, "activities": doubles})["activities"]), 29)

    def test_garmin_recovery_scale_is_not_mislabeled(self):
        result = build_bundle(
            {
                "as_of": "2026-12-30",
                "training_readiness": {"level": "unknown"},
                "body_battery": {"level": 40},
            }
        )
        self.assertEqual(result["recovery"]["source"], "garmin_body_battery")
        result = build_bundle(
            {"as_of": "2026-12-30", "training_readiness": {"score": 40}, "body_battery": {"level": 90}}
        )
        self.assertEqual(result["recovery"]["source"], "garmin_training_readiness")


if __name__ == "__main__":
    unittest.main()
