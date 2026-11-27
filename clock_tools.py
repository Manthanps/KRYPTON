"""Timers, alarms, and a stopwatch that run inside the KRYPTON process.

Deliberately does NOT automate Clock.app: it has no AppleScript dictionary
and UI-scripting it via System Events proved unreliable (AppleEvent handler
failures, invalid window index) during testing. A native timer fires a real
macOS notification + sound at the right moment regardless of what Clock.app
is doing, which is what the user actually wants from "set a timer".
"""

import re
import subprocess
import threading
import time
from datetime import datetime, timedelta

_lock = threading.Lock()
_next_id = 1
_active = {}  # id -> dict(kind, label, timer, fire_at, seconds)

_stopwatch = {"running": False, "start": None, "elapsed": 0.0, "laps": []}


def _osa_escape(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _notify(title, message, sound="Glass"):
    script = (
        f'display notification "{_osa_escape(message)}" '
        f'with title "{_osa_escape(title)}" sound name "{sound}"'
    )
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True,
                       timeout=5, check=False)
    except Exception:
        pass
    try:
        subprocess.Popen(
            ["afplay", "/System/Library/Sounds/Glass.aiff"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def notify(title, message, sound="Glass"):
    """Public entry point for other modules (e.g. todo_tools) that want the
    same native notification + sound timers/alarms use."""
    _notify(title, message, sound)


DURATION_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)\b",
    re.I,
)

_UNIT_SECONDS = {
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
}


def parse_duration(text):
    """'5 minutes', '1h 30m', '90 seconds', '10 min' -> seconds (or None)."""
    total = 0.0
    found = False
    for amount, unit in DURATION_RE.findall(text):
        total += float(amount) * _UNIT_SECONDS[unit.lower()]
        found = True
    if not found:
        # bare number defaults to minutes: "set timer 5"
        m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*$", text)
        if m:
            return float(m.group(1)) * 60
        return None
    return total


TIME_RE = re.compile(
    r"^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*$", re.I,
)


def parse_time_of_day(text, now=None):
    """'7:30 am', '19:30', '7 pm' -> next datetime this occurs (today or tomorrow)."""
    m = TIME_RE.match(text)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    now = now or datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _fire_timer(item_id, label):
    with _lock:
        item = _active.pop(item_id, None)
    if item is None:
        return
    what = label or ("Alarm" if item["kind"] == "alarm" else "Timer")
    # This fires on a background thread, possibly while the main thread is
    # blocked inside input() at the "KRYPTON > " prompt. Printing without
    # redrawing the prompt leaves the terminal looking dead — it's still
    # accepting keystrokes, but nothing on screen says so.
    print(f"\n⏰ {what} done!\n\nKRYPTON > ", end="", flush=True)
    _notify("KRYPTON", f"{what} done!")


def set_timer(seconds, label=None):
    global _next_id
    if seconds <= 0:
        return None
    with _lock:
        item_id = _next_id
        _next_id += 1
        t = threading.Timer(seconds, _fire_timer, args=(item_id, label))
        t.daemon = True
        _active[item_id] = {
            "kind": "timer", "label": label, "timer": t,
            "fire_at": time.time() + seconds, "seconds": seconds,
        }
        t.start()
    return item_id


def set_alarm(target_dt, label=None):
    seconds = (target_dt - datetime.now()).total_seconds()
    item_id = set_timer(max(seconds, 0), label)
    if item_id is not None:
        with _lock:
            if item_id in _active:
                _active[item_id]["kind"] = "alarm"
                _active[item_id]["fire_at_dt"] = target_dt
    return item_id


def list_active():
    with _lock:
        out = []
        for item_id, item in sorted(_active.items()):
            remaining = max(0, item["fire_at"] - time.time())
            out.append({
                "id": item_id, "kind": item["kind"], "label": item["label"],
                "remaining_seconds": remaining,
            })
        return out


def cancel(item_id):
    with _lock:
        item = _active.pop(item_id, None)
    if item is None:
        return False
    item["timer"].cancel()
    return True


def format_remaining(seconds):
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def stopwatch_start():
    with _lock:
        if _stopwatch["running"]:
            return False
        _stopwatch["running"] = True
        _stopwatch["start"] = time.time()
        return True


def stopwatch_stop():
    with _lock:
        if not _stopwatch["running"]:
            return None
        _stopwatch["elapsed"] += time.time() - _stopwatch["start"]
        _stopwatch["running"] = False
        _stopwatch["start"] = None
        return _stopwatch["elapsed"]


def stopwatch_reset():
    with _lock:
        _stopwatch["running"] = False
        _stopwatch["start"] = None
        _stopwatch["elapsed"] = 0.0
        _stopwatch["laps"] = []


def stopwatch_lap():
    with _lock:
        if not _stopwatch["running"]:
            return None
        current = _stopwatch["elapsed"] + (time.time() - _stopwatch["start"])
        _stopwatch["laps"].append(current)
        return current, list(_stopwatch["laps"])


def stopwatch_status():
    with _lock:
        current = _stopwatch["elapsed"]
        if _stopwatch["running"]:
            current += time.time() - _stopwatch["start"]
        return {
            "running": _stopwatch["running"],
            "elapsed": current,
            "laps": list(_stopwatch["laps"]),
        }
