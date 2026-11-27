"""A persistent to-do list. An item with a due time gets reminders fired at
one or more offsets before it's due (default: 24h before, 12h before, and
at the due time itself) -- each reminder is both a native macOS popup (the
same in-process timer mechanism clock_tools uses for alarms) and an email
to the configured Gmail address, so it works regardless of what's on
screen. There is no cap on list size.

Items persist to disk (todo_list.json) so they survive a restart: on
import, every pending reminder gets rescheduled, and one whose time already
passed while KRYPTON wasn't running fires immediately (once) instead of
being lost -- but a reminder that already fired is never fired again.

Default reminder offsets are user-configurable (see get/set_default_offsets)
and persist in todo_config.json.
"""

import json
import os
import threading
from datetime import datetime, timedelta

import clock_tools

STATE_PATH = os.path.join(os.path.dirname(__file__), "todo_list.json")
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "todo_config.json")

DEFAULT_REMINDER_OFFSETS_HOURS = [24, 12, 0]

_lock = threading.Lock()
_next_id = 1
_items = {}  # id -> dict(text, due_at, done, fired_offsets, reminder_offsets, source, timers)


# ---------------------------------------------------------------- config --

def _load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            offsets = data.get("reminder_offsets_hours")
            if isinstance(offsets, list) and offsets:
                return {"reminder_offsets_hours": offsets}
        except Exception:
            pass
    return {"reminder_offsets_hours": list(DEFAULT_REMINDER_OFFSETS_HOURS)}


def _save_config(config):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(config, f)
    except Exception:
        pass


def get_default_offsets():
    """Hours-before-due that a new to-do reminds at by default, largest first."""
    return list(_load_config()["reminder_offsets_hours"])


def set_default_offsets(hours_list):
    """Change the default reminder offsets for to-dos added from now on
    (existing to-dos keep whatever offsets they were created with).
    Returns False if hours_list has no valid (>= 0) values."""
    cleaned = sorted({float(h) for h in hours_list if h >= 0}, reverse=True)
    if not cleaned:
        return False
    _save_config({"reminder_offsets_hours": cleaned})
    return True


def _applicable_offsets(due_dt, offsets, now=None):
    """Only keep offsets whose reminder point hasn't already passed --
    e.g. a to-do due in 2 hours doesn't get a spurious "24h before" ping
    firing immediately just because 24h-before-due is in the past."""
    now = now or datetime.now()
    return sorted({h for h in offsets if due_dt - timedelta(hours=h) > now}, reverse=True)


# ------------------------------------------------------------ persistence --

def _load():
    global _next_id
    if not os.path.exists(STATE_PATH):
        return
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    with _lock:
        for entry in data.get("items", []):
            item_id = entry["id"]
            _items[item_id] = {
                "text": entry["text"],
                "due_at": entry.get("due_at"),
                "done": entry.get("done", False),
                "fired_offsets": entry.get("fired_offsets", []),
                "reminder_offsets": entry.get("reminder_offsets", []),
                "source": entry.get("source", "user"),
                "timers": [],
            }
            _next_id = max(_next_id, item_id + 1)
    for item_id in list(_items.keys()):
        _schedule_item_reminders(item_id)


def _save():
    with _lock:
        data = {
            "items": [
                {
                    "id": i, "text": it["text"], "due_at": it["due_at"],
                    "done": it["done"], "fired_offsets": it["fired_offsets"],
                    "reminder_offsets": it["reminder_offsets"], "source": it["source"],
                }
                for i, it in sorted(_items.items())
            ]
        }
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


# --------------------------------------------------------------- firing --

def _email_reminder(text, due_dt, offset_h):
    try:
        import gmail_client
        config = gmail_client.get_config()
        if not (config["address"] and config["password"]):
            return
        when_str = due_dt.strftime("%A, %b %d at %I:%M %p") if due_dt else "no due time set"
        if offset_h == 0:
            subject = f"KRYPTON reminder: \"{text}\" is due now"
        else:
            offset_str = f"{offset_h:g}h"
            subject = f"KRYPTON reminder: \"{text}\" due in {offset_str}"
        body = f"Reminder from KRYPTON:\n\nTask: {text}\nDue: {when_str}\n"
        gmail_client.send_email(config["address"], subject, body)
    except Exception:
        pass


