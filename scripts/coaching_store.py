"""Local CLI state. Never store bundles, athlete profiles or event free text."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from archive_snapshot import scan_violations


def home(root=None):
    return Path(root or os.environ.get("RUNNING_COACH_HOME") or Path.home() / ".running-coach").expanduser()


@contextmanager
def locked(path):
    # Serialize the entire read/check/replace, including simultaneous confirm requests.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("正在更新本地教练记录，请稍后重试") from None
    try:
        yield json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    finally:
        lock.rmdir()


def write_state(path, state):
    if scan_violations(state):
        raise ValueError("拒绝保存敏感字段")
    text = json.dumps(state, ensure_ascii=False, allow_nan=False)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        f.write(text)
    os.replace(f.name, path)


def read_saved(context):
    """Atomic replacement by the writer lets readers avoid creating storage or locks."""
    path = home() / "coaching-v3.json"
    if not path.exists():
        return [], []
    state = json.loads(path.read_text(encoding="utf-8"))
    source = context["baselines"]["source"]
    return state.get("goals", []), state.get("focus", {}).get(source, [])


def persist(action, context, data, records):
    from coaching_v3 import goal_history, update_focus

    origin = context["baselines"]["source"]
    if origin not in ("garmin", "coros"):
        raise ValueError("请指定支持的设备来源")
    path = home() / "coaching-v3.json"
    with locked(path) as state:
        if action == "focus":
            focus = state.setdefault("focus", {})
            result = update_focus(context, focus.get(origin, []), data.get("event"))
            focus[origin] = result["items"]
        elif action == "goal-history":
            history = state.setdefault("goals", [])
            result = goal_history(context, data["spec"], history, records)
            item = result["current"]
            keys = ("source", "race_type", "race_date", "target_time_sec", "date")
            history[:] = [h for h in history if any(h[k] != item[k] for k in keys)]
            history.append(item)
        else:
            raise ValueError("未知持久化操作")
        write_state(path, state)
        return result
