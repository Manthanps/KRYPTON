"""Trains/evaluates KRYPTON's rule-based intent parser against
krypton_prompt_examples_matrix.xlsx -- a paraphrase matrix of example
commands x 24 phrasing styles (typos, slang, mixed language, indirect
requests, negation, ...), each tagged with the canonical KRYPTON command it
should resolve to.

"krypton examples.xlsx" (with a space) is the file a person actually edits
-- it's the one referenced from the KRYPTON help text and the one new
commands' examples get added to. The matrix file above is a read-only
mirror of it: load_rows() calls _sync_matrix_from_examples() first, which
copies "krypton examples.xlsx" over the matrix file whenever the former is
newer (or the matrix file is missing entirely). So editing/growing
"krypton examples.xlsx" is enough -- the next evaluate()/seed_command_memory()
run picks up the change automatically, no manual re-sync step.

Two things live here:

  - `evaluate()`: runs every example phrase through intent_rules._parse_intent
    and reports, per command and per phrasing style, whether it routed to the
    expected intent. This is the ground truth for closing gaps in
    _parse_intent -- run it before/after a rule change to see the effect.

  - `seed_command_memory()`: for phrases _parse_intent still can't resolve,
    bulk-teaches command_memory (the store ai_brain/main.py check first, for
    free instant resolution without an LLM call) with the correct
    intent/payload -- but ONLY for phrasing styles where the expected intent
    is unambiguous from the text alone. Compound/conditional/referential
    styles (multi-action, conditional, follow-up, incomplete) are excluded:
    memorizing "if I'm not around, kill excel.exe" as an unconditional
    process-kill alias would make KRYPTON execute it immediately instead of
    conditionally, which is worse than leaving it unresolved.

Run directly for a report:  python3 prompt_examples_trainer.py
"""

import os
import re
import shutil
from collections import defaultdict

import openpyxl

import command_memory
from intent_rules import _parse_intent

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES_PATH = os.path.join(_REPO_ROOT, "krypton examples.xlsx")
MATRIX_PATH = os.path.join(_REPO_ROOT, "krypton_prompt_examples_matrix.xlsx")


def _sync_matrix_from_examples(examples_path=EXAMPLES_PATH, matrix_path=MATRIX_PATH):
    """Keep matrix_path a mirror of examples_path: copy over it whenever
    examples_path is newer (new commands added, existing ones edited) or
    matrix_path doesn't exist yet. examples_path missing is a no-op --
    nothing to sync from, and evaluate()/load_rows() will surface that
    clearly on their own when they try to open matrix_path."""
    if not os.path.exists(examples_path):
        return False
    if (not os.path.exists(matrix_path)
            or os.path.getmtime(examples_path) > os.path.getmtime(matrix_path)):
        shutil.copy2(examples_path, matrix_path)
        return True
    return False

STYLE_COLUMNS = [
    "general", "short", "long", "natural", "technical", "negation",
    "question", "imperative", "polite", "conversational", "indirect",
    "context-based", "multi-action", "conditional", "urgent", "ambiguous",
    "follow-up", "error-oriented", "voice-style", "incomplete",
    "spelling variation", "slang", "mixed language", "repeated command",
]

# Styles where the *literal text* doesn't unambiguously carry the intent
# (references context, is a partial sentence, or bundles >1 command) -- safe
# to evaluate, unsafe to memorize as a fixed alias.
CONTEXT_DEPENDENT_STYLES = {"multi-action", "conditional", "follow-up", "incomplete"}

# Commands whose real handler lives outside intent_rules._parse_intent
# entirely (main.py REPL-level prefix checks for "voice"/"continuous", and
# an open-ended file-verb wildcard) -- graded and reported separately so they
# don't distort the _parse_intent accuracy number.
OUT_OF_SCOPE_COMMANDS = {
    "Continuous <secs>; <cmd1>; <cmd2>",
    "Voice | voice loop",
    "File <command>",
}

