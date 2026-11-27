"""Domain-agnostic two-stage hybrid risk classifier.

Implements the fusion policy described in the Krypton paper, Eq. (1):

    F(s_struct, t_sem, s_sem) =
        CRITICAL                      if s_struct == CRITICAL
        max(s_struct, t_sem)          if s_sem >= tau
        s_struct                      otherwise

This module is intentionally domain-blind. A domain adapter (financial
transactions, OS shell commands, outbound email, ...) supplies:

  - a `signal_extractor(item) -> list[RuleSignal]` callable for Stage 1
    (structural / rule-based signal extraction, P)
  - `risky_examples` / `normal_examples`: exemplar sentences for Stage 2
    (semantic embedding scoring, C)

and gets back a shared, tested implementation of noisy-OR rule scoring,
embedding similarity scoring, and risk-max-with-override fusion (F).

The financial domain (krypton_fin), OS-automation domain
(backend/os_risk_classifier.py), and Gmail domain
(backend/gmail_risk_classifier.py) all construct a RiskClassifier from
this module rather than re-implementing the pipeline -- this is what
makes the "one classifier core reused across domains" claim in the paper
verifiable in code, not just asserted in prose.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

TIER_ORDER = ["SAFE", "MODERATE", "HIGH", "CRITICAL"]
TIER_INDEX = {t: i for i, t in enumerate(TIER_ORDER)}


@dataclass
class RuleSignal:
    """One structurally-verified risk signal emitted by Stage 1 (P)."""
    signal: str
    detail: str
    weight: float          # contribution to the noisy-OR rule score, 0-1
    tier: str = "HIGH"     # severity this signal alone implies if it is
                            # the ONLY thing that fired (used for the
                            # structurally-CRITICAL override in Eq. 1)


@dataclass
class ClassificationResult:
    domain: str
    item_id: str
    rule_score: float
    embedding_score: float | None
    combined_score: float
    risk_tier: str
    structural_override: bool
    signals: list = field(default_factory=list)


class RiskClassifier:
    """Reusable implementation of P -> C -> F for one domain.

    Parameters
    ----------
    domain : str
        Domain name, used only for logging / audit trail (e.g. "financial",
        "os_automation", "gmail").
    risky_examples, normal_examples : list[str]
        Exemplar descriptions used to anchor the semantic embedding stage.
    tier_cutoffs : list[(float, str)]
        Sorted high-to-low list of (min combined score, tier) pairs.
    rule_weight, embedding_weight : float
        Fusion weights for the two stages when both are available.
    tau : float
        Confidence threshold below which the semantic score cannot raise
        the tier on its own (see Eq. 1 in the paper).
    embedding_model_name : str
        sentence-transformers model id. Defaults to all-MiniLM-L6-v2, the
        same model used by the financial-domain classifier.
    """

    def __init__(
        self,
        domain: str,
        risky_examples: list[str],
        normal_examples: list[str],
        tier_cutoffs=None,
        rule_weight: float = 0.7,
        embedding_weight: float = 0.3,
        # Tuned against krypton_core/eval_os_benchmark.py with the real
        # all-MiniLM-L6-v2 model (see that script's tau sweep): raw cosine
        # similarity for literal shell-command text is noisy against the
        # risky/normal exemplar sentences -- e.g. "whoami" scored 0.552,
        # close enough to "sudo rm -rf /var" (0.611) that a low tau let
        # the semantic stage wrongly override an already-correct
        # structural read. 0.65 is the smallest value clearing every
        # false-escalation score observed (max 0.617). This default is
        # shared by every domain built on RiskClassifier that doesn't
        # pass its own tau (currently os_automation and gmail) -- neither
        # is validated by the OS-shell benchmark this value was tuned on.
        tau: float = 0.65,
        embedding_model_name: str = "all-MiniLM-L6-v2",
    ):
        self.domain = domain
        self.risky_examples = risky_examples
        self.normal_examples = normal_examples
        self.tier_cutoffs = tier_cutoffs or [
            (0.70, "CRITICAL"), (0.50, "HIGH"), (0.18, "MODERATE"), (0.0, "SAFE"),
        ]
        self.rule_weight = rule_weight
        self.embedding_weight = embedding_weight
        self.tau = tau
        self.embedding_model_name = embedding_model_name
        self._model = None
        self._example_cache = None

    # -- Stage 2: semantic embeddings (C) --------------------------------

    def _load_model(self):
        if self._model is None:
            if os.environ.get("KRYPTON_USE_EMBEDDINGS") != "1":
                self._model = False
                return None
            try:
                from transformers.utils import logging as hf_logging
                hf_logging.disable_progress_bar()
                hf_logging.set_verbosity_error()
                from sentence_transformers import SentenceTransformer
                try:
                    # Prefer the local cache so repeated runs don't touch
                    # the network at all.
                    self._model = SentenceTransformer(
                        self.embedding_model_name, local_files_only=True
                    )
                except Exception:
                    # Not cached yet on this machine -- fetch it from the
                    # Hub. Previously this path fell through to the broad
                    # `except Exception as exc` below and silently degraded
                    # to rules-only mode even when the model was fetchable,
                    # which masked "not cached" behind "unavailable".
                    self._model = SentenceTransformer(self.embedding_model_name)
            except Exception as exc:
                print(f"[krypton_core:{self.domain}] embedding model unavailable "
                      f"({exc}); rules-only mode")
                self._model = False
        return self._model or None

    def _example_embeddings(self, model):
        if self._example_cache is None:
            self._example_cache = (
                model.encode(self.risky_examples, normalize_embeddings=True),
                model.encode(self.normal_examples, normalize_embeddings=True),
            )
        return self._example_cache

    def embedding_score(self, description: str) -> float | None:
        """0-1: how much closer `description` sits to risky exemplars than
        to normal ones. None when the embedding model is unavailable, in
        which case Stage 1 alone drives classification (rules-only
        fallback, matching the untrusted-recommendation principle: absence
        of the semantic signal never lowers the effective risk tier)."""
        model = self._load_model()
        if model is None or not description:
            return None
        risky_emb, normal_emb = self._example_embeddings(model)
        vec = model.encode([description], normalize_embeddings=True)[0]
        risky_sim = float(max(risky_emb @ vec))
        normal_sim = float(max(normal_emb @ vec))
        return max(0.0, min(1.0, (risky_sim - normal_sim + 1.0) / 2.0))

    # -- Stage 1 combination: noisy-OR (P output -> rule_score) ----------

    @staticmethod
    def rule_score(signals: list[RuleSignal]) -> float:
        """Noisy-OR: stacked signals raise the score with diminishing
        returns instead of saturating at 1.0 on the first match."""
        clean_prob = 1.0
        for s in signals:
            clean_prob *= 1.0 - s.weight
        return 1.0 - clean_prob

    @staticmethod
    def structural_tier(signals: list[RuleSignal]) -> str:
        """s_struct in Eq. 1: the discrete severity of the highest-severity
        individual rule that fired, SAFE if none fired. This is
        deliberately NOT derived from the continuous noisy-OR rule_score --
        one CRITICAL-tagged signal must floor the tier at CRITICAL even if
        its individual weight is small, and conversely several weak
        MODERATE signals stacking past a numeric threshold must not, by
        themselves, manufacture a CRITICAL verdict Eq. 1 never licenses."""
        if not signals:
            return "SAFE"
        return max((s.tier for s in signals), key=lambda t: TIER_INDEX[t])

    def _tier_for_score(self, score: float) -> str:
        for cutoff, tier in self.tier_cutoffs:
            if score >= cutoff:
                return tier
        return "SAFE"

    # -- Fusion (F): Eq. 1, risk-max-with-override --------------------------

    def classify(self, item_id: str, description: str,
                 signals: list[RuleSignal]) -> ClassificationResult:
        r_score = self.rule_score(signals)
        e_score = self.embedding_score(description)
        s_struct = self.structural_tier(signals)

        if s_struct == "CRITICAL":
            # Eq. 1, branch 1: a structurally-CRITICAL match cannot be
            # downgraded by a weak or absent semantic score.
            tier = "CRITICAL"
            combined = 1.0
            override = True
        elif e_score is not None and e_score >= self.tau:
            # Eq. 1, branch 2: semantic stage is confident enough to
            # influence the tier -- fuse as max(s_struct, t_sem).
            t_sem = self._tier_for_score(e_score)
            combined = self.rule_weight * r_score + self.embedding_weight * e_score
            tier = max(s_struct, t_sem, key=lambda t: TIER_INDEX[t])
            override = False
        else:
            # Eq. 1, branch 3: semantic signal not trusted -- s_struct
            # alone governs, but we still report the noisy-OR score for
            # audit purposes.
            combined = r_score
            tier = s_struct
            override = False

        return ClassificationResult(
            domain=self.domain,
            item_id=item_id,
            rule_score=round(r_score, 3),
            embedding_score=round(e_score, 3) if e_score is not None else None,
            combined_score=round(combined, 3),
            risk_tier=tier,
            structural_override=override,
            signals=[s.signal for s in signals],
        )
