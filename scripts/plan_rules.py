"""Shared planning constraints. See references/metrics.md."""

from __future__ import annotations

from math import floor

DISTANCE = {"5k": 5.0, "10k": 10.0, "half": 21.0975, "full": 42.195}
QUALITY = {"interval", "threshold", "tempo", "race_pace", "race"}
LONG_LEAD = {"5k": 3, "10k": 3, "half": 3, "full": 4}
MAX_LONG = {"5k": 12, "10k": 16, "half": 22, "full": 32}
MAX_GROWTH = 0.10
MAX_LONG_SHARE = 0.35
MAX_QUALITY_SHARE = 0.20
TAPER = (0.70, 0.60)
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
TITLES = {
    "interval": "间歇跑",
    "threshold": "阈值跑",
    "race_pace": "比赛配速跑",
    "tempo": "节奏跑",
    "easy_run": "轻松跑",
    "long_run": "长距离",
    "race": "比赛",
    "rest": "休息",
}


def down(value):
    return floor(value * 10 + 1e-8) / 10


def totals(days):
    race = sum(d["distance_km"] for d in days if d["session_type"] == "race")
    training = sum(d["distance_km"] for d in days if d["session_type"] != "race")
    return {
        "training_km": round(training, 3),
        "race_km": round(race, 3),
        "total_km": round(training + race, 3),
        "quality_count": sum(d["session_type"] in QUALITY for d in days),
        "hard_min": sum(d.get("hard_min", 0) for d in days if d["session_type"] != "race"),
    }
