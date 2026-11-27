"""Manages the single pending auto-re-enable timer for a temporary
'secure mode off for <duration>' window.

A module-level singleton is correct here: only one countdown makes sense
at a time (secure mode is either on, or off-until-a-specific-time).
Starting a new one replaces any prior one; 'secure mode on' cancels it.
"""

import threading
from datetime import datetime, timedelta

_lock = threading.Lock()
_timer = None
_until = None


def schedule_reenable(seconds, callback):
    """Replace any pending timer with a new one that fires callback after
    `seconds`. callback takes no arguments."""
    global _timer, _until

    def _fire():
        # Clear pending state before the callback runs, so a status check
        # during/after firing doesn't report a stale re-enable time.
        global _timer, _until
        with _lock:
            _timer = None
            _until = None
        callback()

    with _lock:
        if _timer is not None:
            _timer.cancel()
        t = threading.Timer(seconds, _fire)
        t.daemon = True
        _until = datetime.now() + timedelta(seconds=seconds)
        _timer = t
        t.start()


def cancel():
    """Cancel any pending re-enable timer. Safe to call when none is pending."""
    global _timer, _until
    with _lock:
        if _timer is not None:
            _timer.cancel()
        _timer = None
        _until = None


def pending_until():
    """The datetime secure mode will auto re-enable, or None if not pending."""
    with _lock:
        return _until
