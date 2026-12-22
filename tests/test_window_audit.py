"""Independent reconciliation against synthetic observations, not production aggregators."""
from __future__ import annotations

import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from archive_snapshot import slim_activities
from build_athlete_context import build_context
from garmin_to_bundle import norm_activities


class WindowAudit(unittest.TestCase):
    def setUp(self):
        self.rows = [
            ('a', '2026-12-20', 'running', 2, 13, 20),
            ('a', '2026-12-20', 'running', 2, 12, 21),
            ('b', '2026-12-20', 'running', 8, 40, 59),
            ('c', '2026-12-18', 'cycling', 30, 70, 80),
            ('d', '2026-12-15', 'running', 5, 30, 40),
            ('e', '2026-12-14', 'running', 9, 50, 60),
            ('f', '2026-12-22', 'running', 3, 15, 45),
        ]
        fields = 'label_id date sport_type distance_km duration_min training_load'.split()
        self.runs = [dict(zip(fields, r), duration_basis='timer') for r in self.rows]

    def window(self, runs):
        ctx = build_context({'as_of': '2026-12-21', 'source_device': 'coros', 'activities': runs})
        return ctx['baselines']['by_days']['7']['training']

    def test_sql_reconciliation_including_slim_archive(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE t(id TEXT PRIMARY KEY, day TEXT, sport TEXT, km REAL, minutes REAL, load REAL)')
            db.executemany('INSERT OR REPLACE INTO t VALUES (?,?,?,?,?,?)', self.rows)
            expected = db.execute('''
                SELECT count(DISTINCT day), sum(km), 60 * sum(minutes) / sum(km)
                FROM t WHERE sport='running' AND day BETWEEN '2026-12-15' AND '2026-12-21'
            ''').fetchone()
            total = db.execute("SELECT sum(load) FROM t WHERE day BETWEEN '2026-12-15' AND '2026-12-21'").fetchone()[0]
        for rows in (self.runs, slim_activities({'activities': self.runs})):
            w = self.window(rows)
            self.assertEqual((w['run_days'], w['total_distance_km'], w['weighted_pace_sec_km']), expected)
            self.assertEqual(w['all_sport_load'], total)
            self.assertEqual((w['pace_basis'], w['pace_status'], w['pace_samples']), ('timer', 'observed', 3))

    def test_missing_and_mixed_clocks(self):
        rows = self.runs[1:3]
        rows[0]['duration_min'] = None
        w = self.window(rows)
        self.assertEqual((w['weighted_pace_sec_km'], w['pace_status'], w['pace_samples']), (300, 'partial', 1))
        rows[0].update(duration_min=12, duration_basis='elapsed')
        w = self.window(rows)
        self.assertIsNone(w['weighted_pace_sec_km'])
        self.assertEqual(w['pace_status'], 'incompatible')
        self.assertEqual(self.window([])['pace_status'], 'missing')

    def test_garmin_timer_not_elapsed(self):
        raw = {'activities': [{'activityId': 1, 'startTimeLocal': '2026-12-20 08:00:00',
                               'duration': 1800, 'elapsedDuration': 1920, 'distance': 5000}]}
        row = norm_activities(raw)[0]
        self.assertEqual((row['duration_basis'], row['duration_min'], row['elapsed_sec']), ('timer', 30, 1920))