def _fire(item_id, offset_h):
    with _lock:
        item = _items.get(item_id)
        # Already-fired guards against a restart re-scheduling and firing
        # the same reminder tier twice for an item the user hasn't dealt
        # with yet -- it should still show up in the list, just not nag
        # twice for the same offset.
        if item is None or item["done"] or offset_h in item["fired_offsets"]:
            return
        item["fired_offsets"].append(offset_h)
        text = item["text"]
        due_at = item["due_at"]
    _save()
    due_dt = datetime.fromisoformat(due_at) if due_at else None
    headline = f"Due now: {text}" if offset_h == 0 else f"Due in {offset_h:g}h: {text}"
    when_suffix = f" (submission time: {due_dt.strftime('%I:%M %p on %b %d')})" if due_dt else ""
    message = headline + when_suffix
    # Mirrors clock_tools._fire_timer: may run on a background thread while
    # the main thread is blocked inside input() at the "KRYPTON > " prompt.
    print(f"\n📝 {message}\n\nKRYPTON > ", end="", flush=True)
    clock_tools.notify("KRYPTON To-Do", message)
    _email_reminder(text, due_dt, offset_h)


def _schedule_item_reminders(item_id):
    with _lock:
        item = _items.get(item_id)
        if item is None or item["done"] or not item["due_at"]:
            return
        due_dt = datetime.fromisoformat(item["due_at"])
        pending = [h for h in item["reminder_offsets"] if h not in item["fired_offsets"]]
    for h in pending:
        fire_at = due_dt - timedelta(hours=h)
        seconds = (fire_at - datetime.now()).total_seconds()
        t = threading.Timer(max(seconds, 0), _fire, args=(item_id, h))
        t.daemon = True
        with _lock:
            if item_id in _items:
                _items[item_id]["timers"].append(t)
            else:
                t.cancel()
                continue
        t.start()


def _cancel_timers(item):
    for t in item.get("timers", []):
        t.cancel()


# ---------------------------------------------------------------- public --

def add(text, due_dt=None, offsets=None, source="user"):
    """Add a to-do. If due_dt is given, schedule reminders for it at
    `offsets` hours-before-due (default: get_default_offsets())."""
    global _next_id
    text = (text or "").strip()
    if not text:
        return None
    reminder_offsets = []
    if due_dt:
        base_offsets = offsets if offsets is not None else get_default_offsets()
        reminder_offsets = _applicable_offsets(due_dt, base_offsets)
    with _lock:
        item_id = _next_id
        _next_id += 1
        _items[item_id] = {
            "text": text,
            "due_at": due_dt.isoformat() if due_dt else None,
            "done": False,
            "fired_offsets": [],
            "reminder_offsets": reminder_offsets,
            "source": source,
            "timers": [],
        }
    _save()
    if due_dt:
        _schedule_item_reminders(item_id)
    return item_id


def _public_view(item_id, item):
    return {
        "id": item_id, "text": item["text"],
        "due_at": item["due_at"], "done": item["done"],
        "source": item["source"], "reminder_offsets": list(item["reminder_offsets"]),
        "fired_offsets": list(item["fired_offsets"]),
    }


def get(item_id):
    with _lock:
        item = _items.get(item_id)
        return _public_view(item_id, item) if item else None


def list_all(include_done=False):
    with _lock:
        out = []
        for item_id, item in sorted(_items.items()):
            if not include_done and item["done"]:
                continue
            out.append(_public_view(item_id, item))
        return out


def complete(item_id):
    with _lock:
        item = _items.get(item_id)
        if item is None:
            return False
        item["done"] = True
        _cancel_timers(item)
        item["timers"] = []
    _save()
    return True


def remove(item_id):
    with _lock:
        item = _items.pop(item_id, None)
    if item is None:
        return False
    _cancel_timers(item)
    _save()
    return True


_load()
