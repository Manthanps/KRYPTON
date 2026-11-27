import json
import os
import re
import subprocess
import urllib.request

# Kill switch: Krypton's LLM connections are inactive unless
# KRYPTON_LLM_ENABLED=1 is set. While off, nothing here contacts Ollama
# (no `ollama list`, no HTTP calls) and every caller gets the same
# "llm_unavailable" result it already handles when Ollama is down.
LLM_ENABLED = os.environ.get("KRYPTON_LLM_ENABLED", "0") == "1"


ALLOWED_ACTIONS = {
    "system-info", "cpu-info", "memory-info", "disk-info", "network-info",
    "devices", "external-storage", "connections",
    "process-list", "app-list", "process-start", "process-kill",
    "fs-list", "fs-mkdir", "fs-rm", "fs-mv", "fs-cp",
    "create-file", "edit-file", "find-file",
    "secure-write", "secure-read", "secure-encrypt", "secure-decrypt",
    "open-app", "close-app", "open-website", "search-web", "youtube-play",
    "install-app", "uninstall-app", "workflow",
    "share-file", "send-mail", "gmail-message", "gmail-summary",
    "gmail-download", "gmail-connections-list", "gmail-connections-revoke",
    "drive-login", "drive-download",
    "whatsapp-message",
    "timer-set", "timer-list", "timer-cancel", "alarm-set",
    "stopwatch-start", "stopwatch-stop", "stopwatch-lap",
    "stopwatch-reset", "stopwatch-status",
    "trackpad-speed", "keyboard-speed", "input-status",
    "parental-on", "parental-off", "parental-off-timed", "parental-status",
    "background", "jobs",
    "rag-ingest", "rag-ask", "rag-stats",
    "workflow-status", "workflow-list", "workflow-run",
    "audit-report", "audit-history", "audit-last-report",
    "help", "exit",
}


