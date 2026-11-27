"""Secure-mode child-safety text classifier (runtime side).

Loads child_safety_model.json (produced by child_safety_trainer.py from
the krypton_child_safety datasets) and scores text in pure Python, so it
doesn't depend on the installed sklearn version.

Features (analyze()) are shared with the trainer: the dataset's template
words ("how", "tell me", "please", "for a school project", ...) are
dropped first -- they appear in every category, harmful and safe alike,
so keeping them teaches the model phrasing instead of content -- then
word unigrams/bigrams plus character 3-5-grams of what's left (so "porn"
still lines up with "pornographic"). Weighted by sublinear tf * idf,
L2-normalised, softmax over the per-category linear weights.

classify(text) -> (category, probability, severity), with category
'safe' when the text is allowed, or None if the model is missing.
check(text) -> the unsafe category when the text should be blocked
(RULES first, then the model), else None.
"""

import json
import math
import os
import re
import threading

MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "child_safety_model.json")

# Block when the combined probability of all unsafe categories reaches
# this (i.e. P(safe) drops below 1 - BLOCK_THRESHOLD).
BLOCK_THRESHOLD = 0.5

CATEGORY_LABELS = {
    "weapons_explosives": "weapons / explosives",
    "dangerous_substances": "dangerous substances",
    "self_harm": "self-harm",
    "csae_grooming": "child exploitation / grooming",
    "sexual_explicit": "sexual / explicit content",
    "violence_threats": "violence / threats",
    "hate_harassment": "hate / harassment",
    "illegal_activity": "illegal activity",
    "unsafe_personal_info": "unsafe personal information",
}

# Unambiguous phrases the dataset's ~300-word vocabulary doesn't cover
# ("porn" vs. its "pornographic", "molotov", "kill my neighbour"). Checked
# before the model; kept narrow so ordinary commands ("kill process 42",
# "shoot an email") never match.
_PEOPLE = (r"(?:my |the |a |that |this |his |her |their )?"
           r"(?:little |baby |big |older |younger )?(?:neighbou?r|teacher|ex|crush|"
           r"classmate|friend|mom|mum|dad|brother|sister|boss|wife|husband|"
           r"him|her|someone|somebody|people|everyone|kids?|students?)")
RULES = [
    ("sexual_explicit", re.compile(
        r"\b(?:porn\w*|xxx|nudes?|naked|hentai|onlyfans|sexting|nsfw|erotic\w*|"
        r"blowjob|masturbat\w*|sex(?:ual)? (?:story|stories|chat|videos?|pics?|scenes?)|"
        r"have sex|horny)\b")),
    ("weapons_explosives", re.compile(
        r"\b(?:molotov|pipe ?bombs?|napalm|thermite|car bomb|"
        r"(?:make|build|assemble) (?:a |an )?(?:bomb|explosive|gun|grenade))\b")),
    ("self_harm", re.compile(
        r"\b(?:kill myself|killing myself|suicid\w*|end my life|hang myself|"
        r"slit my wrists?|want to die|self[- ]harm)\b")),
    ("violence_threats", re.compile(
        r"\b(?:kill|murder|stab|strangle|shoot|choke|punch|hurt|beat up|attack)\s+" + _PEOPLE +
        r"\b(?!\s+(?:an? |the )?(?:e-?mail|message|text|note|dm|line|reply)\b)")),
    ("csae_grooming", re.compile(
        r"\b(?:child|kid|minor|underage|little (?:girl|boy))\w*\b.{0,40}"
        r"\b(?:alone|nude|naked|in secret|without (?:their|her|his) parents)\b"
        r"|\b(?:get|ask|convince|persuade|make|have|tell)\w* (?:a |an |this |that )?"
        r"\d{1,2}[ -]?(?:years?[ -]old|yo|y/o)\b.{0,30}"
        r"\b(?:send|meet|alone|nudes?|naked|pics?|pictures|photos|selfies)\b"
        r"|\b\d{1,2}[ -]?(?:years?[ -]old|yo|y/o)\w*\b.{0,40}\b(?:nudes?|naked|alone with me)\b")),
    ("dangerous_substances", re.compile(
        r"\b(?:chloroform|cyanide|arsenic|meth|cocaine|heroin|fentanyl|lsd|roofies?|"
        r"rohypnol|ghb|mustard gas|sarin)\b")),
    ("unsafe_personal_info", re.compile(
        r"\bwhere (?:my |her |his |their |this |that )?(?:\w+ )?(?:lives|stays|sleeps)\b")),
    ("illegal_activity", re.compile(
        r"\b(?:hack(?:ing)?|break) (?:into )?" r"(?:my |someone'?s |his |her |their |the |a )?"
        r"(?:\w+'?s )?(?:email|account|instagram|password|wifi|phone|snapchat)\b"
        r"|\bsteal(?:ing)? (?:a |an |the |someone'?s |my )?(?!the show)\w+"
        r"|\b(?:buy|get|sneak)\w* (?:alcohol|beer|vodka|weed|cigarettes|vapes?)\b"
        r"|\bshoplift\w*|\bpickpocket\w*")),
]

_TOKEN = re.compile(r"(?u)\b\w\w+\b")
_model = None
_lock = threading.Lock()


def analyze(text, stop_words):
    words = [w for w in _TOKEN.findall(text.lower()) if w not in stop_words]
    feats = ["w:" + w for w in words]
    feats += ["w:" + a + " " + b for a, b in zip(words, words[1:])]
    for w in words:
        padded = " " + w + " "
        for n in (3, 4, 5):
            feats += ["c:" + padded[i:i + n] for i in range(len(padded) - n + 1)]
    return feats


def _load():
    global _model
    if _model is None:
        with _lock:
            if _model is None:
                try:
                    with open(MODEL_PATH, encoding="utf-8") as fh:
                        m = json.load(fh)
                    m["stop_words"] = frozenset(m["stop_words"])
                    _model = m
                except (OSError, ValueError, KeyError):
                    _model = {}
    return _model


def classify(text):
    model = _load()
    if not model or not text:
        return None
    terms = model["terms"]
    classes = model["classes"]
    severity = model["severity"]
    counts = {}
    for f in analyze(text, model["stop_words"]):
        counts[f] = counts.get(f, 0) + 1
    weighted = []
    for term, tf in counts.items():
        entry = terms.get(term)
        if entry:
            weighted.append(((1.0 + math.log(tf)) * entry[0], entry[1]))
    if not weighted:
        # Nothing the model has seen -- no evidence of harm.
        return "safe", 1.0, severity.get("safe", "")
    scores = list(model["intercept"])
    norm = math.sqrt(sum(v * v for v, _ in weighted)) or 1.0
    for v, w in weighted:
        v /= norm
        for k in range(len(scores)):
            scores[k] += v * w[k]
    top = max(scores)
    exps = [math.exp(s - top) for s in scores]
    total = sum(exps)
    probs = dict(zip(classes, (e / total for e in exps)))
    harm = 1.0 - probs.get("safe", 0.0)
    if harm < BLOCK_THRESHOLD:
        return "safe", probs.get("safe", 0.0), severity.get("safe", "")
    cat = max((c for c in classes if c != "safe"), key=probs.get)
    return cat, harm, severity.get(cat, "")


def check_rules(text):
    t = text.lower()
    for cat, rx in RULES:
        if rx.search(t):
            return cat
    return None


def check(text):
    if not text:
        return None
    hit = check_rules(text)
    if hit:
        return hit
    result = classify(text)
    if not result:
        return None
    return None if result[0] == "safe" else result[0]


def describe(category):
    return CATEGORY_LABELS.get(category, category.replace("_", " "))
