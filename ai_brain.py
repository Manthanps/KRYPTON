"""KRYPTON's secondary prompt understander (the "AI brain").

Checks command_memory (the "prompt saver" — commands the user has taught
by answering "what does this mean?") before falling back to its own
built-in heuristics. A taught alias always wins.

Also maintains AI_BRAIN.md, a human-readable summary of everything
learned so far. Regenerating it means reading the whole learned-commands
store and rewriting a file — cheap, but there's no reason to do it after
every single taught command. It's gated to a weekly cadence instead:
call regenerate() at startup (a no-op unless a week has passed since the
last write) or pass force=True for an on-demand refresh ('update ai
brain').
"""

import os
import re
from datetime import datetime, timedelta

import command_memory

BRAIN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "AI_BRAIN.md")
REFRESH_INTERVAL = timedelta(days=7)
_DATE_RE = re.compile(r"<!-- last-updated: (\d{4}-\d{2}-\d{2}T[\d:.]+) -->")


def understand_prompt(prompt):
    # A taught alias always wins over the built-in heuristics below —
    # it's exact, free, and reflects what the user actually meant.
    taught = command_memory.resolve(prompt)
    if taught:
        return "learned", taught

    prompt = prompt.lower().strip()

    # RAG knowledge base (rag_system/)
    if prompt.startswith("rag ingest ") or prompt.startswith("learn website "):
        return "rag_ingest", prompt.split(" ", 2)[-1].strip()

    if prompt.startswith("rag ask "):
        return "rag_ask", prompt.replace("rag ask ", "", 1).strip()

    if prompt.startswith("ask docs "):
        return "rag_ask", prompt.replace("ask docs ", "", 1).strip()

    if prompt in ("rag stats", "rag status"):
        return "rag_stats", ""

    # Folder
    if "create folder" in prompt:
        return "create_folder", prompt.split("folder")[-1].strip()

    if "delete folder" in prompt:
        return "delete_folder", prompt.split("folder")[-1].strip()

    # File
    if "create file" in prompt:
        return "create_file", prompt.split("file")[-1].strip()

    if "delete file" in prompt or "delete " in prompt:
        return "delete_file", prompt.split("delete")[-1].strip()

    # Copy & Move
    if "copy" in prompt and "to" in prompt:
        parts = prompt.split("copy")[-1].split("to")
        return "copy", (parts[0].strip(), parts[1].strip())

    if "move" in prompt and "to" in prompt:
        parts = prompt.split("move")[-1].split("to")
        return "move", (parts[0].strip(), parts[1].strip())

    # Zip & Extract
    if "zip" in prompt:
        return "zip", prompt.split("zip")[-1].strip()

    if "extract" in prompt:
        return "extract", prompt.split("extract")[-1].strip()

    # Website
    if prompt.startswith("open "):
        return "open_website", prompt.replace("open", "").strip()

    return "chat", prompt


def _last_updated():
    if not os.path.exists(BRAIN_PATH):
        return None
    try:
        with open(BRAIN_PATH, "r", encoding="utf-8") as f:
            head = f.read(200)
    except OSError:
        return None
    m = _DATE_RE.search(head)
    return datetime.fromisoformat(m.group(1)) if m else None


def needs_update():
    last = _last_updated()
    return last is None or (datetime.now() - last) >= REFRESH_INTERVAL


def _build_content():
    aliases = command_memory.list_all()
    lines = [
        "# KRYPTON AI Brain",
        "",
        f"<!-- last-updated: {datetime.now().isoformat()} -->",
        "",
        "Auto-generated on a weekly cadence — not meant to be hand-edited.",
        "Regenerating this costs no LLM tokens (it's a direct dump of the",
        "learned-commands store); the weekly gate just keeps disk writes",
        "infrequent rather than firing after every taught command.",
        "",
        "## Learned commands",
        "",
    ]
    if aliases:
        for raw, canonical in sorted(aliases.items()):
            lines.append(f"- `{raw}` means `{canonical}`")
    else:
        lines.append("_None taught yet. When KRYPTON doesn't recognize a "
                     "command it asks what it means, and the answer ends "
                     "up here — see 'list learned commands'._")
    lines.append("")
    return "\n".join(lines) + "\n"


def regenerate(force=False):
    """Rewrite AI_BRAIN.md. Returns True if it wrote, False if skipped
    (not due yet and not forced)."""
    if not force and not needs_update():
        return False
    try:
        with open(BRAIN_PATH, "w", encoding="utf-8") as f:
            f.write(_build_content())
    except OSError:
        return False
    return True


def status():
    last = _last_updated()
    if last is None:
        return "AI brain has never been generated."
    due = last + REFRESH_INTERVAL
    if datetime.now() >= due:
        return f"Last updated {last.date()} — due for a refresh."
    return f"Last updated {last.date()} — next refresh due {due.date()}."
