"""Summarize recent Gmail with local Ollama models.

The inbox is fetched over IMAP (gmail_client.fetch_recent_messages) and the
digest is summarized via the Ollama HTTP API — everything stays on-device;
no email content leaves the machine.

'summarize my gmail' uses DEFAULT_MODEL alone for a single, fast result.
summarize_parallel() is kept for callers that want a side-by-side
comparison across SUMMARY_MODELS.
"""

import concurrent.futures
import json
import re
import urllib.request

import tokenizer

SUMMARY_MODELS = ("deepseek-r1:latest", "gemma4:latest")
DEFAULT_MODEL = "gemma4:latest"

PROMPT = """You are an email assistant. Below are the user's most recent emails.
Write a brief summary:
- 3-6 bullet points covering who wrote, about what, grouped by topic
- a final "Needs action:" line listing anything that looks like it needs a reply
  or has a deadline (or "nothing urgent")
Keep it under 150 words. Do not invent details that are not in the emails.

EMAILS:
{digest}

SUMMARY:"""


def build_digest(messages, max_tokens=1500):
    """Cap by token budget, not raw characters — keeps the prompt sized to
    what the model actually pays for, and scales cleanly if message count
    or body length changes."""
    lines = []
    for i, m in enumerate(messages, 1):
        lines.append(f"{i}. From: {m['from']} | Date: {m['date']} | "
                     f"Subject: {m['subject']}\n   Body: {m['body'] or '(empty)'}")
    return tokenizer.truncate_to_tokens("\n".join(lines), max_tokens)


def _strip_think(text):
    """deepseek-r1 emits <think>...</think> reasoning — drop it."""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def _summarize_one(model, prompt, timeout=420):
    """Internal: summarize for one model. Returns (text, error)."""
    payload = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": False,
        "keep_alive": 0,
    }).encode()
    req = urllib.request.Request(
        "http://localhost:11434/api/generate",
        data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
        return None, f"{model} failed: {exc}"
    text = _strip_think((data.get("response") or "").strip())
    return (text, None) if text else (None, f"{model} returned no text.")


def summarize_parallel(messages, models=None, timeout=420):
    """Summarize with multiple models in parallel. Returns [(model, text, error), ...]."""
    if models is None:
        models = SUMMARY_MODELS
    prompt = PROMPT.format(digest=build_digest(messages))
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(models)) as ex:
        futures = {ex.submit(_summarize_one, m, prompt, timeout): m
                   for m in models}
        for future in concurrent.futures.as_completed(futures):
            model = futures[future]
            try:
                text, err = future.result()
                results.append((model, text, err))
            except Exception as exc:
                results.append((model, None, f"executor error: {exc}"))
    return results


def summarize(model, messages, timeout=420):
    """Return (summary_text, error). Runs fully locally via the Ollama API.

    keep_alive=0 unloads the model right after generating, so the next
    model has the machine's memory to itself.
    """
    prompt = PROMPT.format(digest=build_digest(messages))
    payload = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": False,
        "keep_alive": 0,
    }).encode()
    req = urllib.request.Request(
        "http://localhost:11434/api/generate",
        data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
        return None, f"{model} failed: {exc}"
    text = _strip_think((data.get("response") or "").strip())
    return (text, None) if text else (None, f"{model} returned no text.")