SYSTEM_PROMPT = (
    "You are a command router for a local OS assistant called KRYPTON. The "
    "user's text may contain typos, shorthand, or unusual phrasing — infer "
    "their intent anyway; never reject a request just because it's misspelled. "
    "Return ONLY JSON with keys: action, params — no prose, no markdown fences.\n"
    "Allowed actions and their params:\n"
    "system-info/cpu-info/memory-info/disk-info/network-info/devices/"
    "external-storage/connections/process-list/app-list/jobs/rag-stats/"
    "audit-history/audit-last-report/help/exit: {} (no params)\n"
    "process-start: {\"cmd\":[...]}  process-kill: {\"pid\":123}\n"
    "fs-list/fs-mkdir/fs-rm: {\"path\":\"...\"}\n"
    "fs-mv/fs-cp: {\"src\":\"...\",\"dst\":\"...\"}\n"
    "create-file/find-file: {\"name\":\"...\"} or {\"query\":\"...\"}\n"
    "edit-file: {\"path\":\"...\",\"content\":\"...\"}\n"
    "secure-write: {\"path\":\"...\",\"content\":\"...\"}\n"
    "secure-read/secure-encrypt/secure-decrypt: {\"path\":\"...\"}\n"
    "open-app/close-app/install-app/uninstall-app: {\"app\":\"...\"}\n"
    "open-website: {\"site\":\"...\"}  search-web: {\"query\":\"...\"}\n"
    "youtube-play: {\"query\":\"...\"}  workflow: {\"name\":\"...\"}\n"
    "share-file: {\"path\":\"...\",\"channel\":\"gmail|drive|whatsapp\",\"to\":\"...\"}\n"
    "send-mail: {\"to\":\"...\"}\n"
    "gmail-message: {\"to\":\"...\",\"message\":\"...\"}\n"
    "gmail-summary: {\"limit\":10}\n"
    "gmail-download/gmail-connections-list/drive-login: {} (no params)\n"
    "gmail-connections-revoke: {\"serials\":\"1,3,5\"}\n"
    "drive-download: {\"name\":\"...\"}\n"
    "whatsapp-message: {\"chat\":\"...\",\"message\":\"...\"}\n"
    "timer-set: {\"minutes\":5}  alarm-set: {\"time\":\"7:30 am\"}\n"
    "timer-cancel: {\"id\":1}\n"
    "stopwatch-start/stopwatch-stop/stopwatch-lap/stopwatch-reset/"
    "stopwatch-status: {} (no params)\n"
    "trackpad-speed: {\"level\":\"0-10|slow|normal|fast|up|down\"}\n"
    "keyboard-speed: {\"level\":\"slowest|slow|normal|fast|up|down\"}\n"
    "input-status: {} (no params)\n"
    "parental-on/parental-off/parental-status: {} (no params)\n"
    "parental-off-timed (use this whenever the user gives a duration, e.g. "
    "\"off for 5 min\", \"disable for an hour\" — never use parental-off "
    "and drop the duration): {\"duration\":\"5 min\"}\n"
    "background: {\"command\":\"...\"}\n"
    "rag-ingest: {\"url\":\"...\"}  rag-ask: {\"question\":\"...\"}\n"
    "workflow-status/workflow-list: {} (no params)\n"
    "workflow-run: {\"id\":\"...\"}\n"
    "audit-report: {}\n"
    "If nothing above genuinely fits, use {\"action\":\"help\",\"params\":{}}.\n"
    "Examples (real user phrasing -> the JSON you should return for it; the "
    "wording varies a lot -- match the intent, not these exact words):\n"
    + "\n".join(
        f'User: {user}\nJSON: {{"action":"{action}","params":{params}}}'
        for user, action, params in (
            ("open chatgpt", "open-website", '{"site":"chatgpt"}'),
            ("move a.txt to b.txt", "fs-mv", '{"src":"a.txt","dst":"b.txt"}'),
            ("kill process 123", "process-kill", '{"pid":"123"}'),
            ("set a timer for 5 minutes", "timer-set", '{"minutes":5}'),
            ("pause secure mode for 30 minutes", "parental-off-timed", '{"duration":"30 minutes"}'),
            ("so, turn secure mode off?", "parental-off", "{}"),
            ("Send a gmail to admin@cvv.edu.in saying the deadline is extended now.",
             "gmail-message", '{"to":"admin@cvv.edu.in","message":"the deadline is extended now"}'),
            ("hmm, send an email to hr@mynat.com maybe?", "send-mail", '{"to":"hr@mynat.com"}'),
            ("can u send photo.png via WhatsApp", "share-file",
             '{"path":"photo.png","channel":"whatsapp","to":""}'),
            ("run disk usage in the background, k?", "background", '{"command":"disk usage"}'),
            ("alright uninstall Slack then", "uninstall-app", '{"app":"Slack"}'),
            ("hey can you close Spotify", "close-app", '{"app":"Spotify"}'),
            ("start playing Kun Faya Kun on YouTube, if you don't mind",
             "youtube-play", '{"query":"Kun Faya Kun"}'),
            ("so, ask the RAG system: What's the capital of France??", "rag-ask",
             '{"question":"What\'s the capital of France?"}'),
            ("pull invoice.pdf from Drive for a sec", "drive-download", '{"name":"invoice.pdf"}'),
            ("decrypt invoice.pdf pl0x", "secure-decrypt", '{"path":"invoice.pdf"}'),
        )
    )
)


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b[()][A-Za-z0-9]")
_STRAY_CONTROL = re.compile(r"[\x00-\x1f]")


def _extract_json(text):
    """Parse the model's JSON out of its raw text output.

    `ollama run`'s CLI does incremental token-correction rendering (cursor-
    left + clear-line + reprint) that isn't confined to stderr -- it can
    land raw ANSI control bytes (ESC, CSI sequences) inside the captured
    stdout, including mid-string in the JSON itself, sometimes leaving a
    bare newline behind once the escape sequence around it is removed.
    Both are illegal inside a JSON string per spec, so they're stripped
    (control bytes replaced with a space, to avoid gluing two words
    together) before parsing; otherwise a perfectly correct answer fails
    to parse over a stray control byte.

    Local models also occasionally emit a garbled/duplicated response --
    e.g. the JSON object cut off mid-string and immediately restarted,
    which happens under the same CLI streaming for smaller models. A
    naive first-'{'-to-last-'}' slice can't parse that (the duplication
    breaks the outer object), so this tries every '{' position in turn
    and returns the first one that parses as a complete JSON object --
    which recovers the real answer from a corrupted repeat instead of
    failing the whole command.
    """
    text = _STRAY_CONTROL.sub(" ", _ANSI_ESCAPE.sub("", text))
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = text.find("{", idx + 1)
    return None


DEFAULT_MODEL = "qwen2.5:7b"
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "llm_config.json")


def _load_model():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                model = data.get("model")
                if model:
                    return model
        except (OSError, json.JSONDecodeError):
            pass
    return DEFAULT_MODEL


