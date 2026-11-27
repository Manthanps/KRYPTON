"""Log of raw text that handle_text_command couldn't resolve in
non-interactive mode (confirm_llm=False -- the voice daemon and the MCP
server's run_commands tool), for growing krypton_prompt_examples_matrix.xlsx
over time. The interactive REPL doesn't need this: it already asks the
human what an unresolved command means (_ask_user_to_teach) and learns
it immediately, a strictly better outcome for that caller.

JSON-lines, same file-based persistence style as command_memory.py, but
append-only -- there's no "resolve" step here, just a growing record for
later review/import into prompt_examples_trainer.py's dataset.
"""

import json
import os
import time

import debug_agent

_DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "unmatched_commands.log")
_path = _DEFAULT_PATH


def set_path(path):
    """Override the storage path (used by tests)."""
    global _path
    _path = path


def log_miss(raw_text):
    text = (raw_text or "").strip()
    if not text:
        return
    entry = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "text": text}
    try:
        with open(_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as exc:
        debug_agent.log_error("unmatched-commands-log", exc, command=text)


def read_all():
    if not os.path.exists(_path):
        return []
    entries = []
    with open(_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries
