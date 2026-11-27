"""Learned command aliases.

Two ways an entry gets learned: (1) KRYPTON asks the user what an
unrecognized phrasing means and stores raw_text -> canonical_command
(a string, re-parsed with _parse_intent on resolve); (2) the classifier
or local LLM confidently resolves a phrasing on its own, and it gets
stored as raw_text -> {"intent": ..., "payload": ...} directly, so the
same request never has to hit the model again. resolve() also fuzzy-
matches close variants of an already-learned phrase (typos, small
rewordings), so learning generalizes a little instead of requiring an
exact repeat.
"""

import difflib
import json
import os
import re

import debug_agent

_FUZZY_CUTOFF = 0.84

_DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "learned_commands.json")
_path = _DEFAULT_PATH
_cache = None


def _normalize(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def set_path(path):
    """Override the storage path (used by tests). Clears the in-memory cache."""
    global _path, _cache
    _path = path
    _cache = None


def _load():
    global _cache
    if _cache is None:
        if os.path.exists(_path):
            try:
                with open(_path, "r", encoding="utf-8") as f:
                    _cache = json.load(f)
            except (OSError, json.JSONDecodeError):
                _cache = {}
        else:
            _cache = {}
    return _cache


def _save():
    try:
        with open(_path, "w", encoding="utf-8") as f:
            json.dump(_cache, f, indent=2, sort_keys=True)
    except OSError as exc:
        # The in-memory cache is already updated, so learning still works
        # for the rest of THIS session — but it won't persist, and without
        # logging this, that silent data loss is invisible until the next
        # restart when the learned command has just vanished.
        debug_agent.log_error("command-memory-save", exc)


def resolve(raw_text):
    """Return what raw_text was learned to mean: a canonical command
    string (human-taught) or a {"intent","payload"} dict (auto-learned).
    Falls back to the closest previously-learned phrase if there's no
    exact match, so typo'd repeats of a known command still resolve.
    Returns None if nothing is close enough.
    """
    data = _load()
    key = _normalize(raw_text)
    if key in data:
        return data[key]
    if not data:
        return None
    match = difflib.get_close_matches(key, data.keys(), n=1, cutoff=_FUZZY_CUTOFF)
    return data[match[0]] if match else None


def learn(raw_text, canonical_command):
    key = _normalize(raw_text)
    if not key or not canonical_command:
        return
    data = _load()
    data[key] = canonical_command
    _save()


def learn_resolved(raw_text, intent, payload):
    """Remember a phrasing the classifier/LLM resolved on its own, so an
    identical or near-identical request skips the model next time."""
    key = _normalize(raw_text)
    if not key or not intent or intent in {"unknown", "help", "noop"}:
        return
    data = _load()
    data[key] = {"intent": intent, "payload": payload or {}}
    _save()


def forget(raw_text):
    data = _load()
    key = _normalize(raw_text)
    if key in data:
        del data[key]
        _save()
        return True
    return False


def list_all():
    return dict(_load())