_INSTALLED_CACHE = None
_SIZE_CACHE = {}

# Reasoning models emit a long <think> preamble before any JSON: measured
# on this machine, deepseek-r1 took 45-70s per routing call and still ran
# out of num_predict before producing an answer every time. They're kept
# out of command routing entirely (generate() can still be pointed at one).
REASONING_MODELS = ("deepseek-r1",)

# How long Ollama keeps the model resident after a call. Its 5-minute
# default meant the first command after a short break paid a cold load.
KEEP_ALIVE = "30m"

# For command routing prefer models that follow JSON instructions cleanly;
# deepseek-r1 last because its <think> preamble pollutes JSON extraction.
PREFERRED_FALLBACKS = ("gemma", "qwen", "phi", "llama", "deepseek")


def _parse_size_gb(cols):
    """`ollama list`'s SIZE column, e.g. ["3.3", "GB"] -> 3.3. None if
    it can't be read."""
    try:
        value, unit = float(cols[0]), cols[1].upper()
    except (IndexError, ValueError):
        return None
    scale = {"KB": 1e-6, "MB": 1e-3, "GB": 1.0, "TB": 1e3}.get(unit)
    return value * scale if scale else None


def _installed_models(refresh=False):
    global _INSTALLED_CACHE
    if not LLM_ENABLED:
        return []
    if _INSTALLED_CACHE is None or refresh:
        try:
            out = subprocess.check_output(["ollama", "list"], text=True, timeout=10)
            _INSTALLED_CACHE = []
            for line in out.splitlines()[1:]:
                cols = line.split()
                if not cols:
                    continue
                _INSTALLED_CACHE.append(cols[0])
                _SIZE_CACHE[cols[0]] = _parse_size_gb(cols[2:4])
        except Exception:
            _INSTALLED_CACHE = []
    return _INSTALLED_CACHE


def _resolve_installed(model):
    """Map the requested model to one that is already installed.

    `ollama run` auto-downloads missing models (gigabytes, on every unknown
    prompt) — so if nothing installed matches, return None instead of letting
    a pull start."""
    installed = _installed_models()
    if not installed:
        return None
    if model in installed:
        return model
    base = model.split(":")[0].lower()
    for m in installed:
        if m.split(":")[0].lower() == base:
            return m
    for pref in PREFERRED_FALLBACKS:
        for m in installed:
            if m.lower().startswith(pref):
                return m
    return installed[0]


