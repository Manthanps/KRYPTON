"""SwiftKey-style next-word prediction for KRYPTON's command bar.

Trains a word-level n-gram model (up to 4-grams, "stupid backoff" scoring)
on every example phrase in "krypton examples.xlsx" (via
prompt_examples_trainer.load_rows -- ~130K phrases x 24 phrasing styles),
plus whatever commands the user actually runs (learn()). The two are kept as
separate distributions and interpolated per context, so a command you've
run once or twice outranks thousands of dataset phrasings.

Two prediction modes, same as a phone keyboard:
  - text ends in a space  -> predict the NEXT word ("open " -> youtube, the, chrome)
  - text ends mid-word    -> COMPLETE the current word ("open yo" -> youtube, your)

Training on 130K phrases takes ~2s (mostly openpyxl), so the built model is
cached as JSON next to this file and rebuilt only when the xlsx is newer.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections import Counter, defaultdict

import prompt_examples_trainer as trainer

ORDER = 4                      # max n-gram length (context = ORDER-1 words)
BACKOFF = 0.4                  # stupid-backoff penalty per order dropped
USER_TRUST = 2                 # after N uses of a context, user history gets ~N/(N+2) of the say
MAX_FOLLOWERS = 12             # keep top-N next words per context (keeps model small)
MIN_CONTEXT_COUNT = 2          # drop contexts seen once (noise from typo/slang styles)

_HERE = os.path.dirname(os.path.abspath(__file__))
_CACHE_PATH = os.path.join(_HERE, ".next_word_model.json")
_USER_PATH = os.path.join(os.path.expanduser("~"), ".krypton", "next_word_user.json")

# Words, optionally with an internal apostrophe/dot/@/- ("don't", "report.pdf",
# "a@b.com", "e-mail"). Trailing punctuation is dropped.
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:['.@_\-][a-z0-9]+)*")
BOS = "<s>"

# The matrix deliberately includes misspelled/slang/mixed-language phrasings to
# stress-test the intent parser -- good for that, bad for a keyboard (it would
# suggest "youtbue"). Those styles are left out of training.
EXCLUDED_STYLES = {"spelling variation", "slang", "mixed language"}
# Conversational fillers the matrix sprinkles everywhere; never worth suggesting.
FILLERS = {"uh", "um", "umm", "hmm", "erm", "yo", "like", "okay", "ok", "so", "yeah", "pls", "plz"}


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _count_ngrams(phrases, weight=1):
    """{context_tuple_joined: Counter(next_word)} for context lengths 0..ORDER-1."""
    table: dict[str, Counter] = defaultdict(Counter)
    for phrase in phrases:
        toks = [BOS] + tokenize(phrase)
        for i in range(1, len(toks)):
            word = toks[i]
            for n in range(0, ORDER):
                if i - n < 0:
                    break
                ctx = " ".join(toks[i - n:i])
                table[ctx][word] += weight
    return table


def _prune(table):
    out = {}
    for ctx, counter in table.items():
        total = sum(counter.values())
        if ctx and total < MIN_CONTEXT_COUNT:
            continue
        limit = None if ctx == "" else MAX_FOLLOWERS
        out[ctx] = dict(counter.most_common(limit))
    return out


class NextWordPredictor:
    def __init__(self):
        self._lock = threading.Lock()
        self.base: dict[str, dict[str, int]] = {}
        self.user: dict[str, Counter] = defaultdict(Counter)
        self.vocab: list[tuple[str, int]] = []   # unigram, sorted by frequency

    # ---------- building ----------

    def load(self, force_rebuild=False):
        src = trainer.EXAMPLES_PATH if os.path.exists(trainer.EXAMPLES_PATH) else trainer.MATRIX_PATH
        fresh = (os.path.exists(_CACHE_PATH) and os.path.exists(src)
                 and os.path.getmtime(_CACHE_PATH) >= os.path.getmtime(src))
        if fresh and not force_rebuild:
            with open(_CACHE_PATH) as f:
                self.base = json.load(f)
        else:
            phrases = (row[3] for row in trainer.load_rows() if row[2] not in EXCLUDED_STYLES)
            self.base = _prune(_count_ngrams(phrases))
            tmp = _CACHE_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.base, f, separators=(",", ":"))
            os.replace(tmp, _CACHE_PATH)
        self._load_user()
        self._rebuild_vocab()
        return self

    def _load_user(self):
        try:
            with open(_USER_PATH) as f:
                raw = json.load(f)
            self.user = defaultdict(Counter, {k: Counter(v) for k, v in raw.items()})
        except (OSError, ValueError):
            self.user = defaultdict(Counter)

    def _save_user(self):
        os.makedirs(os.path.dirname(_USER_PATH), exist_ok=True)
        tmp = _USER_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.user, f, separators=(",", ":"))
        os.replace(tmp, _USER_PATH)

    def _rebuild_vocab(self):
        uni = Counter(self.base.get("", {}))
        uni.update(self.user.get("", {}))
        uni.pop(BOS, None)
        for w in FILLERS:
            uni.pop(w, None)
        self.vocab = uni.most_common()

    def learn(self, text: str):
        """Teach the model a command the user actually ran."""
        if not tokenize(text):
            return
        with self._lock:
            for ctx, counter in _count_ngrams([text]).items():
                self.user[ctx].update(counter)
            self._save_user()
            self._rebuild_vocab()

    # ---------- predicting ----------

    def _distribution(self, ctx: str) -> dict[str, float]:
        """P(next word | ctx), blending dataset and user-history counts."""
        base = self.base.get(ctx, {})
        user = self.user.get(ctx, {})
        b_total, u_total = sum(base.values()), sum(user.values())
        lam = u_total / (u_total + USER_TRUST) if u_total else 0.0
        if not b_total:
            lam = 1.0 if u_total else 0.0
        dist: dict[str, float] = {}
        for w, c in base.items():
            dist[w] = (1 - lam) * c / b_total
        for w, c in user.items():
            dist[w] = dist.get(w, 0.0) + lam * c / u_total
        return dist

    def _score_next(self, context: list[str]) -> dict[str, float]:
        """Stupid-backoff scores for every candidate next word."""
        scores: dict[str, float] = {}
        penalty = 1.0
        for n in range(min(len(context), ORDER - 1), -1, -1):
            ctx = " ".join(context[len(context) - n:]) if n else ""
            for word, prob in self._distribution(ctx).items():
                if word == BOS or word in FILLERS:
                    continue
                s = penalty * prob
                if s > scores.get(word, 0.0):
                    scores[word] = s
            penalty *= BACKOFF
        return scores

    def predict(self, text: str, k: int = 3) -> dict:
        """Return {"mode": "next"|"complete", "prefix": str, "suggestions": [..]}."""
        mid_word = bool(text) and not text[-1].isspace()
        toks = tokenize(text)
        prefix = ""
        # Only a partial word if the last token actually ends the text
        # ("hello," ends in punctuation -> predict the next word instead).
        if mid_word and toks and text.lower().endswith(toks[-1]):
            prefix = toks.pop()
        context = [BOS] + toks

        with self._lock:
            scores = self._score_next(context)
            if prefix:
                ranked = [w for w, _ in sorted(scores.items(), key=lambda x: -x[1])
                          if w.startswith(prefix) and w != prefix]
                if len(ranked) < k:  # fall back to global vocabulary completions
                    seen = set(ranked)
                    for w, _ in self.vocab:
                        if w.startswith(prefix) and w != prefix and w not in seen:
                            ranked.append(w)
                            if len(ranked) >= k:
                                break
            else:
                ranked = [w for w, _ in sorted(scores.items(), key=lambda x: -x[1])]

        return {
            "mode": "complete" if prefix else "next",
            "prefix": prefix,
            "suggestions": ranked[:k],
        }


_INSTANCE: NextWordPredictor | None = None
_INSTANCE_LOCK = threading.Lock()


def get_predictor() -> NextWordPredictor:
    global _INSTANCE
    with _INSTANCE_LOCK:
        if _INSTANCE is None:
            _INSTANCE = NextWordPredictor().load()
        return _INSTANCE


if __name__ == "__main__":
    import sys
    import time

    t0 = time.time()
    p = NextWordPredictor().load(force_rebuild="--rebuild" in sys.argv)
    print(f"loaded {len(p.base):,} contexts in {time.time() - t0:.2f}s")
    for q in ["", "open ", "open yo", "set alarm ", "remind me to ", "send file report.pdf to ",
              "summarize my ", "kill ", "what is my ", "scan gmail for "]:
        print(f"{q!r:32} -> {p.predict(q)['suggestions']}")
