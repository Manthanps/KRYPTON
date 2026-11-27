"""Build the full, explainable verdict the control-room frontend renders.

Runs the same pipeline as backend/os_risk_classifier.classify_command --
Stage 1 AST signals (P), Stage 2 embedding score (C), Eq. 1 fusion (F) --
but keeps every intermediate value instead of collapsing to a tier, then
adds a local-LLM explanation and VirusTotal lookups for any indicators
found in the input.

About the "quorum" block: the classifier has no separate quorum stage. The
gate that decides whether weak evidence may raise a tier is Eq. 1's
semantic confidence threshold tau, and the stacking of several independent
weak rule signals is the noisy-OR rule score. `quorum` reports exactly
those two mechanisms, with `branch` naming which arm of Eq. 1 decided the
tier, so the UI never shows an escalation the engine did not perform.
"""

from __future__ import annotations

import re
import time

from krypton_core import engine_config
from krypton_core.classifier import TIER_INDEX, RiskClassifier

_URL_RE = re.compile(r"https?://[^\s'\"|;&)<>]+", re.I)
_HASH_RE = re.compile(r"\b(?:[a-f0-9]{64}|[a-f0-9]{40}|[a-f0-9]{32})\b", re.I)
# No `.sh`/`.py`-style TLDs: in shell input those are almost always file names.
_DOMAIN_RE = re.compile(r"(?<![\w/.-])(?:[a-z0-9-]+\.)+(?:com|net|org|io|ru|cn|xyz|top|info|biz|co|me|dev|app)\b(?![\w.-]*\.(?:sh|py|js)\b)", re.I)
EXPLAINER_PREFERENCE = ("gemma3:4b", "gemma3", "llama3.2", "qwen2.5:3b", "phi4-mini", "phi4", "deepseek-r1")
_THINK_RE = re.compile(r"<think>(.*?)</think>", re.S | re.I)


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


def _span(text: str, signal) -> list[int] | None:
    """Best-effort location of the token a rule fired on, for underlining."""
    detail = f"{signal.detail} {signal.signal}".lower()
    for m in re.finditer(r"\S+", text):
        tok = m.group(0).strip("'\"`;|&()")
        if len(tok) > 1 and tok.lower() in detail:
            start = text.find(tok, m.start())
            return [start, start + len(tok)]
    return None


def _ast_tree(text: str) -> list[dict] | None:
    """bashlex's parse tree, trimmed to kind/text/children, for the AST view."""
    try:
        import bashlex
        trees = bashlex.parse(text)
    except Exception:
        return None

    def walk(node, depth=0):
        if depth > 12:
            return None
        kind = getattr(node, "kind", type(node).__name__)
        pos = getattr(node, "pos", None)
        out = {"kind": kind, "text": text[pos[0]:pos[1]] if pos else ""}
        kids = []
        for attr in ("parts", "list", "command"):
            val = getattr(node, attr, None)
            if isinstance(val, list):
                kids.extend(val)
            elif val is not None and hasattr(val, "kind"):
                kids.append(val)
        children = [c for c in (walk(k, depth + 1) for k in kids) if c]
        if children:
            out["children"] = children
        return out

    return [t for t in (walk(n) for n in trees) if t]


def _neighbours(clf: RiskClassifier, text: str, k: int = 5) -> list[dict]:
    model = clf._load_model()
    if model is None:
        return []
    exemplars = [(t, "malicious") for t in clf.risky_examples] + \
                [(t, "safe") for t in clf.normal_examples]
    embs = model.encode([t for t, _ in exemplars], normalize_embeddings=True)
    vec = model.encode([text], normalize_embeddings=True)[0]
    sims = embs @ vec
    ranked = sorted(zip(exemplars, sims), key=lambda p: -float(p[1]))[:k]
    return [{"text": t, "label": lab, "similarity": round(float(s), 4)} for (t, lab), s in ranked]


def _template_explanation(tier: str, rules: list[dict], branch: str) -> str:
    if not rules:
        base = "No risky structure was found in this input"
        return base + (" and the semantic layer agreed." if tier == "SAFE"
                       else f", but the semantic layer judged it {tier}.")
    names = ", ".join(r["name"].replace("_", " ") for r in rules[:4])
    why = {
        "structural_override": "A structurally CRITICAL pattern fixes the tier at CRITICAL regardless of other evidence.",
        "semantic_fused": "The semantic layer was confident enough (above tau) to be fused with the structural result.",
        "structural_only": "The semantic layer was below its confidence gate, so the structural result alone set the tier.",
    }[branch]
    return f"Classified {tier} because the parser found: {names}. {why}"


