"""Lightweight token estimator for local-LLM prompt budgeting.

No exact tokenizer is bundled — that would mean shipping a vocab file per
Ollama model and still not matching it exactly. This regex-based estimate
(word/punctuation runs, close to how subword tokenizers segment English
text) is accurate enough for sizing prompts and logging usage. Treat it as
an estimate, not an exact count.
"""

import re

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def count_tokens(text):
    if not text:
        return 0
    return len(_TOKEN_RE.findall(text))


def truncate_to_tokens(text, max_tokens):
    """Cut text down to at most max_tokens tokens, preserving the prefix."""
    if max_tokens <= 0 or not text:
        return ""
    matches = list(_TOKEN_RE.finditer(text))
    if len(matches) <= max_tokens:
        return text
    return text[:matches[max_tokens - 1].end()]
