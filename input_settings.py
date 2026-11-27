"""Trackpad speed and keyboard repeat controls (macOS).

Every change goes through the same security path as other OS actions:
  1. strict allowlist -- only the preference keys in _ALLOWED_KEYS can be
     written, and only with values inside their allowed range;
  2. os_risk_classifier.gate_command -- the shared AST + embedding risk
     gate (CRITICAL is blocked, HIGH needs confirmation);
  3. the command runs as an argv list (never through a shell);
  4. every attempt, allowed or refused, is appended to security_audit.log.
"""

import json
import os
import platform
import subprocess
import time

AUDIT_LOG_PATH = os.path.join(os.path.dirname(__file__), "security_audit.log")
_ACTIVATE_SETTINGS = ("/System/Library/PrivateFrameworks/SystemAdministration.framework"
                      "/Resources/activateSettings")

# key -> (defaults type flag, min, max)
_ALLOWED_KEYS = {
    "com.apple.trackpad.scaling": ("-float", 0.0, 3.0),
    "KeyRepeat": ("-int", 2, 120),
    "InitialKeyRepeat": ("-int", 15, 120),
}

TRACKPAD_MAX_LEVEL = 10
_TRACKPAD_WORDS = {"slowest": 0, "slow": 2, "medium": 5, "normal": 5,
                   "default": 5, "fast": 8, "fastest": 10, "max": 10, "maximum": 10}

# Ordered slow -> fast; values are (KeyRepeat, InitialKeyRepeat), the same
# stops System Settings > Keyboard offers (lower = faster).
_KEY_REPEAT_LEVELS = [
    ("slowest", 120, 120),
    ("slow", 30, 68),
    ("normal", 6, 25),
    ("fast", 2, 15),
]
_KEY_REPEAT_ALIASES = {"medium": "normal", "default": "normal",
                       "fastest": "fast", "max": "fast", "maximum": "fast"}


class InputSettingsError(Exception):
    pass


def _audit(action, **fields):
    entry = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "action": action}
    entry.update(fields)
    try:
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _require_macos():
    if platform.system() != "Darwin":
        raise InputSettingsError("Trackpad and keyboard settings are only supported on macOS.")


def _read(key):
    try:
        out = subprocess.run(["defaults", "read", "-g", key],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    try:
        return float(out.stdout.strip())
    except ValueError:
        return None


def _write(key, value, *, allow_high_with_confirmation=False):
    if key not in _ALLOWED_KEYS:
        _audit("input-settings-refused", key=key, reason="key not allowlisted")
        raise InputSettingsError(f"Refusing to change '{key}': not an allowed setting.")
    type_flag, lo, hi = _ALLOWED_KEYS[key]
    if not (lo <= value <= hi):
        _audit("input-settings-refused", key=key, value=value, reason="out of range")
        raise InputSettingsError(f"Value {value} for '{key}' is outside {lo}-{hi}.")
    value_text = f"{value:.2f}" if type_flag == "-float" else str(int(value))
    argv = ["defaults", "write", "-g", key, type_flag, value_text]

    import os_risk_classifier
    try:
        os_risk_classifier.gate_command(
            " ".join(argv), allow_high_with_confirmation=allow_high_with_confirmation)
    except Exception as exc:
        _audit("input-settings-blocked", key=key, value=value_text, reason=str(exc))
        raise

    old = _read(key)
    result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    ok = result.returncode == 0
    _audit("input-settings-write", key=key, old=old, new=value_text, ok=ok)
    if not ok:
        raise InputSettingsError(result.stderr.strip() or f"defaults write {key} failed.")


def _apply_now():
    """Ask macOS to reload the changed preferences without logging out.
    Best-effort: if it fails the value is still saved and takes effect at
    next login."""
    if not os.path.exists(_ACTIVATE_SETTINGS):
        return False
    try:
        return subprocess.run([_ACTIVATE_SETTINGS, "-u"], capture_output=True,
                              timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---- trackpad -------------------------------------------------------------

def _scaling_to_level(scaling):
    return round(scaling / 3.0 * TRACKPAD_MAX_LEVEL)


def _level_to_scaling(level):
    return level / TRACKPAD_MAX_LEVEL * 3.0


def trackpad_level():
    scaling = _read("com.apple.trackpad.scaling")
    return None if scaling is None else _scaling_to_level(scaling)


def set_trackpad_speed(spec):
    """spec: a number 0-10, a word (slow/normal/fast/...), or
    'up'/'down' to step one level from the current speed."""
    _require_macos()
    spec = str(spec).strip().lower()
    current = trackpad_level()
    if spec in {"up", "increase", "faster"}:
        level = min(TRACKPAD_MAX_LEVEL, (current if current is not None else 5) + 1)
    elif spec in {"down", "decrease", "slower"}:
        level = max(0, (current if current is not None else 5) - 1)
    elif spec in _TRACKPAD_WORDS:
        level = _TRACKPAD_WORDS[spec]
    else:
        try:
            level = float(spec)
        except ValueError:
            raise InputSettingsError(
                f"Couldn't understand trackpad speed '{spec}'. "
                "Use 0-10, slow/normal/fast, or increase/decrease.")
        if not (0 <= level <= TRACKPAD_MAX_LEVEL):
            raise InputSettingsError("Trackpad speed must be between 0 and 10.")
    _write("com.apple.trackpad.scaling", _level_to_scaling(level))
    applied = _apply_now()
    return {"level": level, "previous": current, "applied_now": applied}


# ---- keyboard ---------------------------------------------------------------

def key_repeat_level():
    rate, initial = _read("KeyRepeat"), _read("InitialKeyRepeat")
    if rate is None or initial is None:
        return None
    # nearest named stop
    best = min(_KEY_REPEAT_LEVELS,
               key=lambda lv: abs(lv[1] - rate) + abs(lv[2] - initial))
    return best[0]


def set_key_repeat(spec):
    """spec: slowest/slow/normal/fast, or 'up'/'down' to step one level."""
    _require_macos()
    spec = str(spec).strip().lower()
    spec = _KEY_REPEAT_ALIASES.get(spec, spec)
    names = [lv[0] for lv in _KEY_REPEAT_LEVELS]
    current = key_repeat_level()
    idx_now = names.index(current) if current in names else names.index("normal")
    if spec in {"up", "increase", "faster"}:
        idx = min(len(names) - 1, idx_now + 1)
    elif spec in {"down", "decrease", "slower"}:
        idx = max(0, idx_now - 1)
    elif spec in names:
        idx = names.index(spec)
    else:
        raise InputSettingsError(
            f"Couldn't understand keyboard speed '{spec}'. "
            "Use slowest/slow/normal/fast, or increase/decrease.")
    name, rate, initial = _KEY_REPEAT_LEVELS[idx]
    _write("KeyRepeat", rate)
    _write("InitialKeyRepeat", initial)
    applied = _apply_now()
    return {"level": name, "previous": current, "applied_now": applied}


def status():
    _require_macos()
    return {"trackpad_level": trackpad_level(), "key_repeat": key_repeat_level()}