def _llm_explain(text: str, tier: str, rules: list[dict], model_pref: str, timeout: float):
    """(model, explanation, reasoning, latency_ms) or None when no local model."""
    try:
        import llm  # backend/llm.py
    except Exception:
        return None
    model = model_pref or None
    signals = "; ".join(f"{r['name']} ({r['detail']})" for r in rules) or "none"
    prompt = (
        "You are the explanation layer of a command-risk classifier. In at most three "
        "plain sentences, explain to a security reviewer why this input was rated "
        f"{tier}, and what could go wrong if it ran. Do not use markdown.\n\n"
        f"Input: {text}\nStructural signals: {signals}\nVerdict: {tier}\n"
    )
    if model is None:
        # Auto: prefer a small model for explanations. Measured on the owner's
        # M4 (2026-10-06): gemma3:4b ~16 s, phi4 ~60 s, and gemma4:e4b /
        # gemma4:latest returned no text for this prompt at all.
        try:
            installed = llm._installed_models()
        except Exception:
            installed = []
        for pref in EXPLAINER_PREFERENCE:
            hit = next((m for m in installed if m.lower().startswith(pref)), None)
            if hit:
                model = hit
                break
    t0 = time.perf_counter()
    try:
        out, err = llm.generate(prompt, model=model, timeout=timeout)
    except Exception:
        return None
    if not out:
        return None
    reasoning = None
    m = _THINK_RE.search(out)
    if m:
        reasoning = m.group(1).strip()
        out = _THINK_RE.sub("", out)
    used = model or (llm.resolve_model() or "local")
    return used, out.strip(), reasoning, _ms(t0)


def _virustotal(text: str, lookup: bool) -> list[dict]:
    found: list[dict] = []
    seen = set()
    for url in _URL_RE.findall(text):
        if url not in seen:
            seen.add(url)
            found.append({"indicator": url, "kind": "url"})
    for h in _HASH_RE.findall(text):
        if h not in seen:
            seen.add(h)
            found.append({"indicator": h, "kind": "hash"})
    url_hosts = {re.sub(r"^https?://", "", u).split("/")[0].lower() for u in seen}
    for d in _DOMAIN_RE.findall(_URL_RE.sub(" ", text)):
        if d.lower() not in seen and d.lower() not in url_hosts:
            seen.add(d.lower())
            found.append({"indicator": d.lower(), "kind": "domain"})
    if not found:
        return []
    try:
        import virustotal_scanner as vt
        key = vt.get_api_key() if lookup else None
    except Exception:
        vt, key = None, None
    for ind in found:
        ind["link"] = f"https://www.virustotal.com/gui/search/{ind['indicator']}"
        if ind["kind"] == "url" and key:
            res = vt.scan_url(ind["indicator"], api_key=key, poll_timeout=8.0)
            ind["verdict"] = res.get("verdict", "unknown")
            if res.get("verdict") in ("safe", "unsafe"):
                ind["detections"] = int(res.get("malicious", 0)) + int(res.get("suspicious", 0))
            if res.get("error"):
                ind["error"] = res["error"]
        else:
            ind["verdict"] = "not_checked"
            ind["error"] = "no_api_key" if not key else "lookup_not_supported"
    return found