# Command label -> canonical intent, for the 40 commands with one unambiguous
# outcome regardless of phrasing.
COMMAND_TO_INTENT = {
    "Ai brain status": "brain-status",
    "Audit history": "audit-history",
    "Audit report": "audit-report",
    "CPU info": "cpu-info",
    "Connections": "connections",
    "Create file <n>": "create-file",
    "Devices": "devices",
    "Disk usage": "disk-info",
    "Download <n> from drive": "drive-download",
    "Download from gmail": "gmail-download",
    "Drive login": "drive-login",
    "Forget command <text>": "alias-forget",
    "Kill process <..>": "process-kill",
    "List connected websites": "gmail-connections-list",
    "List files <path>": "fs-list",
    "List learned commands": "alias-list",
    "Network info": "network-info",
    "Open youtube and play <song>": "youtube-play",
    "Previous audit report": "audit-last-report",
    "Process List": "process-list",
    "Ram": "memory-info",
    "Remove connections 1, 3, 5": "gmail-connections-revoke",
    "Secure mode off for 5 min": "parental-off-timed",
    "Send file <n> [to <email>]": "share-file",
    "Send file <n> to <email>": "share-file",
    "Send mail [to <email>]": "send-mail",
    "Serach <query>": "search-web",
    "Set alarm 7:30 am": "alarm-set",
    "Set timer 5 minutes": "timer-set",
    "Share <file> via <gmail|drive|whatsapp>": "share-file",
    "Summarize my gmail": "gmail-summary",
    "System info": "system-info",
    "Update ai brain": "brain-update",
    "Upload <file> to drive": "share-file",
    "gmail <address>; <message>": "gmail-message",
    "rag stats": "rag-stats",
    "Remind me to call mom at 5 pm": "todo-add",
    "Remind me to call mom in 20 minutes": "todo-add",
    "Add todo buy milk": "todo-add",
    "Set reminders to 48, 24, 2 hours": "todo-set-reminders",
    "Todo reminder settings": "todo-reminder-settings",
    "Scan gmail for todos": "todo-gmail-scan",
}

# Commands where the expected intent depends on which sub-variant the
# phrase actually names -- resolved by keyword-sniffing the phrase text.
_OPEN_WORD = re.compile(r"\bopen\b")
_CLOSE_WORD = re.compile(r"\bclos(?:e|ing)\b|\bquit\b|\bexit\b")


def _open_or_close(phrase):
    p = phrase.lower()
    if _CLOSE_WORD.search(p) and not _OPEN_WORD.search(p):
        return "close-app"
    return frozenset({"open-app", "open-website"})


def _multi_variant_expected(command, phrase):
    p = phrase.lower()
    if command == "Background <command> | jobs":
        return "jobs" if "jobs" in p else "background"
    if command == "Install <app> | uninstall <app>":
        return "uninstall-app" if "uninstall" in p else "install-app"
    if command == "List timers | cancel timer <n>":
        return "timer-cancel" if "cancel" in p else "timer-list"
    if command == "List todos | complete todo <n> | remove todo <n>":
        if re.search(r"\b(?:complete|mark|finish|check off)\b", p):
            return "todo-complete"
        if re.search(r"\b(?:remove|delete|cancel|drop)\b", p):
            return "todo-remove"
        return "todo-list"
    if command == "Open <app or website> | close app <n>":
        return _open_or_close(phrase)
    if command == "Secure mode on / off / status":
        if "status" in p:
            return "parental-status"
        if re.search(r"\bon\b", p):
            return "parental-on"
        return "parental-off"
    if command == "Start/stop/lap/reset stopwatch":
        if "lap" in p:
            return "stopwatch-lap"
        if "reset" in p:
            return "stopwatch-reset"
        if re.search(r"\bstop\b", p):
            return "stopwatch-stop"
        return "stopwatch-start"
    if command == "Secure write/read/encrypt/decrypt/<file>":
        if "decrypt" in p:
            return "secure-decrypt"
        if "encrypt" in p:
            return "secure-encrypt"
        if "read" in p:
            return "secure-read"
        return "secure-write"
    if command == "rag ingest <url> | rag ask <question>":
        return "rag-ask" if ("ask" in p or "rag system" in p) else "rag-ingest"
    return None


def expected_intent(command, phrase):
    """Return the intent name (or a frozenset of acceptable names) this
    phrase should route to, or None for '(Unknown command)' rows and the
    out-of-scope commands (graded separately)."""
    if command == "(Unknown command)":
        return "unknown"
    if command in OUT_OF_SCOPE_COMMANDS:
        return None
    multi = _multi_variant_expected(command, phrase)
    if multi is not None:
        return multi
    return COMMAND_TO_INTENT.get(command)


def _matches(got_intent, expected):
    if isinstance(expected, frozenset):
        return got_intent in expected
    return got_intent == expected


_ROWS_CACHE = None


def load_rows(path=MATRIX_PATH):
    """Yield (command, example_num, style, phrase) for every cell in the
    matrix. Cached in-process since the sheet has ~125K cells and doesn't
    change during a run.

    Syncs from EXAMPLES_PATH first (see _sync_matrix_from_examples) so a
    command added to "krypton examples.xlsx" since the last run is picked
    up without a manual re-sync step."""
    global _ROWS_CACHE
    if _ROWS_CACHE is not None:
        for row in _ROWS_CACHE:
            yield row
        return
    if path == MATRIX_PATH:
        _sync_matrix_from_examples()
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb["Sheet1"]
    rows = ws.iter_rows(min_row=2, values_only=True)
    cache = []
    for row in rows:
        command, example_num = row[0], row[1]
        if not command:
            continue
        for style, phrase in zip(STYLE_COLUMNS, row[2:]):
            if not phrase:
                continue
            cache.append((command, example_num, style, phrase))
    _ROWS_CACHE = cache
    for row in cache:
        yield row


_AMBIGUOUS_PHRASES_CACHE = None


def _cross_command_ambiguous_phrases(path=MATRIX_PATH):
    """Normalized phrases that appear verbatim under more than one distinct
    Command anywhere in the matrix (~1% of unique phrases -- generic filler
    like "Can you check that thing again?" reused across dozens of
    commands' "ambiguous" columns rather than describing any one of them).
    A fixed command_memory alias for these would arbitrarily point at
    whichever command's failure happened to be processed last, so they're
    excluded from seeding regardless of which style column they came from.
    """
    global _AMBIGUOUS_PHRASES_CACHE
    if _AMBIGUOUS_PHRASES_CACHE is not None:
        return _AMBIGUOUS_PHRASES_CACHE
    phrase_to_commands = defaultdict(set)
    for command, _example, _style, phrase in load_rows(path):
        phrase_to_commands[phrase.strip().lower()].add(command)
    _AMBIGUOUS_PHRASES_CACHE = {p for p, cmds in phrase_to_commands.items() if len(cmds) > 1}
    return _AMBIGUOUS_PHRASES_CACHE


def evaluate(path=MATRIX_PATH):
    """Run every example phrase through _parse_intent and score it against
    the expected intent. Returns a report dict; see __main__ for the shape
    printed to the terminal."""
    total = 0
    passed = 0
    out_of_scope_total = 0
    unknown_command_total = 0
    unknown_command_passed = 0
    by_command = defaultdict(lambda: {"total": 0, "passed": 0})
    by_style = defaultdict(lambda: {"total": 0, "passed": 0})
    failures = []

    for command, example_num, style, phrase in load_rows(path):
        expected = expected_intent(command, phrase)
        if expected is None:
            out_of_scope_total += 1
            continue

        got_intent, got_payload = _parse_intent(phrase)
        ok = _matches(got_intent, expected)

        if command == "(Unknown command)":
            unknown_command_total += 1
            if ok:
                unknown_command_passed += 1
            continue

        total += 1
        by_command[command]["total"] += 1
        by_style[style]["total"] += 1
        if ok:
            passed += 1
            by_command[command]["passed"] += 1
            by_style[style]["passed"] += 1
        else:
            failures.append({
                "command": command, "example": example_num, "style": style,
                "phrase": phrase, "expected": expected, "got": got_intent,
                "payload": got_payload,
            })

    return {
        "total": total,
        "passed": passed,
        "pass_rate": passed / total if total else 0.0,
        "out_of_scope_total": out_of_scope_total,
        "unknown_command_total": unknown_command_total,
        "unknown_command_passed": unknown_command_passed,
        "unknown_command_false_positive_rate": (
            1 - unknown_command_passed / unknown_command_total
            if unknown_command_total else 0.0
        ),
        "by_command": dict(by_command),
        "by_style": dict(by_style),
        "failures": failures,
    }