def _generate(model, prompt, timeout=90):
    """One completion via Ollama's local HTTP API -- not the `ollama run`
    CLI. The CLI is built for interactive terminal display: as tokens
    stream in, it rewrites already-printed words in place to keep lines
    wrapped correctly, and those in-place rewrites land in captured
    stdout as literal duplicated word fragments, corrupting the JSON no
    amount of post-hoc cleanup can reliably undo (see main._ollama_run,
    which moved session-summary generation off the CLI for the same
    reason). The HTTP API instead returns the model's plain final text
    in one JSON payload. Returns (text, error).

    timeout=90, not the old code's 30: measured live on this machine, a
    single ~9GB model cold-loading (not yet resident in Ollama) took 38s
    on its own, and two such models loading concurrently contend for
    RAM/disk I/O badly enough that even an already-warm model missed a
    30s deadline (see llm_parse_multi). Once a model is warm, real calls
    finish in a few seconds, so this only bites on the first call after
    a model's been idle.

    options.num_predict caps generation at a couple hundred tokens: every
    caller of this function wants one short JSON object back (a routing
    decision or a deadline extraction), never prose, so there's no reason
    to let a model that starts rambling/repeating run all the way to its
    own stop condition -- that's dead time added to every slow call for
    no benefit. temperature=0 makes routing deterministic and, in
    practice, less prone to that rambling in the first place."""
    if not LLM_ENABLED:
        return None, "LLM disabled (set KRYPTON_LLM_ENABLED=1 to enable)"
    payload = json.dumps({
        "model": model, "prompt": prompt, "stream": False,
        "options": {"num_predict": 300, "temperature": 0},
        "keep_alive": KEEP_ALIVE,
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://localhost:11434/api/generate", data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
        return None, f"{model} failed: {exc}"
    text = (data.get("response") or "").strip()
    return (text, None) if text else (None, f"{model} returned no text.")


def _parse_with_model(user_text, model):
    text, err = _generate(model, f"{SYSTEM_PROMPT}\nUser: {user_text}\nJSON:")
    if err:
        return {"action": "help", "params": {"error": "llm_unavailable"}}

    data = _extract_json(text)
    if not data:
        return {"action": "help", "params": {"error": "llm_bad_output"}}

    action = data.get("action")
    params = data.get("params", {})
    if action not in ALLOWED_ACTIONS:
        return {"action": "help", "params": {"error": "llm_unknown_action"}}
    if not isinstance(params, dict):
        params = {}
    return {"action": action, "params": params}


def llm_parse(user_text, model=None):
    """Route one command through a single local model."""
    model = _resolve_installed(model or _load_model())
    if model is None:
        return {"action": "help", "params": {"error": "llm_unavailable"}}
    return _parse_with_model(user_text, model)


def resolve_model():
    """Public accessor for an installed local model, or None if none is
    available -- for callers (e.g. the Gmail deadline scanner) that need
    one completion rather than full command routing."""
    return _resolve_installed(_load_model())


def generate(prompt, model=None, timeout=90):
    """One-off completion via the local model for a caller-supplied
    prompt, as opposed to llm_parse's fixed command-routing prompt."""
    model = model or resolve_model()
    if model is None:
        return None, "no local model available"
    return _generate(model, prompt, timeout=timeout)


def extract_json(text):
    """Public accessor for _extract_json, for callers parsing their own
    JSON-producing prompt's output (see generate())."""
    return _extract_json(text)


def _ensemble_models(max_models):
    """Pick up to `max_models` distinct-base installed models for command
    routing, fastest first, so the work is spread across the installed
    models in tiers: the smallest model answers almost every command and
    a bigger one is only woken when the small one's answer is unusable.

    Speed is ranked by on-disk size (prefill time, the dominant cost of a
    routing call, scales with parameter count). Measured on this machine
    with the same ~1,250-token routing prompt: gemma3:4b answered in
    under a second warm, phi4 in 4-9s, gemma4 in 12-18s. Models whose
    size isn't known keep PREFERRED_FALLBACKS order. Reasoning models
    (REASONING_MODELS) are skipped entirely."""
    installed = [m for m in _installed_models()
                 if not m.lower().startswith(REASONING_MODELS)]

    def pref_rank(m):
        base = m.split(":")[0].lower()
        return next((i for i, p in enumerate(PREFERRED_FALLBACKS)
                     if base.startswith(p)), len(PREFERRED_FALLBACKS))

    def key(m):
        size = _SIZE_CACHE.get(m)
        return (size is None, size or 0, pref_rank(m))

    seen_bases = set()
    ordered = []
    for m in sorted(installed, key=key):
        base = m.split(":")[0].lower()
        if base not in seen_bases:
            seen_bases.add(base)
            ordered.append(m)
    return ordered[:max_models]


def llm_parse_multi(user_text, models=None, max_models=2):
    """Route one command through the local LLM, escalating to a second
    installed model -- sequentially, not concurrently -- only if the
    first one's answer comes back missing/invalid/erroring.

    This was originally written to run models[0] and models[1] in
    parallel via a thread pool and majority-vote the result. Measured
    live against this machine's real Ollama daemon, that made things
    worse, not better: two ~9GB local models loading at once contend
    for RAM/disk I/O badly enough that even a 90s-per-call budget wasn't
    enough for EITHER to finish, including one that had just answered a
    prior call in 2.6s on its own -- the concurrent load evidently makes
    Ollama serialize the heavy work rather than truly parallelize it. So
    this tries one model first (the common case: it just works, same
    latency as plain llm_parse) and only pays for a second model when
    the first one's result looks unreliable, which still catches a
    single model's misfire on a typo/unusual phrasing -- the original
    goal -- without taxing every command with contention that measured
    slower than not bothering at all. Re-measured 2026-10-09 with three
    models (gemma3:4b + phi4 + gemma4) at once: ~48s per command, then
    the Ollama server crashed and the Mac went 6GB into swap.
    """
    if models is None:
        models = _ensemble_models(max_models)
    if not models:
        return {"action": "help", "params": {"error": "llm_unavailable"}}

    first = _parse_with_model(user_text, models[0])
    if not first.get("params", {}).get("error"):
        return first

    for model in models[1:]:
        result = _parse_with_model(user_text, model)
        if not result.get("params", {}).get("error"):
            return result

    return first