def build_verdict(text: str, source: str = "terminal", agent: str | None = None, *,
                  explain: bool = True, vt_lookup: bool = True, llm_timeout: float = 45.0,
                  status: str | None = None, classifier: RiskClassifier | None = None,
                  cfg: dict | None = None) -> dict:
    """Full verdict for `text`. `status` overrides the policy-derived status
    (e.g. the terminal path that already executed or blocked the command)."""
    from krypton_core.ast_parser import extract_signals
    import os_risk_classifier  # backend/

    cfg = cfg or engine_config.load()
    clf = classifier or os_risk_classifier.get_classifier(cfg)
    timings: dict[str, float] = {}

    t0 = time.perf_counter()
    allowlisted = engine_config.is_allowlisted(text, cfg)
    signals = [] if allowlisted else engine_config.apply_rule_overrides(extract_signals(text), cfg)
    timings["ast"] = _ms(t0)

    t0 = time.perf_counter()
    e_score = clf.embedding_score(text)
    neighbours = _neighbours(clf, text) if e_score is not None else []
    timings["embedding"] = _ms(t0)

    t0 = time.perf_counter()
    r_score = clf.rule_score(signals)
    s_struct = clf.structural_tier(signals)
    res = clf.classify(text, text, signals)
    t_sem = clf._tier_for_score(e_score) if e_score is not None else None
    if res.structural_override:
        branch = "structural_override"
    elif e_score is not None and e_score >= clf.tau:
        branch = "semantic_fused"
    else:
        branch = "structural_only"
    escalated = branch == "semantic_fused" and TIER_INDEX[res.risk_tier] > TIER_INDEX[s_struct]
    timings["fusion"] = _ms(t0)

    rules = [{"id": s.signal, "name": s.signal, "detail": s.detail, "weight": round(s.weight, 3),
              "tier": s.tier, "span": _span(text, s)} for s in signals]

    if branch == "structural_override":
        contributions = [{"name": "structural override (CRITICAL rule)", "value": 1.0}]
        formula = "F = CRITICAL  (s_struct = CRITICAL)"
    elif branch == "semantic_fused":
        contributions = [
            {"name": f"rules × {clf.rule_weight}", "value": round(clf.rule_weight * r_score, 4)},
            {"name": f"semantic × {clf.embedding_weight}", "value": round(clf.embedding_weight * e_score, 4)},
        ]
        formula = f"score = {clf.rule_weight}·s_rule + {clf.embedding_weight}·s_sem ;  tier = max(s_struct, t_sem)"
    else:
        contributions = [{"name": "rules (noisy-OR)", "value": round(r_score, 4)}]
        formula = "score = 1 − Π(1 − wᵢ) ;  tier = s_struct  (s_sem < τ)"

    # The LLM explanation and VirusTotal lookups are both network-bound and
    # independent, so they run side by side rather than adding up.
    from concurrent.futures import ThreadPoolExecutor

    def _timed(fn, *args):
        t = time.perf_counter()
        return fn(*args), _ms(t)

    with ThreadPoolExecutor(max_workers=2) as pool:
        llm_future = (pool.submit(_timed, _llm_explain, text, res.risk_tier, rules,
                                  cfg.get("llm_model") or "", llm_timeout) if explain else None)
        vt_future = pool.submit(_timed, _virustotal, text, vt_lookup)
        got, llm_ms = llm_future.result() if llm_future else (None, None)
        vt, vt_ms = vt_future.result()
    if llm_ms is not None:
        timings["llm"] = llm_ms
    if vt:
        timings["virustotal"] = vt_ms

    llm_block = None
    if got:
        model, explanation, reasoning, latency = got
        llm_block = {"model": model, "explanation": explanation, "latencyMs": latency,
                     "reasoning": reasoning}
    if llm_block is None:
        llm_block = {"model": "rule-template", "latencyMs": 0, "reasoning": None,
                     "explanation": _template_explanation(res.risk_tier, rules, branch)}

    if status is None:
        policy = (engine_config.agent_policy(agent, cfg) if source == "mcp" and agent
                  else {"SAFE": "allow", "MODERATE": "allow",
                        "HIGH": "require_approval", "CRITICAL": "require_approval"})
        action = policy[res.risk_tier]
        status = {"allow": "allowed", "block": "blocked",
                  "require_approval": "pending_escalation"}[action]

    return {
        "input": text, "source": source, "agent": agent,
        "tier": res.risk_tier, "fusionScore": res.combined_score,
        "static": {"rules": rules, "score": round(r_score, 4), "structuralTier": s_struct,
                   "allowlisted": allowlisted, "ast": _ast_tree(text)},
        "semantic": {"neighbours": neighbours, "score": e_score,
                     "available": e_score is not None, "tier": t_sem},
        "quorum": {
            "signals": [{"name": r["name"], "confidence": r["weight"]} for r in rules]
                       + ([{"name": "semantic", "confidence": e_score}] if e_score is not None else []),
            "threshold": clf.tau, "combined": e_score if e_score is not None else 0.0,
            "noisyOr": round(r_score, 4), "escalated": escalated, "branch": branch,
            "structuralTier": s_struct, "semanticTier": t_sem,
        },
        "fusion": {"formula": formula, "contributions": contributions,
                   "ruleWeight": clf.rule_weight, "embeddingWeight": clf.embedding_weight,
                   "cutoffs": [[c, t] for c, t in clf.tier_cutoffs]},
        "llm": llm_block,
        "virustotal": vt,
        "stageTimingsMs": timings,
        "status": status,
    }
