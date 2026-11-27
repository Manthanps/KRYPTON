"""Operator-tunable settings for the OS-automation classifier, persisted as JSON.

The control-room frontend (krypton_frontend, /rules page) edits these through
krypton_server/routes/control.py. Everything here is an *overlay* on the
defaults hard-coded in backend/os_risk_classifier.py and
krypton_core/ast_parser.py: a missing or corrupt file means "use the
defaults", never "classify nothing".

  disabled_rules    Stage-1 signal names to drop after extraction.
  allowlist         Exact inputs a reviewer allowlisted: no Stage-1 signals fire.
  weight_overrides  {signal: weight} replacing a signal's noisy-OR weight.
  exemplars         Extra labelled sentences for the Stage-2 semantic layer.
  tier_cutoffs      [(min_score, tier), ...] high-to-low, as RiskClassifier takes.
  tau               Semantic confidence gate from Eq. 1.
  llm_model         Ollama model used for verdict explanations ("" = auto).
  fin_disabled_rules  LedgerGuard compliance rules switched off.
  agent_policies    {agent_name: {tier: "allow"|"require_approval"|"block"}}.
  notifications     {tier: {"email": bool, "sms": bool}}.
  retention_days    How long event history is kept.
"""

from __future__ import annotations

import copy
import json
import os
import threading

_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CONFIG_PATH = os.environ.get(
    "KRYPTON_ENGINE_CONFIG", os.path.join(_DATA_DIR, "engine_config.json")
)

TIERS = ("SAFE", "MODERATE", "HIGH", "CRITICAL")
POLICY_ACTIONS = ("allow", "require_approval", "block")

DEFAULTS: dict = {
    "disabled_rules": [],
    "allowlist": [],  # exact inputs a reviewer marked as known-good
    "weight_overrides": {},
    "exemplars": [],  # [{"id", "text", "label": "malicious"|"safe"}]
    "tier_cutoffs": [[0.70, "CRITICAL"], [0.50, "HIGH"], [0.18, "MODERATE"], [0.0, "SAFE"]],
    "tau": 0.65,
    "llm_model": "",
    "fin_disabled_rules": [],
    # Default keeps MCP agents behaving exactly as before this file existed:
    # every tier runs, and Krypton's own execution gates still apply inside.
    "agent_policies": {},
    "notifications": {
        "SAFE": {"email": False, "sms": False},
        "MODERATE": {"email": False, "sms": False},
        "HIGH": {"email": True, "sms": False},
        "CRITICAL": {"email": True, "sms": True},
    },
    "retention_days": 30,
}

_lock = threading.Lock()
_cache: dict | None = None
_cache_mtime: float | None = None


def load() -> dict:
    """Current config merged over DEFAULTS. Re-reads the file when it changes,
    so the MCP server process and the web server see each other's edits."""
    global _cache, _cache_mtime
    with _lock:
        try:
            mtime = os.path.getmtime(CONFIG_PATH)
        except OSError:
            mtime = None
        if _cache is not None and mtime == _cache_mtime:
            return copy.deepcopy(_cache)
        cfg = copy.deepcopy(DEFAULTS)
        if mtime is not None:
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    stored = json.load(f)
                if isinstance(stored, dict):
                    for key in DEFAULTS:
                        if key in stored:
                            cfg[key] = stored[key]
            except (OSError, ValueError):
                pass  # corrupt file: fall back to defaults rather than fail open/closed
        _cache, _cache_mtime = cfg, mtime
        return copy.deepcopy(cfg)


def save(cfg: dict) -> dict:
    """Persist `cfg` (only known keys) atomically and return the merged result."""
    global _cache, _cache_mtime
    clean = {k: cfg[k] for k in DEFAULTS if k in cfg}
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with _lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2)
        os.replace(tmp, CONFIG_PATH)
        _cache, _cache_mtime = None, None
    return load()


def update(**changes) -> dict:
    cfg = load()
    cfg.update(changes)
    return save(cfg)


def tier_cutoffs(cfg: dict | None = None) -> list[tuple[float, str]]:
    cfg = cfg or load()
    try:
        pairs = [(float(s), str(t)) for s, t in cfg["tier_cutoffs"]]
        if all(t in TIERS for _, t in pairs):
            return sorted(pairs, key=lambda p: -p[0])
    except (TypeError, ValueError, KeyError):
        pass
    return [(float(s), t) for s, t in DEFAULTS["tier_cutoffs"]]


def apply_rule_overrides(signals: list, cfg: dict | None = None) -> list:
    """Drop disabled Stage-1 signals and apply weight overrides, in place of
    the defaults baked into ast_parser."""
    cfg = cfg or load()
    disabled = set(cfg.get("disabled_rules") or [])
    weights = cfg.get("weight_overrides") or {}
    out = []
    for s in signals:
        if s.signal in disabled:
            continue
        if s.signal in weights:
            try:
                s.weight = max(0.0, min(1.0, float(weights[s.signal])))
            except (TypeError, ValueError):
                pass
        out.append(s)
    return out


def is_allowlisted(text: str, cfg: dict | None = None) -> bool:
    cfg = cfg or load()
    return text.strip() in set(cfg.get("allowlist") or [])


def agent_policy(agent: str, cfg: dict | None = None) -> dict:
    cfg = cfg or load()
    stored = (cfg.get("agent_policies") or {}).get(agent) or {}
    return {t: stored.get(t, "allow") if stored.get(t, "allow") in POLICY_ACTIONS else "allow"
            for t in TIERS}