# Intents whose payload is fixed (or fully derivable from the phrase alone,
# for audit-report's "prompt") regardless of how the request is phrased --
# safe to bulk-teach for a *failing* phrase because the payload doesn't
# depend on _parse_intent having correctly parsed anything out of it.
# Deliberately excludes every parameterized intent (create-file, share-file,
# process-kill, timer-set, ...): for those, a failure means _parse_intent's
# own extraction is exactly what's broken, so its leftover payload for that
# phrase is untrustworthy (often empty) -- teaching it would silently wire
# up e.g. a gmail-message with no recipient or message. Those stay
# unresolved by command_memory and fall through to the LLM at runtime,
# which is worse than instant but far better than wrong.
PARAMETERLESS_PAYLOAD = {
    "brain-status": {}, "brain-update": {}, "audit-history": {},
    "audit-last-report": {}, "cpu-info": {}, "memory-info": {},
    "disk-info": {}, "network-info": {}, "devices": {}, "connections": {},
    "process-list": {}, "gmail-download": {}, "gmail-connections-list": {},
    "gmail-summary": {"limit": 10}, "drive-login": {}, "alias-list": {},
    "rag-stats": {}, "timer-list": {}, "stopwatch-start": {},
    "stopwatch-stop": {}, "stopwatch-lap": {}, "stopwatch-reset": {},
    "parental-on": {}, "parental-off": {}, "parental-status": {},
    "system-info": {}, "jobs": {},
    "todo-list": {}, "todo-reminder-settings": {}, "todo-gmail-scan": {},
}


def seed_command_memory(report=None, dry_run=False):
    """Bulk-teach command_memory with the still-unresolved phrases from
    `report['failures']` (or a fresh evaluate() if none given).

    Only seeds phrases where ALL of the following hold:
      - the style isn't in CONTEXT_DEPENDENT_STYLES (compound/conditional/
        referential text where a fixed alias would be wrong, not just
        unhelpful)
      - the phrase doesn't also appear verbatim under a different Command
        elsewhere in the matrix (see _cross_command_ambiguous_phrases) --
        otherwise the alias would arbitrarily point at whichever command's
        failure happened to be processed last
      - the expected intent is unambiguous (not a frozenset) AND its
        payload is known-safe (PARAMETERLESS_PAYLOAD, or audit-report,
        whose payload is just the phrase itself) -- never the leftover
        payload from the failed _parse_intent call.

    Returns (seeded_count, skipped_count).
    """
    if report is None:
        report = evaluate()
    ambiguous_phrases = _cross_command_ambiguous_phrases()

    seeded = 0
    skipped = 0
    for f in report["failures"]:
        if f["style"] in CONTEXT_DEPENDENT_STYLES:
            skipped += 1
            continue
        if f["phrase"].strip().lower() in ambiguous_phrases:
            skipped += 1
            continue
        expected = f["expected"]
        if isinstance(expected, frozenset):
            skipped += 1
            continue
        if expected == "audit-report":
            payload = {"prompt": f["phrase"]}
        elif expected in PARAMETERLESS_PAYLOAD:
            payload = PARAMETERLESS_PAYLOAD[expected]
        else:
            skipped += 1
            continue
        if not dry_run:
            command_memory.learn_resolved(f["phrase"], expected, payload)
        seeded += 1
    return seeded, skipped


def _print_report(report):
    print(f"Overall: {report['passed']}/{report['total']} "
          f"({report['pass_rate']:.1%}) matched the expected intent")
    print(f"(Unknown command) rows correctly left unmatched: "
          f"{report['unknown_command_passed']}/{report['unknown_command_total']} "
          f"(false-positive rate {report['unknown_command_false_positive_rate']:.1%})")
    print(f"Out-of-scope rows (handled outside _parse_intent): "
          f"{report['out_of_scope_total']}")
    print()
    print("By command (worst first):")
    ranked = sorted(report["by_command"].items(),
                     key=lambda kv: kv[1]["passed"] / kv[1]["total"])
    for command, stats in ranked:
        rate = stats["passed"] / stats["total"]
        print(f"  {rate:6.1%}  {stats['passed']:4d}/{stats['total']:<4d}  {command}")
    print()
    print("By style (worst first):")
    ranked = sorted(report["by_style"].items(),
                     key=lambda kv: kv[1]["passed"] / kv[1]["total"])
    for style, stats in ranked:
        rate = stats["passed"] / stats["total"]
        print(f"  {rate:6.1%}  {stats['passed']:4d}/{stats['total']:<4d}  {style}")


if __name__ == "__main__":
    _print_report(evaluate())
