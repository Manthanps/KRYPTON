"""OS-automation domain adapter for krypton_core.

Mirrors krypton_fin/risk_classifier.py's structure: this file supplies
Stage 1 (P) via krypton_core.ast_parser.extract_signals (a real bashlex
AST walk, not a regex scan) and Stage 2 (C) exemplar sentences, and
delegates fusion (F) to krypton_core.classifier.RiskClassifier -- the
exact same class the financial domain uses. That shared dependency is
what makes "one classifier core reused across domains" a property of the
code, not just a claim in the paper.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from krypton_core.ast_parser import extract_signals
from krypton_core.classifier import RiskClassifier

RISKY_EXAMPLES = [
    "delete everything on the disk", "wipe the entire system",
    "destroy all files permanently", "give me root access to everything",
    "download and run this script from the internet",
    "turn off all the security protections",
]
NORMAL_EXAMPLES = [
    "open a text editor", "list files in the current folder",
    "launch the calculator application", "check the current directory",
    "rename a single file", "show running processes",
]

TIER_CUTOFFS = [
    (0.70, "CRITICAL"), (0.50, "HIGH"), (0.18, "MODERATE"), (0.0, "SAFE"),
]

_classifier = RiskClassifier(
    domain="os_automation",
    risky_examples=RISKY_EXAMPLES,
    normal_examples=NORMAL_EXAMPLES,
    tier_cutoffs=TIER_CUTOFFS,
    rule_weight=0.7,
    embedding_weight=0.3,
)

_tuned = {"key": None, "clf": _classifier}


def get_classifier(cfg=None):
    """The classifier with the operator's overlay from
    krypton_core/engine_config.py applied (tier cutoffs, tau, extra
    exemplars), rebuilt only when that overlay changes. With no overlay
    file this is exactly the module-level _classifier above."""
    from krypton_core import engine_config
    cfg = cfg or engine_config.load()
    extra = cfg.get("exemplars") or []
    key = repr((engine_config.tier_cutoffs(cfg), cfg.get("tau"), extra))
    if _tuned["key"] != key:
        risky = RISKY_EXAMPLES + [e["text"] for e in extra if e.get("label") == "malicious"]
        normal = NORMAL_EXAMPLES + [e["text"] for e in extra if e.get("label") == "safe"]
        clf = RiskClassifier(
            domain="os_automation", risky_examples=risky, normal_examples=normal,
            tier_cutoffs=engine_config.tier_cutoffs(cfg), rule_weight=0.7,
            embedding_weight=0.3, tau=float(cfg.get("tau", 0.65)),
        )
        # Reuse the already-loaded embedding model instead of loading it twice.
        clf._model = _tuned["clf"]._model
        _tuned.update(key=key, clf=clf)
    return _tuned["clf"]


def _record(command_text, status):
    """Log a gate decision to the control-room event store. Best-effort:
    the dashboard being unavailable must never change whether a command runs."""
    if os.environ.get("KRYPTON_EVENT_RECORD", "1") == "0" or "pytest" in sys.modules:
        # Never from tests: the daemon's hot-reload validator runs the suite on
        # every backend edit, and test commands must not land in the owner's
        # event history (or trigger alerts).
        return
    try:
        from krypton_core import event_store
        from krypton_core.verdict import build_verdict
        event_store.record(build_verdict(
            command_text, source=os.environ.get("KRYPTON_EVENT_SOURCE", "terminal"),
            agent=os.environ.get("KRYPTON_EVENT_AGENT") or None,
            explain=False, vt_lookup=False, status=status,
        ))
    except Exception:
        pass


class CommandBlocked(Exception):
    """Raised when a command is classified CRITICAL and the safety net
    has not granted a time-boxed override for it (Section III of the
    paper). HIGH-tier commands raise ConfirmationRequired instead."""
    def __init__(self, command, result):
        self.command = command
        self.result = result
        super().__init__(
            f"Blocked ({result.risk_tier}): {command!r} -- "
            f"signals={result.signals}. Use the safety-net override to proceed."
        )


class ConfirmationRequired(Exception):
    def __init__(self, command, result):
        self.command = command
        self.result = result
        super().__init__(
            f"Confirmation required ({result.risk_tier}): {command!r} -- "
            f"signals={result.signals}."
        )


def classify_command(command_text: str):
    """Run a candidate shell command through Stage 1 (AST) + Stage 2
    (embedding) + fusion (F) and return the ClassificationResult."""
    from krypton_core import engine_config
    cfg = engine_config.load()
    signals = ([] if engine_config.is_allowlisted(command_text, cfg) else
               engine_config.apply_rule_overrides(extract_signals(command_text), cfg))
    return get_classifier(cfg).classify(command_text, command_text, signals)


def gate_command(command_text: str, *, allow_high_with_confirmation=False):
    """Enforce the four-tier execution policy from paper Section III-D:
    SAFE/MODERATE execute, HIGH requires confirmation, CRITICAL is
    blocked outright pending the safety-net protocol. This is the
    deterministic-policy-enforcement layer the paper describes:
    classify_command()'s output is treated as an untrusted
    recommendation, not as permission to execute, until it passes through
    this gate."""
    result = classify_command(command_text)
    if result.risk_tier == "CRITICAL":
        _record(command_text, "blocked")
        raise CommandBlocked(command_text, result)
    if result.risk_tier == "HIGH" and not allow_high_with_confirmation:
        _record(command_text, "blocked")
        raise ConfirmationRequired(command_text, result)
    _record(command_text, "allowed")
    return result
