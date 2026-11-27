import argparse
import base64
import json
import sys
import urllib.request
import re
import shlex
import threading
import time
import os
import subprocess
import signal
import difflib
from datetime import datetime, timedelta

import aios_unified as unified
import llm
import memory_manager
import intent_classifier
import automation_modes
import feedback_engine
import arch_assistant
import workflow_engine
import os_actions
import secure_storage
import parental_agent
import parental_control
import debug_agent
import share_automation
import gmail_client
import voice_input
import command_memory
import unmatched_commands
import ai_brain
import otp
import secure_timer
from intent_rules import (
    _normalize_space,
    _normalize_open_compound,
    _split_commands,
    _parse_intent,
    _parse_hours_list,
)


def _print_json(data):
    print(json.dumps(data, indent=2, sort_keys=False))


def _confirm(prompt):
    return input(f"{prompt} (y/n): ").strip().lower() in {"y", "yes"}


def _lookup_learned(cmd):
    """Free, instant resolution via a previously-learned mapping (taught
    by a human, or auto-learned from an earlier classifier/LLM
    resolution). Returns (intent, payload) or None."""
    taught = command_memory.resolve(cmd)
    if not taught:
        return None
    if isinstance(taught, dict):
        intent = taught.get("intent")
        if intent and intent not in {"unknown", "help", "noop"}:
            return intent, taught.get("payload", {})
        return None
    intent, payload = _parse_intent(taught)
    return (intent, payload) if intent != "unknown" else None


def _auto_resolve(cmd, verbose=True, confirm_llm=True):
    """Understand a command _parse_intent couldn't, without asking the
    human to teach it. Order: (1) a learned mapping — free, no model
    call. (2) the local intent classifier. (3) the local LLM via
    llm_parse_multi, which handles typos/paraphrasing the rule-based
    parser and classifier can't -- it tries one installed model and
    only escalates to a second, sequentially, if the first one's answer
    looks unreliable (see llm_parse_multi's docstring: running two
    local models concurrently was measured to contend for RAM/disk I/O
    badly enough to be slower than not bothering). A confident
    classifier or LLM result is remembered via command_memory so the
    same request never needs the model again.
    Returns (intent, payload, source) or None if nothing was confident
    enough — the caller should then fall back to asking the human, if
    it wants to.
    """
    learned = _lookup_learned(cmd)
    if learned:
        return learned[0], learned[1], "learned"

    classified = intent_classifier.classify(cmd)
    if classified["intent"] and classified["confidence"] >= 0.55:
        mapped = _map_intent(classified)
        intent, payload = mapped["intent"], mapped["parameters"]
        command_memory.learn_resolved(cmd, intent, payload)
        return intent, payload, f"model ({classified['confidence']:.2f})"

    llm_result = llm.llm_parse_multi(cmd)
    intent = llm_result.get("action", "help")
    payload = llm_result.get("params", {})
    if payload.get("error") == "llm_unavailable":
        if verbose:
            print("Local LLM not available — install/start Ollama for full "
                  "typo and natural-language understanding.")
        return None
    if intent in (None, "help") or payload.get("error"):
        return None
    if verbose:
        print(f"Not a known command — understood as: {intent} {payload}")
    if confirm_llm and not _confirm("Run this?"):
        print("Skipped.")
        return "noop", {}, "declined"
    command_memory.learn_resolved(cmd, intent, payload)
    return intent, payload, "llm"


def _ask_user_to_teach(cmd):
    """Last resort: ask the human what an unrecognized command means.
    A valid answer is taught for next time (command_memory) and used
    immediately. Returns (intent, payload) or None if they skip."""
    print(f"I still don't understand '{cmd}'.")
    taught = input(
        "What KRYPTON command does this mean? (type it, or Enter to skip): "
    ).strip()
    if not taught:
        return None
    intent, payload = _parse_intent(taught)
    if intent == "unknown":
        print("That doesn't look like a working KRYPTON command either — "
              "skipping.")
        return None
    command_memory.learn(cmd, taught)
    print(f"Got it — I'll remember '{cmd}' means '{taught}'.")
    return intent, payload


HELP_SECTIONS = [
    ("SYSTEM", [
        ("system info | cpu info | ram | disk usage", "hardware and OS stats"),
        ("process list | start/kill process <..>", "manage processes"),
        ("network info | devices | connections", "network and USB info"),
    ]),
    ("FILES", [
        ("list files <path> | create file <name>", "browse and create"),
        ("file <command>", "smart file manager"),
        ("send file <name> [to <email>]", "email any file via gmail"),
        ("share <file> via <gmail|drive|whatsapp>", "send a file"),
        ("secure write/read/encrypt/decrypt <file>", "encrypted storage"),
    ]),
    ("APPS & WEB", [
        ("open <app or website> | close app <name>", "launch apps and sites"),
        ("search <query>", "web search"),
        ("open youtube and play <song>", "media workflows"),
        ("install <app> | uninstall <app>", "manage applications"),
    ]),
    ("FINANCIAL AUDIT", [
        ("audit report", "run a new audit"),
        ("previous audit report", "show the last report"),
        ("audit history", "all runs with dates"),
        ("send mail [to <email>]", "email the latest report"),
    ]),
    ("GMAIL & DRIVE", [
        ("drive login", "one-time Google Drive sign-in"),
        ("gmail <address>: <message>", "send an email message"),
        ("send file <name> to <email>", "email any file"),
        ("download from gmail", "save recent mail attachments"),
        ("summarize my gmail", "inbox digest (local, gemma)"),
        ("upload <file> to drive", "upload to Google Drive"),
        ("download <name> from drive", "download a Drive file"),
        ("list connected websites", "apps/sites linked to your Google account"),
        ("remove connections 1,3,5", "revoke access, asks for an emailed code"),
    ]),
    ("WHATSAPP", [
        ("whatsapp <chat>: <message>", "send a chat message"),
        ("send file <name> via whatsapp to <chat>", "send any file to a chat"),
        ("send file <name> via whatsapp", "asks for the chat name"),
    ]),
    ("KNOWLEDGE (RAG)", [
        ("rag ingest <url> | rag ask <question>", "learn and query websites"),
        ("rag stats", "knowledge base size"),
    ]),
    ("TIME", [
        ("set timer 5 minutes", "notifies + sounds when done"),
        ("set alarm 7:30 am", "notifies + sounds at that time"),
        ("list timers | cancel timer <n>", "manage active timers/alarms"),
        ("start/stop/lap/reset stopwatch", "run a stopwatch"),
    ]),
    ("TRACKPAD & KEYBOARD", [
        ("set trackpad speed to 7 | increase trackpad speed", "trackpad speed 0-10 or slow/normal/fast"),
        ("set keyboard speed fast | decrease key repeat", "key repeat slowest/slow/normal/fast"),
        ("input settings", "show current trackpad + keyboard speed"),
    ]),
    ("TO-DO", [
        ("remind me to call mom at 5 pm", "adds a to-do, popup + email at 24h/12h/due-time"),
        ("remind me to call mom in 20 minutes", "adds a to-do, notifies after that delay"),
        ("add todo buy milk", "adds a to-do with no due time"),
        ("list todos | complete todo <n> | remove todo <n>", "manage your to-dos (unlimited size)"),
        ("set reminders to 48, 24, 2 hours", "change default reminder offsets (0 = at due time)"),
        ("todo reminder settings", "show current default reminder offsets"),
        ("scan gmail for todos", "pull deadlines/submissions out of your inbox now"),
    ]),
    ("MODES", [
        ("secure mode on / off / status", "off asks for your system password"),
        ("secure mode off for 5 min", "off asks for an emailed code instead; auto re-enables"),
        ("voice | voice loop", "speak commands"),
        ("background <command> | jobs", "run in background"),
        ("continuous <secs>: <cmd1>; <cmd2>", "repeat on an interval"),
    ]),
    ("LEARNING", [
        ("(unknown command)", "asks what it means, then remembers it"),
        ("list learned commands", "show everything taught so far"),
        ("forget command <text>", "remove a learned meaning"),
        ("ai brain status", "when AI_BRAIN.md last refreshed"),
        ("update ai brain", "refresh AI_BRAIN.md now (weekly by default)"),
    ]),
]

HELP_TIPS = [
    "Chain commands with ';' or 'and'   e.g. open notes; open safari",
    "Add 'simultaneously' at the end to run them in parallel",
    "Type 'exit' to quit",
]


_HELP_HEADING = "\033[1;36m"  # bold cyan — distinguishes section titles from row content
_HELP_RESET = "\033[0m"


def _print_help():
    cmd_w = max(len(cmd) for _, rows in HELP_SECTIONS for cmd, _ in rows)
    body_rows = [
        f"   {cmd.ljust(cmd_w)}  {desc}"
        for _, rows in HELP_SECTIONS for cmd, desc in rows
    ]
    tip_rows = [f"  {tip}" for tip in HELP_TIPS]
    inner = max(len(s) for s in body_rows + tip_rows) + 2

    def top(title):
        label = f" {title} "
        pad = inner - len(label)
        styled = f"{_HELP_HEADING}{label}{_HELP_RESET}"
        print("+" + "-" * (pad // 2) + styled + "-" * (pad - pad // 2) + "+")

    def sep(title=""):
        if title:
            label = f"- {title} "
            styled = f"{_HELP_HEADING}{label}{_HELP_RESET}"
            print("+" + styled + "-" * (inner - len(label)) + "+")
        else:
            print("+" + "-" * inner + "+")

    def line(text=""):
        print("|" + text.ljust(inner) + "|")

    top("KRYPTON COMMANDS")
    for name, rows in HELP_SECTIONS:
        sep(name)
        for cmd, desc in rows:
            line(f"   {cmd.ljust(cmd_w)}  {desc}")
    sep("TIPS")
    for tip in HELP_TIPS:
        line(f"  {tip}")
    print("+" + "-" * inner + "+")


_RAG_PIPELINE = None
_LAST_CONNECTIONS_LIST = []  # names from the most recent 'list connected websites'


def _get_rag():
    """Lazy-load the RAG pipeline (rag_system/ lives at the repo root)."""
    global _RAG_PIPELINE
    if _RAG_PIPELINE is None:
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        if root not in sys.path:
            sys.path.insert(0, root)
        from rag_system.rag import RAGPipeline
        _RAG_PIPELINE = RAGPipeline()
    return _RAG_PIPELINE


def _load_krypton_fin():
    """Lazy-load the financial audit package, which lives in krypton-fin/."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    fin_dir = os.path.join(root, "krypton-fin")
    if fin_dir not in sys.path:
        sys.path.insert(0, fin_dir)
    from krypton_fin.audit_report import generate_report
    from krypton_fin.db import get_all_transactions, get_connection
    from krypton_fin.ingest import ingest_logs
    return generate_report, get_all_transactions, get_connection, ingest_logs


def _fuzzy_find_file(name, search_dirs, cutoff=0.75):
    """Case/extension-tolerant fallback: 'report.doc' should still find
    'Report.docx'. Compares filename stems (lowercased, extension
    stripped) against everything in the folders we already looked in,
    plus a broader case-insensitive Spotlight wildcard search."""
    target = os.path.splitext(name)[0].lower()
    candidates = []
    for d in search_dirs:
        if not os.path.isdir(d):
            continue
        try:
            candidates.extend(os.path.join(d, fname) for fname in os.listdir(d))
        except OSError:
            continue
    try:
        out = subprocess.run(
            ["mdfind", f"kMDItemFSName == '*{name}*'c"],
            capture_output=True, text=True, timeout=10,
        ).stdout.splitlines()
        candidates.extend(m for m in out if os.path.exists(m))
    except Exception:
        pass
    scored = []
    for cand in candidates:
        if os.path.isdir(cand):
            continue
        base = os.path.splitext(os.path.basename(cand))[0].lower()
        score = difflib.SequenceMatcher(None, target, base).ratio()
        if score >= cutoff:
            scored.append((score, cand))
    if not scored:
        return None
    scored.sort(key=lambda x: (-x[0], -os.path.getmtime(x[1])))
    return scored[0][1]


def _resolve_user_file(path):
    """Find a file the way Finder would: exact path, common folders,
    Spotlight, then a fuzzy/case-insensitive pass so a wrong extension,
    wrong case, or small typo (e.g. 'report.doc' for 'Report.docx')
    still resolves."""
    p = os.path.expanduser(path.strip().strip('"').strip("'"))
    if os.path.exists(p):
        return os.path.abspath(p)
    home = os.path.expanduser("~")
    search_dirs = [os.path.join(home, folder) for folder in
                   ("Desktop", "Downloads", "Documents", "", "Google Drive")]
    for d in search_dirs:
        cand = os.path.join(d, p)
        if os.path.exists(cand):
            return cand
    # Google Drive for Desktop syncs under ~/Library/CloudStorage/GoogleDrive-*
    cloud = os.path.join(home, "Library", "CloudStorage")
    if os.path.isdir(cloud):
        for account in os.listdir(cloud):
            for sub in ("My Drive", ""):
                d = os.path.join(cloud, account, sub)
                search_dirs.append(d)
                cand = os.path.join(d, p)
                if os.path.exists(cand):
                    return cand
    try:
        out = subprocess.run(
            ["mdfind", f"kMDItemFSName == '{os.path.basename(p)}'"],
            capture_output=True, text=True, timeout=10,
        ).stdout.splitlines()
        matches = [m for m in out if os.path.exists(m)]
        if matches:
            matches.sort(key=os.path.getmtime, reverse=True)
            return matches[0]
    except Exception:
        pass
    return _fuzzy_find_file(os.path.basename(p), search_dirs)


RETRY_INTENTS = {
    "open-website",
    "search-web",
    "youtube-play",
    "workflow",
    "fs-list",
    "fs-mkdir",
    "fs-rm",
    "fs-mv",
    "fs-cp",
}


def _execute_intent(intent, payload, command=None):
    def _run():
        return _handle_intent(intent, payload)

    retries = 1 if intent in RETRY_INTENTS else 0

    def _on_error(exc, attempt):
        debug_agent.log_error("intent", exc, intent=intent, payload=payload, command=command)

    ok, result, err = debug_agent.run_with_retry(_run, retries=retries, delay=0.5, on_error=_on_error)
    if not ok and err:
        print(f"Error: {err}")
    return result


PARENTAL_AGENT = parental_agent.ParentalControlAgent()


def _read_pasted_blob(prompt_text, max_extra_lines=3):
    """Read a base64url blob that Gmail may display word-wrapped across
    multiple visual lines. If a paste turns a wrap point into a real
    newline, input() would otherwise return only the first fragment and
    silently drop the rest — so keep accumulating lines (base64url never
    contains whitespace, so joining with no separator is always safe)
    until the accumulated text decodes, or until max_extra_lines is hit.
    """
    parts = []
    for i in range(1 + max_extra_lines):
        line = input(prompt_text if i == 0 else "").strip()
        parts.append(line)
        candidate = "".join(parts)
        if not candidate:
            continue
        try:
            base64.urlsafe_b64decode(candidate.encode("ascii"))
            return candidate
        except Exception:
            continue
    return "".join(parts)


def _otp_confirm(challenge_key, subject, action_text, cancel_note):
    """Generic encrypted-OTP + challenge_store confirmation gate, for
    destructive actions that had no confirmation gate at all (audited
    2026-08). Matches the pattern established by
    _disable_safety_net_two_factor and the gmail-connections-revoke
    handler exactly -- factored out here only to avoid re-duplicating it
    across five call sites; the security properties are unchanged: a
    random passphrase encrypts a one-time code (AES-256-GCM), the
    ciphertext blob is emailed, the passphrase is shown once on this
    terminal only (never emailed, logged, or written to disk), and
    verification runs through challenge_store's salted-hash/TTL/attempt-
    limited/audit-logged flow. Also best-effort texts the plaintext code
    via sms_client (a deliberately weaker second channel -- see
    sms_client.py).

    `challenge_key` namespaces the challenge_store entry to this specific
    action + target (e.g. f"{address}:process-kill:{pid}") so unrelated
    in-flight confirmations never collide with or invalidate each other.
    `action_text` describes what the code will do, dropped into the
    email body. `cancel_note` is appended to every rejection message
    (e.g. "the file was not overwritten.").

    Returns True if verified, False otherwise (the reason is already
    printed).
    """
    import otp_channel
    import challenge_store
    import sms_client

    config = gmail_client.get_config()
    if not (config["address"] and config["password"]):
        print(f"Gmail isn't configured, so I can't send a verification code. {cancel_note}")
        return False

    cooldown_remaining = challenge_store.seconds_until_can_issue(challenge_key)
    if cooldown_remaining > 0:
        print(f"A verification code was already sent — wait "
              f"{int(cooldown_remaining) + 1}s before requesting another "
              f"(check your email for the one already sent). {cancel_note}")
        return False

    code = otp.generate()
    passphrase = otp_channel.generate_passphrase()
    blob = otp_channel.encrypt_otp(code, passphrase)
    challenge_store.issue_challenge(challenge_key, code)

    ttl_minutes = challenge_store.TTL_SECONDS // 60
    text_body = (
        f"Your encrypted code: {blob}. Decrypt it using the passphrase from "
        "your Krypton terminal session.\n\n"
        f"This code, once decrypted, will {action_text}. It expires in "
        f"{ttl_minutes} minutes and works once.\n\n"
        f"If you didn't request this, ignore it — {cancel_note}"
    )
    html_body = (
        "<p>Your encrypted code:</p>"
        f"<p style=\"font-family:monospace;word-break:break-all\">{blob}</p>"
        "<p>Decrypt it using the passphrase from your Krypton terminal session.</p>"
        f"<p>This code, once decrypted, will {action_text}. "
        f"It expires in {ttl_minutes} minutes and works once.</p>"
        f"<p>If you didn't request this, ignore it — {cancel_note}</p>"
    )
    email_result = gmail_client.send_email(config["address"], subject, text_body,
                                            html_body=html_body)
    if email_result["status"] != "ok":
        print(f"Couldn't send the code: {email_result['message']}")
        return False

    print(f"Encrypted verification code sent to {config['address']}.")
    print(f"Passphrase (do not share, needed only here): {passphrase}")

    if sms_client.is_configured():
        sms_result = sms_client.send_sms(f"Krypton verification code: {code}")
        if sms_result["status"] == "ok":
            print(f"Code also texted to {sms_client.get_config()['number']}.")
        else:
            print(f"(Note: text failed to send: {sms_result['message']})")

    max_attempts = challenge_store.MAX_ATTEMPTS
    for attempt in range(max_attempts):
        pasted = _read_pasted_blob("Paste the encrypted blob from the email: ")
        decrypted = otp_channel.decrypt_otp(pasted, passphrase)
        if decrypted is None:
            remaining = max_attempts - attempt - 1
            print("Couldn't decrypt that."
                  f"{' Try again.' if remaining > 0 else ''}")
            continue
        ok, reason = challenge_store.confirm_challenge(challenge_key, decrypted)
        if ok:
            return True
        if reason == "expired":
            print(f"That code has expired. {cancel_note}")
            return False
        if reason in ("locked", "used"):
            print(f"Too many failed attempts. {cancel_note}")
            return False
        if reason.startswith("mismatch"):
            remaining = int(reason.split(":", 1)[1])
            print(f"That code doesn't match.{' Try again.' if remaining > 0 else ''}")
            continue
        print(f"Verification failed. {cancel_note}")
        return False
    print(cancel_note)
    return False


def _disable_safety_net_two_factor(seconds=None):
    """Two-factor gate for turning secure mode off.

    Factor 1: the system login password (or Touch ID, if sudo is set up
    with pam_tid) via PARENTAL_AGENT.verify_system_auth(). Proves the
    requester is at this machine, unlocked.

    Factor 2: a 6-character one-time code, AES-256-GCM encrypted
    (otp_channel.py) under a freshly generated passphrase and emailed to
    the configured Gmail address as ciphertext only. The passphrase is
    shown once, only on the terminal that issued the request — never
    emailed, logged, or written to disk — so mailbox access alone
    (a compromised inbox, a leaked backup, a snooped relay) can't yield a
    usable code. Verification is against a persistent, salted-hash,
    TTL'd, attempt-limited challenge (challenge_store.py); every attempt
    is audit-logged (outcome + count, never the code/blob/passphrase).
    A cooldown (challenge_store.ISSUE_COOLDOWN_SECONDS) blocks re-issuing
    a challenge for the same address too soon — otherwise each call
    silently overwrites the prior single-slot challenge, which could
    spam the mailbox or clobber an in-flight attempt.

    Only after both factors succeed is secure mode actually disabled —
    permanently if `seconds` is None, otherwise for that many seconds with
    an automatic re-enable.
    """
    if not PARENTAL_AGENT.verify_system_auth():
        print("Authentication failed. Secure mode remains enabled.")
        return

    import clock_tools
    import otp_channel
    import challenge_store
    import sms_client

    config = gmail_client.get_config()
    if not (config["address"] and config["password"]):
        print("Gmail isn't configured, so I can't send a verification code. "
              "Secure mode remains enabled.")
        return

    cooldown_remaining = challenge_store.seconds_until_can_issue(config["address"])
    if cooldown_remaining > 0:
        print(f"A verification code was already sent — wait "
              f"{int(cooldown_remaining) + 1}s before requesting another "
              "(check your email for the one already sent). "
              "Secure mode remains enabled.")
        return

    code = otp.generate()
    passphrase = otp_channel.generate_passphrase()
    blob = otp_channel.encrypt_otp(code, passphrase)
    challenge_store.issue_challenge(config["address"], code)

    if seconds is None:
        action_text = "permanently disable secure mode"
    else:
        action_text = f"disable secure mode for {clock_tools.format_remaining(seconds)}"

    ttl_minutes = challenge_store.TTL_SECONDS // 60
    text_body = (
        f"Your encrypted code: {blob}. Decrypt it using the passphrase from "
        "your Krypton terminal session.\n\n"
        f"This code, once decrypted, will {action_text}. It expires in "
        f"{ttl_minutes} minutes and works once.\n\n"
        "If you didn't request this, ignore it — secure mode stays on."
    )
    html_body = (
        "<p>Your encrypted code:</p>"
        f"<p style=\"font-family:monospace;word-break:break-all\">{blob}</p>"
        "<p>Decrypt it using the passphrase from your Krypton terminal session.</p>"
        f"<p>This code, once decrypted, will {action_text}. "
        f"It expires in {ttl_minutes} minutes and works once.</p>"
        "<p>If you didn't request this, ignore it — secure mode stays on.</p>"
    )
    email_result = gmail_client.send_email(
        config["address"],
        "Krypton Verification Code",
        text_body,
        html_body=html_body,
    )
    if email_result["status"] != "ok":
        print(f"Couldn't send the code: {email_result['message']}")
        return

    print(f"Encrypted verification code sent to {config['address']}.")
    print(f"Passphrase (do not share, needed only here): {passphrase}")

    # SMS carries the plaintext code, not the encrypted blob -- a
    # deliberate, explicit tradeoff (unlike the email channel, a
    # compromised phone/iMessage account alone is enough to get a usable
    # code here, no passphrase needed). Best-effort: an unconfigured or
    # failed text never blocks the email-based flow, which stands on its
    # own regardless.
    if sms_client.is_configured():
        sms_result = sms_client.send_sms(f"Krypton verification code: {code}")
        if sms_result["status"] == "ok":
            print(f"Code also texted to {sms_client.get_config()['number']}.")
        else:
            print(f"(Note: text failed to send: {sms_result['message']})")

    max_attempts = challenge_store.MAX_ATTEMPTS
    for attempt in range(max_attempts):
        pasted = _read_pasted_blob("Paste the encrypted blob from the email: ")
        decrypted = otp_channel.decrypt_otp(pasted, passphrase)
        if decrypted is None:
            remaining = max_attempts - attempt - 1
            print("Couldn't decrypt that."
                  f"{' Try again.' if remaining > 0 else ''}")
            continue
        ok, reason = challenge_store.confirm_challenge(config["address"], decrypted)
        if ok:
            print(f"Decrypted OTP: {decrypted} — verified.")
            break
        if reason == "expired":
            print("That code has expired. Secure mode remains ON.")
            return
        if reason in ("locked", "used"):
            print("Too many failed attempts. Secure mode remains ON.")
            return
        if reason.startswith("mismatch"):
            remaining = int(reason.split(":", 1)[1])
            print(f"That code doesn't match.{' Try again.' if remaining > 0 else ''}")
            continue
        print("Verification failed. Secure mode remains ON.")
        return
    else:
        print("Secure mode remains ON.")
        return

    PARENTAL_AGENT.set_enabled(False)

    # Best-effort confirmation email: an audit trail, not a security
    # control. If this send fails, the disable itself still stands; don't
    # undo a successful two-factor disable over a notification failure.
    # Deliberately doesn't include the OTP itself — it's already
    # single-use-consumed by this point (challenge_store marked it "used"
    # the moment confirm_challenge succeeded above) so it wouldn't be
    # replayable even if included, but there's no reason to put a code
    # value in an email at all when the message doesn't need it.
    confirm_result = gmail_client.send_email(
        config["address"],
        "Krypton Secure Mode Disabled",
        f"Secure mode was just used to {action_text} on this device.\n\n"
        "If you didn't do this, someone with access to both this machine "
        "and this mailbox just turned off your safety net — check it now.",
    )
    if confirm_result["status"] != "ok":
        print(f"(Note: confirmation email failed to send: {confirm_result['message']})")

    if seconds is None:
        secure_timer.cancel()
        print("Secure mode disabled. Parental controls are off.")
        return

    until = datetime.now() + timedelta(seconds=seconds)

    def _reenable():
        PARENTAL_AGENT.enable_now()
        print("\n🔒 Secure mode automatically re-enabled.\n\nKRYPTON > ",
              end="", flush=True)

    secure_timer.schedule_reenable(seconds, _reenable)
    print(f"Secure mode disabled until {until.strftime('%I:%M %p')} "
          f"({clock_tools.format_remaining(seconds)} from now). "
          "Say 'secure mode on' any time to re-enable early.")


def _handle_intent(intent, payload):
    if intent == "noop":
        return "ok"
    if intent == "exit":
        try:
            print("Bye.")
        except BrokenPipeError:
            pass
        return "exit"
    if intent == "help":
        _print_help()
        return "ok"
    if intent == "secure-write":
        path = payload.get("path", "").strip()
        content = payload.get("content", "")
        if not path:
            print("File path is required.")
            return "ok"
        if os.path.exists(path):
            config = gmail_client.get_config()
            if not _otp_confirm(
                f"{config['address']}:secure-write:{path}",
                "KRYPTON: confirm overwriting a file",
                f"overwrite the existing file at {path} with new encrypted content",
                "The file was not overwritten.",
            ):
                return "ok"
        secure_storage.write_secure(path, content)
        print(f"Encrypted and saved: {path}")
        return "ok"
    if intent == "secure-read":
        path = payload.get("path", "").strip()
        if not path:
            print("File path is required.")
            return "ok"
        text = secure_storage.read_secure(path)
        print(text)
        return "ok"
    if intent == "secure-encrypt":
        path = payload.get("path", "").strip()
        if not path:
            print("File path is required.")
            return "ok"
        out_path = path + ".enc"
        if os.path.exists(out_path):
            config = gmail_client.get_config()
            if not _otp_confirm(
                f"{config['address']}:secure-encrypt:{out_path}",
                "KRYPTON: confirm overwriting a file",
                f"overwrite the existing file at {out_path} with the encrypted output",
                "The file was not overwritten.",
            ):
                return "ok"
        out = secure_storage.encrypt_file(path)
        print(f"Encrypted file: {out}")
        return "ok"
    if intent == "secure-decrypt":
        path = payload.get("path", "").strip()
        if not path:
            print("File path is required.")
            return "ok"
        out_path = path[:-4] if path.endswith(".enc") else path.replace(".enc", "")
        if os.path.exists(out_path):
            config = gmail_client.get_config()
            if not _otp_confirm(
                f"{config['address']}:secure-decrypt:{out_path}",
                "KRYPTON: confirm overwriting a file",
                f"overwrite the existing file at {out_path} with the decrypted output",
                "The file was not overwritten.",
            ):
                return "ok"
        out = secure_storage.decrypt_file(path)
        print(f"Decrypted file: {out}")
        return "ok"
    if intent == "parental-status":
        PARENTAL_AGENT.ensure_enabled()
        status = "on" if PARENTAL_AGENT.is_enabled() else "off"
        msg = f"Secure mode: {status}"
        until = secure_timer.pending_until()
        if until:
            msg += f" (auto re-enables at {until.strftime('%I:%M %p')})"
        print(msg)
        return "ok"
    if intent == "parental-on":
        secure_timer.cancel()
        PARENTAL_AGENT.enable_now()
        print("Secure mode enabled. Parental controls are on.")
        return "ok"
    if intent == "parental-off":
        _disable_safety_net_two_factor()
        return "ok"
    if intent == "parental-off-timed":
        import clock_tools
        duration_text = payload.get("duration", "").strip()
        seconds = clock_tools.parse_duration(duration_text)
        if seconds is None or seconds <= 0:
            print(f"Couldn't understand duration '{duration_text}'. "
                  "Try 'secure mode off for 5 min'.")
            return "ok"
        max_seconds = 24 * 3600
        if seconds > max_seconds:
            print(f"Capping at 24 hours (you asked for "
                  f"{clock_tools.format_remaining(seconds)}).")
            seconds = max_seconds
        _disable_safety_net_two_factor(seconds=seconds)
        return "ok"
    if intent == "gmail-message":
        to = (payload.get("to") or "").strip()
        message = (payload.get("message") or "").strip()
        if not to:
            to = input("Receiver email: ").strip()
        if not to or "@" not in to:
            print("A receiver email address is required. Nothing sent.")
            return "ok"
        if not message:
            message = input("Message: ").strip()
        if not message:
            print("Message is required. Nothing sent.")
            return "ok"
        subject = input("Subject (Enter for 'Message from KRYPTON'): ").strip() \
            or "Message from KRYPTON"
        if not _confirm(f"Email {to} — subject '{subject}': \"{message}\"?"):
            print("Canceled.")
            return "ok"
        result = gmail_client.send_email(to, subject, message)
        print(result["message"])
        return "ok"
    if intent == "gmail-summary":
        import mail_summary
        limit = int(payload.get("limit") or 10)
        print(f"Fetching your last {limit} emails ...")
        fetched = gmail_client.fetch_recent_messages(limit=limit)
        if fetched["status"] != "ok":
            print(fetched["message"])
            return "ok"
        msgs = fetched["messages"]
        if not msgs:
            print("No messages found in the inbox.")
            return "ok"
        print(f"Got {len(msgs)} emails. Summarizing locally with gemma ...")
        started = time.time()
        text, err = mail_summary.summarize(mail_summary.DEFAULT_MODEL, msgs)
        if err:
            print(f"({err})")
        else:
            print(f"\n{text}")
        print(f"\n[{time.time() - started:.1f}s]")
        return "ok"
    if intent == "gmail-download":
        listing = gmail_client.list_recent_attachments()
        if listing["status"] != "ok":
            print(listing["message"])
            return "ok"
        items = listing["items"]
        if not items:
            print("No attachments found in recent mail.")
            return "ok"
        print("Recent attachments (newest first):")
        for i, it in enumerate(items, 1):
            print(f"  {i}. {it['filename']}  —  from {it['from']}  ({it['date']})")
        choice = input(f"Which one? (1-{len(items)}, Enter for 1): ").strip() or "1"
        if not choice.isdigit() or not 1 <= int(choice) <= len(items):
            print("Invalid choice. Nothing downloaded.")
            return "ok"
        it = items[int(choice) - 1]
        result = gmail_client.download_attachment(it["uid"], it["filename"])
        print(result["message"])
        return "ok"
    if intent == "alias-list":
        learned = command_memory.list_all()
        if not learned:
            print("No learned commands yet. When I don't recognize something, "
                  "I'll ask what it means and remember your answer.")
            return "ok"
        for raw_text, canonical in sorted(learned.items()):
            if isinstance(canonical, dict):
                shown = f"{canonical.get('intent')} {canonical.get('payload') or ''}".strip()
                print(f"  '{raw_text}' -> {shown}  (auto-learned)")
            else:
                print(f"  '{raw_text}' -> '{canonical}'")
        return "ok"
    if intent == "alias-forget":
        text = payload.get("text", "").strip()
        if command_memory.forget(text):
            print(f"Forgot the learned meaning of '{text}'.")
        else:
            print(f"No learned command matches '{text}'.")
        return "ok"
    if intent == "brain-update":
        wrote = ai_brain.regenerate(force=True)
        print("AI_BRAIN.md refreshed." if wrote else "Nothing to write yet.")
        return "ok"
    if intent == "brain-status":
        print(ai_brain.status())
        return "ok"
    if intent == "timer-set":
        import clock_tools
        duration = payload.get("duration", "").strip()
        seconds = clock_tools.parse_duration(duration)
        if seconds is None or seconds <= 0:
            print(f"Couldn't understand duration '{duration}'. "
                  "Try 'set timer 5 minutes' or 'set timer 90 seconds'.")
            return "ok"
        item_id = clock_tools.set_timer(seconds, label=None)
        print(f"Timer #{item_id} set for {clock_tools.format_remaining(seconds)}.")
        return "ok"
    if intent == "alarm-set":
        import clock_tools
        time_text = payload.get("time", "").strip()
        target = clock_tools.parse_time_of_day(time_text)
        if target is None:
            print(f"Couldn't understand time '{time_text}'. "
                  "Try 'set alarm 7:30 am' or 'set alarm 19:30'.")
            return "ok"
        item_id = clock_tools.set_alarm(target)
        print(f"Alarm #{item_id} set for {target.strftime('%I:%M %p')} "
              f"({clock_tools.format_remaining((target - datetime.now()).total_seconds())} from now).")
        return "ok"
    if intent == "timer-list":
        import clock_tools
        items = clock_tools.list_active()
        if not items:
            print("No active timers or alarms.")
            return "ok"
        for it in items:
            kind = it["kind"].capitalize()
            label = f" ({it['label']})" if it["label"] else ""
            print(f"  #{it['id']} {kind}{label} — "
                  f"{clock_tools.format_remaining(it['remaining_seconds'])} left")
        return "ok"
    if intent == "timer-cancel":
        import clock_tools
        ok = clock_tools.cancel(payload.get("id"))
        print("Canceled." if ok else "No timer/alarm with that number.")
        return "ok"
    if intent == "stopwatch-start":
        import clock_tools
        if clock_tools.stopwatch_start():
            print("Stopwatch started.")
        else:
            print("Stopwatch is already running.")
        return "ok"
    if intent == "stopwatch-stop":
        import clock_tools
        elapsed = clock_tools.stopwatch_stop()
        if elapsed is None:
            print("Stopwatch isn't running.")
        else:
            print(f"Stopped at {clock_tools.format_remaining(elapsed)}.")
        return "ok"
    if intent == "stopwatch-reset":
        import clock_tools
        clock_tools.stopwatch_reset()
        print("Stopwatch reset.")
        return "ok"
    if intent == "stopwatch-lap":
        import clock_tools
        result = clock_tools.stopwatch_lap()
        if result is None:
            print("Stopwatch isn't running.")
        else:
            current, laps = result
            print(f"Lap {len(laps)}: {clock_tools.format_remaining(current)}")
        return "ok"
    if intent == "stopwatch-status":
        import clock_tools
        status = clock_tools.stopwatch_status()
        state = "running" if status["running"] else "stopped"
        print(f"Stopwatch ({state}): {clock_tools.format_remaining(status['elapsed'])}")
        for i, lap in enumerate(status["laps"], 1):
            print(f"  Lap {i}: {clock_tools.format_remaining(lap)}")
        return "ok"
    if intent in ("trackpad-speed", "keyboard-speed", "input-status"):
        import input_settings
        import os_risk_classifier
        try:
            if intent == "input-status":
                st = input_settings.status()
                tp = st["trackpad_level"]
                print(f"Trackpad speed: {tp if tp is not None else 'unknown'}/10")
                print(f"Keyboard key repeat: {st['key_repeat'] or 'unknown'}")
                return "ok"
            if intent == "trackpad-speed":
                res = input_settings.set_trackpad_speed(payload.get("level", ""))
                print(f"Trackpad speed set to {res['level']:g}/10"
                      + (f" (was {res['previous']}/10)." if res["previous"] is not None else "."))
            else:
                res = input_settings.set_key_repeat(payload.get("level", ""))
                print(f"Keyboard key repeat set to {res['level']}"
                      + (f" (was {res['previous']})." if res["previous"] else "."))
            if not res["applied_now"]:
                print("Saved. It will fully take effect after you log out and back in.")
        except input_settings.InputSettingsError as exc:
            print(str(exc))
        except (os_risk_classifier.CommandBlocked, os_risk_classifier.ConfirmationRequired) as exc:
            print(f"Security gate stopped this change: {exc}")
        return "ok"
    if intent == "todo-add":
        import todo_tools
        import clock_tools
        text = payload.get("text", "").strip()
        mode = payload.get("mode")
        when = payload.get("when")
        if not text:
            print("What should the to-do say? Try 'remind me to call mom at 5 pm'.")
            return "ok"
        due_dt = None
        if mode == "at":
            due_dt = clock_tools.parse_time_of_day(when)
            if due_dt is None:
                print(f"Couldn't understand time '{when}'. "
                      "Try 'remind me to call mom at 5 pm'.")
                return "ok"
        elif mode == "in":
            seconds = clock_tools.parse_duration(when)
            if seconds is None or seconds <= 0:
                print(f"Couldn't understand duration '{when}'. "
                      "Try 'remind me to call mom in 20 minutes'.")
                return "ok"
            due_dt = datetime.now() + timedelta(seconds=seconds)
        item_id = todo_tools.add(text, due_dt)
        if due_dt:
            offsets = todo_tools.get(item_id)["reminder_offsets"]
            when_str = due_dt.strftime("%b %d, %I:%M %p")
            if offsets:
                tiers = ", ".join(
                    "at the due time" if h == 0 else f"{h:g}h before"
                    for h in offsets
                )
                print(f"To-do #{item_id} added: \"{text}\" — due {when_str}. "
                      f"I'll remind you {tiers}.")
            else:
                print(f"To-do #{item_id} added: \"{text}\" — due {when_str} "
                      "(too soon for any reminder tier to apply).")
        else:
            print(f"To-do #{item_id} added: \"{text}\".")
        return "ok"
    if intent == "todo-list":
        import todo_tools
        items = todo_tools.list_all()
        if not items:
            print("No to-dos yet.")
            return "ok"
        for it in items:
            when = ""
            if it["due_at"]:
                when = f" — due {datetime.fromisoformat(it['due_at']).strftime('%b %d, %I:%M %p')}"
            tag = " [gmail]" if it["source"] == "gmail" else ""
            print(f"  #{it['id']} {it['text']}{when}{tag}")
        return "ok"
    if intent == "todo-complete":
        import todo_tools
        ok = todo_tools.complete(payload.get("id"))
        print("Marked done." if ok else "No to-do with that number.")
        return "ok"
    if intent == "todo-remove":
        import todo_tools
        ok = todo_tools.remove(payload.get("id"))
        print("Removed." if ok else "No to-do with that number.")
        return "ok"
    if intent == "todo-reminder-settings":
        import todo_tools
        offsets = todo_tools.get_default_offsets()
        readable = ", ".join(
            "at the due time" if h == 0 else f"{h:g}h before" for h in offsets
        )
        print(f"Default to-do reminders: {readable}.")
        return "ok"
    if intent == "todo-set-reminders":
        import todo_tools
        spec = payload.get("spec", "")
        hours = _parse_hours_list(spec)
        if not hours:
            print(f"Couldn't understand '{spec}'. "
                  "Try 'set reminders to 24, 12, 1 hours' (0 = at the due time).")
            return "ok"
        todo_tools.set_default_offsets(hours)
        offsets = todo_tools.get_default_offsets()
        readable = ", ".join(
            "at the due time" if h == 0 else f"{h:g}h before" for h in offsets
        )
        print(f"Default to-do reminders set to: {readable} (applies to new to-dos).")
        return "ok"
    if intent == "todo-gmail-scan":
        import gmail_todo_scanner
        if not gmail_client.is_configured():
            print("Gmail isn't configured (see gmail.env) — can't scan for deadlines.")
            return "ok"
        if llm.resolve_model() is None:
            print("No local LLM model is available (is Ollama running?) — "
                  "can't extract deadlines from email.")
            return "ok"
        print("Scanning Gmail for deadlines and work items...")
        added = gmail_todo_scanner.scan()
        if not added:
            print("No new deadlines found.")
        else:
            for it in added:
                due_dt = datetime.fromisoformat(it["due_at"])
                print(f"  #{it['id']} {it['text']} — due {due_dt.strftime('%b %d, %I:%M %p')}")
            print(f"Added {len(added)} to-do(s) from Gmail.")
        return "ok"
    if intent == "gmail-connections-list":
        import gmail_connections
        global _LAST_CONNECTIONS_LIST
        print("Loading linked apps/sites from your Google account...")
        result = gmail_connections.list_connections()
        if result["status"] != "ok":
            print(result["message"])
            return "ok"
        _LAST_CONNECTIONS_LIST = result["apps"]
        print(f"{len(result['apps'])} app(s)/site(s) linked to your Google account "
              "(Google doesn't expose a connected/last-login date for these — "
              "not shown to avoid making one up):")
        print(f"  {'SL.NO':<6} NAME")
        for i, name in enumerate(result["apps"], 1):
            print(f"  {i:<6} {name}")
        print("To remove access: 'remove connections 1,3,5' "
              "(you'll get an emailed code to confirm).")
        return "ok"
    if intent == "gmail-connections-revoke":
        import gmail_connections
        import otp_channel
        import challenge_store
        import sms_client
        serials_text = payload.get("serials", "").strip()
        if not _LAST_CONNECTIONS_LIST:
            print("Run 'list connected websites' first so I know what "
                  "each serial number refers to.")
            return "ok"
        try:
            serials = sorted({int(s.strip()) for s in serials_text.split(",") if s.strip()})
        except ValueError:
            print("Couldn't parse that — use comma-separated numbers, "
                  "e.g. 'remove connections 1,3,5'.")
            return "ok"
        bad = [s for s in serials if s < 1 or s > len(_LAST_CONNECTIONS_LIST)]
        if bad or not serials:
            print(f"Invalid serial number(s): {bad or '(none given)'}. "
                  f"Valid range: 1-{len(_LAST_CONNECTIONS_LIST)}.")
            return "ok"
        targets = [_LAST_CONNECTIONS_LIST[s - 1] for s in serials]
        print("About to remove access for:")
        for name in targets:
            print(f"  - {name}")
        if not _confirm("Proceed?"):
            print("Canceled.")
            return "ok"
        config = gmail_client.get_config()
        if not (config["address"] and config["password"]):
            print("Gmail isn't configured, so I can't send a verification code.")
            return "ok"

        # Namespaced separately from the safety-net-disable challenge's
        # user_id so the two flows can't silently invalidate each other's
        # in-flight code — challenge_store keeps only one live challenge
        # per user_id, and issuing a new one clobbers the prior unconsumed
        # one for that same id.
        challenge_id = f"{config['address']}:revoke-connections"
        cooldown_remaining = challenge_store.seconds_until_can_issue(challenge_id)
        if cooldown_remaining > 0:
            print(f"A verification code was already sent — wait "
                  f"{int(cooldown_remaining) + 1}s before requesting another "
                  "(check your email for the one already sent). Nothing removed.")
            return "ok"

        code = otp.generate()
        passphrase = otp_channel.generate_passphrase()
        blob = otp_channel.encrypt_otp(code, passphrase)
        challenge_store.issue_challenge(challenge_id, code)

        ttl_minutes = challenge_store.TTL_SECONDS // 60
        action_text = "remove access for:\n" + "\n".join(f"  - {n}" for n in targets)
        text_body = (
            f"Your encrypted code: {blob}. Decrypt it using the passphrase from "
            "your Krypton terminal session.\n\n"
            f"This code, once decrypted, will {action_text}. It expires in "
            f"{ttl_minutes} minutes and works once.\n\n"
            "If you didn't request this, ignore it — nothing will be removed."
        )
        html_body = (
            "<p>Your encrypted code:</p>"
            f"<p style=\"font-family:monospace;word-break:break-all\">{blob}</p>"
            "<p>Decrypt it using the passphrase from your Krypton terminal session.</p>"
            "<p>This code, once decrypted, will remove access for:</p>"
            "<ul>" + "".join(f"<li>{n}</li>" for n in targets) + "</ul>"
            f"<p>It expires in {ttl_minutes} minutes and works once.</p>"
            "<p>If you didn't request this, ignore it — nothing will be removed.</p>"
        )
        email_result = gmail_client.send_email(
            config["address"],
            "KRYPTON: confirm removing linked app access",
            text_body,
            html_body=html_body,
        )
        if email_result["status"] != "ok":
            print(f"Couldn't send the code: {email_result['message']}")
            return "ok"

        print(f"Encrypted verification code sent to {config['address']}.")
        print(f"Passphrase (do not share, needed only here): {passphrase}")

        # SMS carries the plaintext code, not the encrypted blob -- a
        # deliberate, explicit tradeoff (unlike the email channel, a
        # compromised phone/iMessage account alone is enough to get a
        # usable code here, no passphrase needed). Best-effort: an
        # unconfigured or failed text never blocks the email-based flow,
        # which stands on its own regardless.
        if sms_client.is_configured():
            sms_result = sms_client.send_sms(f"Krypton verification code: {code}")
            if sms_result["status"] == "ok":
                print(f"Code also texted to {sms_client.get_config()['number']}.")
            else:
                print(f"(Note: text failed to send: {sms_result['message']})")

        max_attempts = challenge_store.MAX_ATTEMPTS
        for attempt in range(max_attempts):
            pasted = _read_pasted_blob("Paste the encrypted blob from the email: ")
            decrypted = otp_channel.decrypt_otp(pasted, passphrase)
            if decrypted is None:
                remaining = max_attempts - attempt - 1
                print("Couldn't decrypt that."
                      f"{' Try again.' if remaining > 0 else ''}")
                continue
            ok, reason = challenge_store.confirm_challenge(challenge_id, decrypted)
            if ok:
                break
            if reason == "expired":
                print("That code has expired. Nothing removed.")
                return "ok"
            if reason in ("locked", "used"):
                print("Too many failed attempts. Nothing removed.")
                return "ok"
            if reason.startswith("mismatch"):
                remaining = int(reason.split(":", 1)[1])
                print(f"That code doesn't match.{' Try again.' if remaining > 0 else ''}")
                continue
            print("Verification failed. Nothing removed.")
            return "ok"
        else:
            print("Nothing removed.")
            return "ok"

        print("Removing access (this opens a browser window)...")
        result = gmail_connections.revoke(targets)
        if result["status"] != "ok":
            print(result.get("message", "Revoke failed."))
            return "ok"
        for name in result["revoked"]:
            print(f"  removed: {name}")
        for name in result["failed"]:
            print(f"  failed (check manually at myaccount.google.com/connections): {name}")
        _LAST_CONNECTIONS_LIST = []  # serials are stale now
        return "ok"
    if intent == "drive-login":
        result = share_automation.drive_login()
        print(result["message"])
        return "ok"
    if intent == "drive-download":
        name = (payload.get("name") or "").strip()
        if not name:
            name = input("Drive file name to download: ").strip()
        if not name:
            print("File name is required.")
            return "ok"
        print(f"Searching Google Drive for '{name}' ...")
        result = share_automation.download_from_drive(name)
        print(result["message"])
        return "ok"
    if intent == "whatsapp-message":
        chat = payload.get("chat", "").strip()
        message = payload.get("message", "").strip()
        if not chat:
            chat = input("WhatsApp chat (contact or group name): ").strip()
        if not chat:
            print("Chat name is required. Nothing sent.")
            return "ok"
        if not message:
            message = input("Message: ").strip()
        if not message:
            print("Message is required. Nothing sent.")
            return "ok"
        reason = PARENTAL_AGENT.should_block_text(message)
        if reason:
            print(PARENTAL_AGENT.block_message(reason))
            return "ok"
        if not _confirm(f"Send WhatsApp to '{chat}': \"{message}\"?"):
            print("Canceled.")
            return "ok"
        import whatsapp_client
        result = whatsapp_client.send_message(chat, message)
        print(result["message"])
        return "ok"
    if intent == "share-file":
        path = payload.get("path", "").strip()
        channel = payload.get("channel", "").strip()
        to = (payload.get("to") or "").strip() or None
        if not path or not channel:
            print("Usage: share <file> via <channel>  |  send file <name> [to <email>]")
            return "ok"
        resolved = _resolve_user_file(path)
        if resolved is None:
            print(f"File not found: {path}")
            print("Looked in the current folder, Desktop, Downloads, Documents, "
                  "and Spotlight.")
            return "ok"
        if os.path.isdir(resolved):
            import shutil
            import tempfile
            print(f"'{os.path.basename(resolved)}' is a folder — zipping it first ...")
            zip_base = os.path.join(tempfile.gettempdir(),
                                    os.path.basename(resolved.rstrip("/")))
            resolved = shutil.make_archive(zip_base, "zip", resolved)
        dest = f" to {to}" if to else ""
        if not _confirm(f"Send {resolved} via {channel}{dest}?"):
            print("Canceled.")
            return "ok"
        result = share_automation.share_file(resolved, channel, to=to)
        _print_json(result)
        return "ok"
    if intent == "debug-report":
        report = debug_agent.generate_report()
        _print_json(report)
        return "ok"
    if intent == "audit-last-report":
        try:
            root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            fin_dir = os.path.join(root, "krypton-fin")
            if fin_dir not in sys.path:
                sys.path.insert(0, fin_dir)
            from krypton_fin.db import get_audit_history, get_connection
            conn = get_connection()
            try:
                runs = get_audit_history(conn, limit=1)
            finally:
                conn.close()
        except Exception as exc:
            debug_agent.log_error("audit-last-report", exc, intent=intent, payload=payload)
            print(f"Could not load the previous audit report: {exc}")
            return "ok"
        if not runs:
            print("No previous audit report found. Run 'audit report' first.")
            return "ok"
        last = runs[0]
        when = last["generated_at"]
        try:
            when = (datetime.strptime(last["generated_at"], "%Y-%m-%dT%H:%M:%SZ")
                    .strftime("%d %b %Y, %H:%M:%S UTC"))
        except (TypeError, ValueError):
            pass
        print(f"Previous audit report {last['audit_id']}  (audited on {when})")
        print(f"{last['transactions_reviewed']} transactions reviewed | "
              f"flagged: {last['flagged_count']}")
        report_path = last["report_path"] or ""
        if report_path and os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as f:
                print(f.read())
        else:
            print(f"Report file missing ({report_path or 'no path recorded'}). "
                  "Run 'audit report' to regenerate it.")
        return "ok"
    if intent == "audit-history":
        try:
            root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            fin_dir = os.path.join(root, "krypton-fin")
            if fin_dir not in sys.path:
                sys.path.insert(0, fin_dir)
            from krypton_fin.db import get_audit_history, get_connection
            conn = get_connection()
            try:
                runs = get_audit_history(conn, limit=20)
            finally:
                conn.close()
        except Exception as exc:
            debug_agent.log_error("audit-history", exc, intent=intent, payload=payload)
            print(f"Audit history failed: {exc}")
            return "ok"
        if not runs:
            print("No audits recorded yet. Run 'audit report' first.")
            return "ok"
        print(f"{len(runs)} audit run(s), newest first:")
        for r in runs:
            when = r["generated_at"]
            try:
                when = (datetime.strptime(r["generated_at"], "%Y-%m-%dT%H:%M:%SZ")
                        .strftime("%d %b %Y, %H:%M:%S UTC"))
            except (TypeError, ValueError):
                pass
            print(f"  {r['audit_id']}  audited on {when}")
            print(f"    {r['transactions_reviewed']} transactions reviewed | "
                  f"{r['safe_count']} SAFE / {r['moderate_count']} MODERATE / "
                  f"{r['high_count']} HIGH / {r['critical_count']} CRITICAL "
                  f"(flagged: {r['flagged_count']})")
            if r["email_status"]:
                print(f"    email: {r['email_status']}")
        return "ok"
    if intent == "send-mail":
        to = (payload.get("to") or "").strip()
        try:
            root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            fin_dir = os.path.join(root, "krypton-fin")
            if fin_dir not in sys.path:
                sys.path.insert(0, fin_dir)
            from krypton_fin.db import get_audit_history, get_connection, get_flagged
            conn = get_connection()
            try:
                runs = get_audit_history(conn, limit=20)
                if not runs:
                    print("No audit report to send. Run 'audit report' first.")
                    return "ok"
                print(f"{len(runs)} audit report(s):")
                for i, r in enumerate(runs, 1):
                    when = r["generated_at"]
                    try:
                        when = (datetime.strptime(r["generated_at"], "%Y-%m-%dT%H:%M:%SZ")
                                .strftime("%d %b %Y, %H:%M:%S UTC"))
                    except (TypeError, ValueError):
                        pass
                    print(f"  {i}. {r['audit_id']}  —  {when}  —  "
                          f"{r['flagged_count']} flagged")
                choice = input(
                    f"Which one? (1-{len(runs)}, or 'new' to run a fresh "
                    "audit and send that): "
                ).strip().lower()
                if choice in {"new", "n"}:
                    prompt = "audit the report"
                    try:
                        generate_report, _, get_connection, ingest_logs = _load_krypton_fin()
                        stats = ingest_logs()
                        print(f"Loaded {stats['ingested']} transaction logs.")
                        conn.close()
                        conn = get_connection()
                        print("Consolidating transaction logs and generating "
                              "audit report...")
                        results = generate_report(conn, model="deepseek",
                                                  auditor_prompt=prompt)
                    except Exception as exc:
                        debug_agent.log_error("send-mail-new", exc, intent=intent,
                                              payload=payload)
                        print(f"Audit report failed: {exc}")
                        return "ok"
                    print(f"New audit {results['audit_id']} generated.")
                    auto_email = results.get("email") or {}
                    if auto_email:
                        print(f"(Auto-dispatch to flagged parties: "
                              f"{auto_email.get('status')} — "
                              f"{auto_email.get('message')})")
                    runs = get_audit_history(conn, limit=1)
                    if not runs:
                        print("Couldn't find the report that was just generated.")
                        return "ok"
                    last = runs[0]
                elif choice.isdigit() and 1 <= int(choice) <= len(runs):
                    last = runs[int(choice) - 1]
                else:
                    print("Invalid choice. Nothing sent.")
                    return "ok"
                report_path = last["report_path"] or ""
                if not to:
                    to = input("Receiver email (or type 'all' to notify every flagged party): ").strip()
                if not to:
                    print("Receiver email is required. Nothing sent.")
                    return "ok"
                if to.lower() not in {"all", "flagged", "everyone"}:
                    if "@" not in to or "." not in to.split("@")[-1]:
                        print(f"'{to}' doesn't look like an email address. Nothing sent.")
                        return "ok"
                    if not gmail_client.is_configured():
                        print("Gmail is not configured. Fill GMAIL_ADDRESS and "
                              "GMAIL_APP_PASSWORD in google.env (or gmail.env) at the repo root.")
                        return "ok"
                    body = (f"KRYPTON audit report {last['audit_id']} "
                            f"(generated {last['generated_at']}).\n"
                            f"{last['transactions_reviewed']} transactions reviewed, "
                            f"{last['flagged_count']} flagged.\n"
                            "Full report attached.")
                    attachments = [report_path] if report_path and os.path.exists(report_path) else None
                    if not _confirm(f"Email audit report {last['audit_id']} "
                                    f"from your Gmail to {to}?"):
                        print("Canceled.")
                        return "ok"
                    result = gmail_client.send_email(
                        to, f"KRYPTON audit report {last['audit_id']}", body,
                        attachments=attachments)
                    print(result["message"])
                    return "ok"
                if not report_path or not os.path.exists(report_path):
                    print(f"Report file missing ({report_path}). Run 'audit report' again.")
                    return "ok"
                from krypton_fin.mailer import send_audit_report
                flagged = get_flagged(conn)
                results = {
                    "flagged": flagged,
                    "transactions_reviewed": last["transactions_reviewed"],
                    "tier_counts": {"SAFE": last["safe_count"],
                                    "MODERATE": last["moderate_count"],
                                    "HIGH": last["high_count"],
                                    "CRITICAL": last["critical_count"]},
                }
                with open(report_path, encoding="utf-8") as f:
                    report_text = f.read()
                if not _confirm("Send the report to ALL flagged-party contact "
                                "addresses from your Gmail?"):
                    print("Canceled.")
                    return "ok"
                email = send_audit_report(conn, results, report_text, last["audit_id"])
                print(f"Email dispatch [{email['status']}]: {email['message']}")
                for rcpt in email["recipients"]:
                    print(f"  - {rcpt}")
            finally:
                conn.close()
        except Exception as exc:
            debug_agent.log_error("send-mail", exc, intent=intent, payload=payload)
            print(f"Send mail failed: {exc}")
        return "ok"
    if intent == "audit-report":
        prompt = payload.get("prompt") or "audit the report"
        try:
            generate_report, get_all_transactions, get_connection, ingest_logs = _load_krypton_fin()
            conn = get_connection()
            try:
                stats = ingest_logs()
                print(f"Loaded {stats['ingested']} transaction logs.")
                conn.close()
                conn = get_connection()
                print("Consolidating transaction logs and generating audit report...")
                results = generate_report(conn, model="deepseek", auditor_prompt=prompt)
            finally:
                conn.close()
        except Exception as exc:
            debug_agent.log_error("audit-report", exc, intent=intent, payload=payload)
            print(f"Audit report failed: {exc}")
            return "ok"

        counts = results["tier_counts"]
        print(f"New audit {results['audit_id']} generated just now.")
        print(f"Transactions reviewed: {results['transactions_reviewed']}")
        print(
            "Counts: "
            f"SAFE={counts['SAFE']}, "
            f"RISK/MODERATE={counts['MODERATE']}, "
            f"HIGH={counts['HIGH']}, "
            f"CRITICAL={counts['CRITICAL']}, "
            f"FLAGGED={counts['HIGH'] + counts['CRITICAL']}"
        )
        print(f"Report saved: {results['report_path']}")
        print(results["report_text"])
        return "ok"
    if intent == "debug-watch":
        debug_agent.watch_logs()
        return "ok"
    if intent == "debug-run":
        cmd = payload.get("cmd", "").strip()
        if not cmd:
            print("Usage: debug run <command>")
            return "ok"
        ae = bool(payload.get("ae"))
        llm_root = bool(payload.get("llm_root"))
        llm_model = payload.get("llm_model") or None
        show_logs = bool(payload.get("show_logs", True))
        show_metrics = bool(payload.get("show_metrics", True))
        script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ai_debugger", "main.py"))
        if not os.path.exists(script):
            print("Debugger not found. Expected: ai_debugger/main.py")
            return "ok"
        args = [sys.executable, script, "monitor", "--cmd", cmd]
        if show_logs:
            args.append("--show-logs")
        if show_metrics:
            args.append("--show-metrics")
        if ae:
            args.append("--ae")
        if llm_root:
            args.append("--llm-root-cause")
            if llm_model:
                args.extend(["--llm-model", llm_model])
        try:
            subprocess.run(args, check=False)
        except Exception as exc:
            debug_agent.log_error("debug-run", exc, intent=intent, payload=payload, command=cmd)
            print(f"Debug run failed: {exc}")
        return "ok"
    if intent == "rag-ingest":
        url = payload.get("url", "").strip()
        if not url:
            print("Usage: rag ingest <url>")
            return "ok"
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        try:
            stats = _get_rag().ingest(url)
            print(f"Learned it. Knowledge base: {stats['pages']} pages, {stats['chunks']} chunks.")
        except Exception as exc:
            debug_agent.log_error("rag-ingest", exc, intent=intent, payload=payload)
            print(f"RAG ingest failed: {exc}")
        return "ok"
    if intent == "rag-ask":
        question = payload.get("question", "").strip()
        if not question:
            print("Usage: rag ask <question>")
            return "ok"
        try:
            result = _get_rag().query(question)
        except Exception as exc:
            debug_agent.log_error("rag-ask", exc, intent=intent, payload=payload)
            print(f"RAG query failed: {exc}")
            return "ok"
        if result["answer"]:
            print(result["answer"])
            print("Sources:")
            for s in result["sources"]:
                print(f"  - {s['url']}")
        elif result["sources"]:
            print("No local LLM available - top matching passages:")
            for s in result["sources"]:
                print(f"  - ({s['score']}) {s['url']}")
                print(f"    {s['text'][:200]}")
        else:
            print("Knowledge base is empty. Teach me first: rag ingest <url>")
        return "ok"
    if intent == "rag-stats":
        _print_json(_get_rag().stats())
        return "ok"
    if intent == "workflow-status":
        # Returned directly (not "ok") so the HTTP/web chat path -- which,
        # unlike the interactive REPL, has no access to what a handler
        # print()s and would otherwise just show the literal word "ok" --
        # actually surfaces this data. See handle_text_command's docstring:
        # it returns whatever _execute_intent returns, nothing more.
        import ghostflow_bridge
        status = ghostflow_bridge.status()
        _print_json(status)
        return json.dumps(status, indent=2)
    if intent == "workflow-list":
        import ghostflow_bridge
        workflows, err = ghostflow_bridge.list_workflows()
        if err:
            text = f"Workflow automation unavailable: {err}"
        elif not workflows:
            text = "No workflows discovered yet."
        else:
            text = "\n".join(
                f"  {wf.get('id', '?')}  {wf.get('name', '(unnamed)')}" for wf in workflows
            )
        print(text)
        return text
    if intent == "workflow-run":
        import ghostflow_bridge
        workflow_id = payload.get("id", "").strip()
        if not workflow_id:
            print("Workflow id is required.")
            return "Workflow id is required."
        real = bool(payload.get("real"))
        if real:
            # Real execution can touch files/folders/commands the workflow
            # recorded, so it goes through the same OTP gate as Krypton's
            # other CRITICAL-risk actions (fs-rm, process-kill, ...) instead
            # of running unconfirmed. Look the id up first so a bogus id
            # fails fast rather than burning an OTP email on it.
            info, lookup_err = ghostflow_bridge.get_workflow(workflow_id)
            if lookup_err:
                print(lookup_err)
                return lookup_err
            if not _otp_confirm(
                f"workflow-run:{workflow_id}",
                "KRYPTON: confirm running a workflow for real",
                f"run workflow '{info['name']}' ({workflow_id}) for real -- "
                "executing its recorded file/folder/command steps, not a "
                "simulation",
                "the workflow was not run.",
            ):
                return "Workflow run cancelled."
        result, err = ghostflow_bridge.run_workflow(workflow_id, dry_run=not real)
        if err:
            text = f"Couldn't run workflow '{workflow_id}': {err}"
            print(text)
            return text
        header = (f"Workflow '{workflow_id}' executed for real:" if real else
                  f"Dry-run complete for workflow '{workflow_id}' (no changes made):")
        print(header)
        _print_json(result)
        return f"{header}\n{json.dumps(result, indent=2)}"
    if intent == "set-browser":
        name = payload.get("name", "").strip()
        if not name:
            print("Browser name is required.")
            return "ok"
        memory = unified._load_memory()
        memory["default_browser"] = name
        unified._save_memory(memory)
        print(f"Default browser set to: {name}")
        return "ok"
    if intent == "show-browser":
        memory = unified._load_memory()
        name = memory.get("default_browser")
        if not name:
            print("No default browser set.")
        else:
            print(f"Default browser: {name}")
        return "ok"
    if intent == "nlp-status":
        _print_json(intent_classifier.nlp_status())
        return "ok"
    if intent == "cpu-info":
        _print_json(arch_assistant.cpu_info())
        return "ok"
    if intent == "memory-info":
        _print_json(arch_assistant.memory_info())
        return "ok"
    if intent == "disk-info":
        _print_json(arch_assistant.disk_info("/"))
        return "ok"
    if intent == "cache-sim":
        _print_json(arch_assistant.simulate_cache())
        return "ok"
    if intent == "pipeline-sim":
        _print_json(arch_assistant.simulate_pipeline())
        return "ok"
    if intent == "run-instruction":
        instr = payload.get("instr", "").strip()
        _print_json(arch_assistant.run_instruction(instr))
        return "ok"
    if intent == "create-file":
        name = payload.get("name", "").strip()
        if not name:
            print("File name is required.")
            return "ok"
        os_actions.create_file(name)
        print(f"File created: {name}")
        return "ok"
    if intent == "create-file-content":
        name = payload.get("name", "").strip()
        content = payload.get("content", "").strip()
        if not name:
            print("File name is required.")
            return "ok"
        unified.write_file(name, content)
        print(f"File created with content: {name}")
        return "ok"
    if intent == "workflow":
        target = payload.get("target", "").strip()
        action_text = payload.get("action", "").strip()
        reason = PARENTAL_AGENT.should_block_text(f"{target} {action_text}".strip())
        if reason:
            print(PARENTAL_AGENT.block_message(reason))
            return "ok"
        result = workflow_engine.run_workflow(target, action_text)
        print(result)
        return "ok"
    if intent == "edit-file":
        path = payload.get("path", "").strip()
        if not path:
            print("File path is required.")
            return "ok"
        choice = input("Do you want to add or delete content? (add/delete): ").strip().lower()
        if choice in {"add", "a"}:
            text = input("Text to add: ")
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(text + "\n")
                print(f"Added content to: {path}")
            except PermissionError:
                print("Permission denied.")
            except Exception as exc:
                print(f"Failed to edit file: {exc}")
            return "ok"
        if choice in {"delete", "del", "d"}:
            config = gmail_client.get_config()
            if not _otp_confirm(
                f"{config['address']}:edit-file-delete:{path}",
                "KRYPTON: confirm clearing a file",
                f"permanently clear the content of {path}",
                "The file was not changed.",
            ):
                return "ok"
            try:
                unified.write_file(path, "")
                print(f"Cleared content in: {path}")
            except PermissionError:
                print("Permission denied.")
            except Exception as exc:
                print(f"Failed to clear file: {exc}")
            return "ok"
        print("Invalid choice. Use 'add' or 'delete'.")
        return "ok"
    if intent == "smart-file":
        args = payload.get("args", [])
        script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "smart_file_manager.py"))
        if not os.path.exists(script):
            print("smart_file_manager.py not found.")
            return "ok"
        try:
            subprocess.run([sys.executable, script, *args], check=False)
        except Exception as exc:
            print(f"File manager failed: {exc}")
        return "ok"
    if intent == "show-env":
        _print_json(unified.env_vars())
        return "ok"
    if intent == "cwd":
        print(f"Current directory: {unified.current_dir()}")
        return "ok"
    if intent == "chdir":
        path = payload.get("path", "").strip()
        new_dir = unified.change_dir(path)
        print(f"Changed directory to: {new_dir}")
        return "ok"
    if intent == "mkdir":
        name = payload.get("name", "").strip()
        unified.make_dir(name)
        print(f"Directory created: {name}")
        return "ok"
    if intent == "rmdir":
        name = payload.get("name", "").strip()
        unified.remove_dir(name)
        print(f"Directory removed: {name}")
        return "ok"
    if intent == "pid":
        print(f"Current process ID: {unified.process_id()}")
        return "ok"
    if intent == "meaning":
        word = payload.get("word", "").strip()
        if not word:
            print("Please provide a word to define.")
            return "ok"
        query = f"meaning of {word}"
        memory = unified._load_memory()
        browser_name = memory.get("meaning_browser")
        if not browser_name:
            browser_name = input("Which browser should I use for meanings? ").strip() or None
            if browser_name:
                memory["meaning_browser"] = browser_name
                unified._save_memory(memory)
        result = unified.open_website(query, browser_name)
        memory_manager.save_event("search", query)
        _print_json(result)
        return "ok"
    if intent == "start-agent":
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        agent_dir = os.path.join(base_dir, "automation_agent")
        controller = os.path.join(agent_dir, "controller.swift")
        if not os.path.exists(controller):
            print("Automation agent not found. Expected: automation_agent/controller.swift")
            return "ok"

    if intent == "system-info":
        _print_json(unified.get_system_info())
    elif intent == "process-list":
        _print_json(unified.list_processes())
    elif intent == "app-list":
        apps = unified.list_running_apps()
        if not apps:
            print("No running apps found.")
        else:
            print(f"{len(apps)} app(s) running:")
            for name in apps:
                print(f"  • {name}")
    elif intent == "process-start":
        cmd = payload.get("cmd", "").strip()
        if not cmd:
            print("Command is required.")
            return "ok"
        pid = unified.start_process(cmd)
        _print_json({"pid": pid})
    elif intent == "process-kill":
        pid_str = str(payload.get("pid", "")).strip()
        if not pid_str.isdigit():
            print("PID must be a number.")
            return "ok"
        pid = int(pid_str)
        config = gmail_client.get_config()
        if not _otp_confirm(
            f"{config['address']}:process-kill:{pid}",
            "KRYPTON: confirm terminating a process",
            f"terminate process {pid}",
            "The process was not terminated.",
        ):
            return "ok"
        unified.kill_process(pid)
        _print_json({"status": "terminated", "pid": pid})
    elif intent == "fs-list":
        _print_json(unified.fs_list(payload.get("path", ".")))
    elif intent == "fs-mkdir":
        path = payload.get("path", "").strip()
        if not path:
            print("Path is required.")
            return "ok"
        unified.fs_mkdir(path)
        _print_json({"status": "created", "path": path})
    elif intent == "open-project":
        path = payload.get("path", "").strip()
        if not path:
            print("Project path is required.")
            return "ok"
        result = unified.open_folder(path)
        memory_manager.save_event("project", path)
        _print_json(result)
    elif intent == "fs-rm":
        path = payload.get("path", "").strip()
        if not path:
            print("Path is required.")
            return "ok"
        script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "smart_file_manager.py"))
        if os.path.exists(script):
            subprocess.run([sys.executable, script, "delete", path], check=False)
        else:
            print("Warning: smart_file_manager.py not found — falling back to the "
                  "built-in delete (still confirms and moves to Trash; no backup option).")
            try:
                result = unified.fs_rm(path)
                _print_json(result)
            except Exception as exc:
                print(f"Error: {exc}")
    elif intent == "fs-mv":
        src = payload.get("src", "").strip()
        dst = payload.get("dst", "").strip()
        if not src or not dst:
            print("Source and destination are required.")
            return "ok"
        config = gmail_client.get_config()
        if not _otp_confirm(
            f"{config['address']}:fs-mv:{src}->{dst}",
            "KRYPTON: confirm moving a file",
            f"move '{src}' to '{dst}'",
            "The file was not moved.",
        ):
            return "ok"
        unified.fs_move(src, dst)
        _print_json({"status": "moved", "src": src, "dst": dst})
    elif intent == "fs-cp":
        src = payload.get("src", "").strip()
        dst = payload.get("dst", "").strip()
        if not src or not dst:
            print("Source and destination are required.")
            return "ok"
        config = gmail_client.get_config()
        if not _otp_confirm(
            f"{config['address']}:fs-cp:{src}->{dst}",
            "KRYPTON: confirm copying a file",
            f"copy '{src}' to '{dst}'",
            "The file was not copied.",
        ):
            return "ok"
        unified.fs_copy(src, dst)
        _print_json({"status": "copied", "src": src, "dst": dst})
    elif intent == "network-info":
        _print_json(unified.network_info())
    elif intent == "memory-warning":
        _print_json(unified.memory_warning())
    elif intent == "devices":
        _print_json(unified.list_usb_devices())
    elif intent == "external-storage":
        _print_json(unified.list_external_storage())
    elif intent == "connections":
        _print_json(unified.list_network_interfaces())
    elif intent == "open-website":
        site = payload.get("site", "").strip()
        if not site:
            print("Site is required.")
            return "ok"
        reason = PARENTAL_AGENT.should_block_text(site) or PARENTAL_AGENT.should_block_url(site)
        if reason:
            print(PARENTAL_AGENT.block_message(reason))
            return "ok"
        result = workflow_engine.run_workflow(site, "")
        memory_manager.save_event("search", site)
        print(result)
    elif intent == "youtube-play":
        query = payload.get("query", "").strip()
        if not query:
            query = input("What should I play on YouTube? ").strip()
        if not query:
            print("Query is required.")
            return "ok"
        result = workflow_engine.run_workflow("youtube", f"play {query}")
        memory_manager.save_event("search", f"youtube {query}")
        print(result)
    elif intent == "search-web":
        query = payload.get("query", "").strip()
        if not query:
            print("Query is required.")
            return "ok"
        reason = PARENTAL_AGENT.should_block_text(query)
        if reason:
            print(PARENTAL_AGENT.block_message(reason))
            return "ok"
        result = workflow_engine.run_workflow(query, "")
        memory_manager.save_event("search", query)
        print(result)
    elif intent == "open-app":
        app = payload.get("app", "").strip()
        if not app:
            print("App name is required.")
            return "ok"
        result = unified.open_app(app)
        memory_manager.save_event("app", app)
        _print_json(result)
    elif intent == "remember-shortcut":
        app = payload.get("app", "").strip()
        action = payload.get("action", "").strip() or "search"
        keys = payload.get("keys", "").strip()
        if not app or not keys:
            print("App and keys are required.")
            return "ok"
        # Normalize keys: "cmd+f" or "cmd f" -> ["cmd", "f"]
        raw = keys.replace("+", " ")
        parts = [p.strip().lower() for p in raw.split() if p.strip()]
        if not parts:
            print("Keys are required.")
            return "ok"
        memory = unified._load_memory()
        app_key = app.lower().strip()
        memory.setdefault("app_shortcuts", {}).setdefault(app_key, {})[action] = parts
        unified._save_memory(memory)
        _print_json({"status": "saved", "app": app_key, "action": action, "keys": parts})
    elif intent == "close-app":
        app = payload.get("app", "").strip()
        if not app:
            print("App name is required.")
            return "ok"
        result = unified.close_app(app)
        _print_json(result)
    elif intent == "find-file":
        query = payload.get("query", "").strip()
        if not query:
            print("Query is required.")
            return "ok"
        result = unified.find_file(query)
        _print_json(result)
    elif intent == "work-mode":
        mode = payload.get("mode", "").strip()
        if not mode:
            print("Mode is required.")
            return "ok"
        result = automation_modes.run_mode(mode)
        _print_json(result)
    elif intent == "resume-project":
        project = memory_manager.get_last_project()
        if not project:
            print("No last project found.")
            return "ok"
        result = unified.open_folder(project)
        _print_json(result)
    elif intent == "set-user":
        name = payload.get("name", "").strip()
        if not name:
            print("Name is required.")
            return "ok"
        memory_manager.save_event("user", name)
        _print_json({"status": "saved", "username": name})
    elif intent == "install-app":
        app = payload.get("app", "").strip()
        if not app:
            app = input("App name: ").strip()
        if not app:
            print("App name is required.")
            return "ok"

        print("Choose install source:")
        print("1. Homebrew (best for most apps)")
        print("2. DMG file (you already downloaded)")
        print("3. PKG file (you already downloaded)")
        print("4. App Store (best for Apple apps)")
        source = input("Source (1/2/3/4): ").strip()
        brew_cask = False

        if source == "1":
            is_gui = input("Is this a GUI app? (y/n): ").strip().lower()
            brew_cask = is_gui in {"y", "yes"}
            info = unified._brew_info(app)
            print("\nReview:")
            print(f"Method: Homebrew {'cask' if brew_cask else 'formula'}")
            print(f"App: {app}")
            if info["dependencies"]:
                print("Dependencies:")
                for dep in info["dependencies"]:
                    print(f"- {dep}")
            else:
                print("Dependencies: unknown (brew info not available)")
            confirm = input("\nProceed with install? (y/n): ").strip().lower()
            if confirm not in {"y", "yes"}:
                print("Canceled.")
                return "ok"
            result = unified.install_app("homebrew", app_name=app, brew_cask=brew_cask)
            _print_json(result)
            if result.get("status") == "error" and result.get("suggestions"):
                print("\nDid you mean one of these casks?")
                for s in result["suggestions"]:
                    print(f"- {s}")
                retry = input("Install one of these now? (enter name or press Enter to cancel): ").strip()
                if retry:
                    retry_result = unified.install_app("homebrew", app_name=retry, brew_cask=True)
                    _print_json(retry_result)
                else:
                    print("You can retry with: install <cask-name>")
            elif result.get("status") == "error":
                print("Tip: try `brew search --cask <name>` to find the exact cask.")
        elif source == "2":
            path = input("DMG file path: ").strip()
            print("\nReview:")
            print("Method: DMG installer")
            print(f"Path: {path}")
            print("Note: This will open the installer UI.")
            confirm = input("\nProceed to open installer? (y/n): ").strip().lower()
            if confirm not in {"y", "yes"}:
                print("Canceled.")
                return "ok"
            result = unified.install_app("dmg", installer_path=path)
            _print_json(result)
        elif source == "3":
            path = input("PKG file path: ").strip()
            print("\nReview:")
            print("Method: PKG installer")
            print(f"Path: {path}")
            print("Note: This will open the installer UI.")
            confirm = input("\nProceed to open installer? (y/n): ").strip().lower()
            if confirm not in {"y", "yes"}:
                print("Canceled.")
                return "ok"
            result = unified.install_app("pkg", installer_path=path)
            _print_json(result)
        elif source == "4":
            print("\nReview:")
            print("Method: App Store")
            print(f"App: {app}")
            print("Note: This will open the App Store search.")
            confirm = input("\nProceed to open App Store? (y/n): ").strip().lower()
            if confirm not in {"y", "yes"}:
                print("Canceled.")
                return "ok"
            result = unified.install_app("appstore", app_name=app)
            _print_json(result)
        else:
            print("Invalid source.")
    elif intent == "uninstall-app":
        app = payload.get("app", "").strip()
        if not app:
            app = input("App name to remove: ").strip()
        if not app:
            print("App name is required.")
            return "ok"
        preview = unified._find_app_paths(app)
        print("\nReview (safe uninstall):")
        if preview:
            print("App bundle(s) to move to Trash:")
            for path in preview:
                print(f"- {path}")
        else:
            print("App not found in /Applications or ~/Applications.")
        print("Note: This does not delete your user data or caches.")
        confirm = input("\nProceed with uninstall? (y/n): ").strip().lower()
        if confirm not in {"y", "yes"}:
            print("Canceled.")
            return "ok"
        result = unified.uninstall_app_safe(app)
        _print_json(result)
    elif intent == "jobs":
        return "jobs"
    else:
        print("I didn't understand that. Try 'help'.")

    return "ok"


def _map_intent(classified):
    intent = classified["intent"]
    params = classified["parameters"]
    if intent == "OPEN_APP":
        return {"intent": "open-app", "parameters": {"app": params.get("app", "")}}
    if intent == "CLOSE_APP":
        return {"intent": "close-app", "parameters": {"app": params.get("app", "")}}
    if intent == "SEARCH_WEB":
        return {"intent": "search-web", "parameters": {"query": params.get("query", "")}}
    if intent == "FIND_FILE":
        return {"intent": "find-file", "parameters": {"query": params.get("query", "")}}
    if intent == "WORK_MODE":
        return {"intent": "work-mode", "parameters": {"mode": params.get("mode", "")}}
    if intent == "RUN_MODEL":
        return {"intent": "run-model", "parameters": {"model": params.get("model", "")}}
    return {"intent": "help", "parameters": {}}


SESSION_SUMMARY_PROMPT = """You are summarizing a KRYPTON assistant session.
Below is the raw list of commands run this session and their outcomes.
Write a short summary in plain English prose (3-6 sentences, or a few bullet
points if that reads better) describing what was actually done and
accomplished — do not just repeat the raw command list back verbatim.
Always write the summary in English, even if some of the commands below
were typed in another language. If a command failed or errored, mention
that. If nothing meaningful happened, say so in one line.

COMMANDS:
{digest}

SUMMARY:"""


SESSION_SUMMARY_MODELS = ("gemma4:latest", "deepseek-r1:latest")


def _ollama_run(model, prompt, timeout=180):
    """One completion via Ollama's local HTTP API (not the `ollama run`
    CLI). The CLI is built for interactive terminal display: as tokens
    stream in, it rewrites already-printed words in place to keep lines
    wrapped correctly, and those in-place rewrites land in captured
    stdout as literal duplicated word fragments (e.g. "temp\\ntemporary
    deactivation") — no amount of regex cleanup on the captured text can
    safely undo that after the fact, since the duplication is baked into
    the byte stream itself, not just wrapped in stripped-away ANSI
    escape codes. The HTTP API instead returns the model's plain final
    text in one JSON payload, so this returns exactly what the model
    produced. Reasoning models like deepseek-r1 still prefix that text
    with a <think>...</think> block over the API, so that's stripped
    below. Returns (text, error)."""
    import llm as _llm
    if not _llm.LLM_ENABLED:
        return None, "LLM disabled (set KRYPTON_LLM_ENABLED=1 to enable)"
    payload = json.dumps({
        "model": model, "prompt": prompt, "stream": False,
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
    text = re.sub(r"<think>.*?</think>", "", data.get("response") or "", flags=re.S).strip()
    # Some models echo the prompt's own "SUMMARY:" cue before continuing.
    text = re.sub(r"^\s*SUMMARY:\s*", "", text, flags=re.I).strip()
    return (text, None) if text else (None, f"{model} returned no text.")


def _llm_session_summary(session_log):
    """Turn the raw session log into a natural-language English summary.

    Splits the log roughly in half and summarizes each half concurrently
    on a different local model (SESSION_SUMMARY_MODELS) instead of
    pushing the whole session through one model — keeps the per-call
    prompt smaller and spreads the load across both models rather than
    piling a long session onto whichever one is resolved first.

    Falls back to a single model over the whole log for short sessions
    (not worth splitting), and to whichever half succeeded if only one
    model was installed/available. Returns None only if no model could
    produce a summary for any half — callers fall back to the raw
    activity list in that case.
    """
    if not session_log:
        return None

    def _digest(entries):
        return "\n".join(f"- {e['command']} -> {e['result']}" for e in entries)

    mid = (len(session_log) + 1) // 2
    halves = [h for h in (session_log[:mid], session_log[mid:]) if h]

    if len(halves) == 1:
        model = llm._resolve_installed(SESSION_SUMMARY_MODELS[0])
        if model is None:
            return None
        prompt = SESSION_SUMMARY_PROMPT.format(digest=_digest(halves[0]))
        text, _err = _ollama_run(model, prompt)
        return text

    jobs = []
    for i, half in enumerate(halves):
        model = llm._resolve_installed(SESSION_SUMMARY_MODELS[i])
        if model is not None:
            jobs.append((i, model, SESSION_SUMMARY_PROMPT.format(digest=_digest(half))))
    if not jobs:
        return None

    import concurrent.futures

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futures = {ex.submit(_ollama_run, model, prompt): i for i, model, prompt in jobs}
        for future in concurrent.futures.as_completed(futures):
            i = futures[future]
            text, _err = future.result()
            results[i] = text

    if results.get(0) and results.get(1):
        return f"Earlier in the session:\n{results[0]}\n\nLater in the session:\n{results[1]}"
    return results.get(0) or results.get(1)


def _send_session_summary(session_log, session_start):
    """Best-effort: email an English summary of the just-finished session
    to the configured Gmail address. Never raises — a failed summary must
    not take down session exit."""
    config = gmail_client.get_config()
    if not (config["address"] and config["password"]):
        return

    duration_min = (time.time() - session_start) / 60
    header = (f"KRYPTON session summary\n"
              f"Duration: {duration_min:.1f} min | Commands run: {len(session_log)}\n")

    if not session_log:
        body = header + "\nNo commands were run this session."
    else:
        summary_text = _llm_session_summary(session_log)
        if summary_text:
            body = header + "\n" + summary_text
        else:
            lines = [header, "(local summarizer unavailable — raw activity below)", ""]
            for entry in session_log:
                when = datetime.fromtimestamp(entry["at"]).strftime("%H:%M:%S")
                lines.append(f"[{when}] {entry['command']} -> {entry['result']}")
            body = "\n".join(lines)

    try:
        result = gmail_client.send_email(config["address"], "KRYPTON session summary", body)
        if result.get("status") == "ok":
            print(f"Session summary emailed to {config['address']}.")
        else:
            print(f"(Note: session summary email failed to send: {result.get('message')})")
    except Exception as exc:
        print(f"(Note: session summary email failed to send: {exc})")


def _interactive():
    print("I am Krypton, what is your command?")
    jobs = {}
    job_counter = 0
    jobs_lock = threading.Lock()
    PARENTAL_AGENT.start_watcher()
    parental_control.warn_if_blocklist_degraded()
    ai_brain.regenerate()  # no-op unless a week has passed since the last write
    import gmail_todo_scanner
    gmail_todo_scanner.start_background_daily_scan()
    session_log = []
    session_start = time.time()

    def _run_job(job_id, intent, payload):
        try:
            _execute_intent(intent, payload)
            status = "done"
        except Exception as exc:
            status = f"error: {exc}"
            debug_agent.log_error("background", exc, intent=intent, payload=payload)
        with jobs_lock:
            jobs[job_id]["status"] = status
            jobs[job_id]["ended_at"] = time.time()

    try:
        while True:
            user_input = input("\nKRYPTON > ").strip()
            if not user_input:
                continue

            if user_input.lower() in ("voice", "listen"):
                try:
                    print("Listening... (speak now, pause when you're done)")
                    heard = voice_input.listen_once(
                        on_partial=lambda t: print(f"\r  ...{t}", end="", flush=True)
                    )
                    print()
                except voice_input.VoiceUnavailable as exc:
                    print(str(exc))
                    continue
                if not heard:
                    print("Didn't catch that.")
                    continue
                print(f"Heard: {heard}")
                user_input = heard
            elif user_input.lower() in ("voice loop", "voice mode"):
                def _dispatch(text):
                    reason = PARENTAL_AGENT.should_block_text(text)
                    if reason:
                        print(PARENTAL_AGENT.block_message(reason))
                        return
                    result = handle_text_command(text)
                    if result is not None:
                        print(result)
                try:
                    voice_input.listen_loop(_dispatch)
                except voice_input.VoiceUnavailable as exc:
                    print(str(exc))
                continue

            block_reason = PARENTAL_AGENT.should_block_text(user_input)
            if block_reason:
                print(PARENTAL_AGENT.block_message(block_reason))
                continue
            # Continuous mode: "continuous 5: command1; command2"
            if user_input.lower().startswith("continuous "):
                try:
                    header, body = user_input.split(":", 1)
                    interval = float(header.replace("continuous", "").strip())
                    cmds, par = _split_commands(body.strip())
                    if not cmds:
                        print("No commands to run in continuous mode.")
                        continue
                    with jobs_lock:
                        job_counter += 1
                        job_id = job_counter
                        jobs[job_id] = {
                            "status": "running",
                            "command": f"continuous {interval}s: {body.strip()}",
                            "started_at": time.time(),
                            "ended_at": None,
                        }
                    def _loop():
                        while True:
                            for cmd in cmds:
                                reason = PARENTAL_AGENT.should_block_text(cmd)
                                if reason:
                                    print(PARENTAL_AGENT.block_message(reason))
                                    continue
                                intent, payload = _parse_intent(cmd)
                                if intent == "unknown":
                                    learned = _lookup_learned(cmd)
                                    if learned:
                                        intent, payload = learned
                                    else:
                                        classified = intent_classifier.classify(cmd)
                                        if classified["intent"] and classified["confidence"] >= 0.55:
                                            mapped = _map_intent(classified)
                                            intent = mapped["intent"]
                                            payload = mapped["parameters"]
                                _execute_intent(intent, payload, command=cmd)
                            time.sleep(interval)
                    thread = threading.Thread(target=_loop, daemon=True)
                    thread.start()
                    print(f"Started continuous job #{job_id} every {interval}s")
                    session_log.append({
                        "at": time.time(), "command": user_input,
                        "result": f"continuous job #{job_id} started",
                    })
                    continue
                except Exception:
                    print("Usage: continuous <seconds>: command1; command2")
                    continue
            commands, parallel = _split_commands(user_input)

            if len(commands) == 1:
                intent, payload = _parse_intent(commands[0])
                if intent == "background":
                    inner = payload.get("command", "")
                    if not inner:
                        print("Background command is required.")
                        continue
                    inner_intent, inner_payload = _parse_intent(inner)
                    if inner_intent == "unknown":
                        resolved = _auto_resolve(inner)
                        if resolved:
                            inner_intent, inner_payload, _ = resolved
                        else:
                            taught = _ask_user_to_teach(inner)
                            if taught:
                                inner_intent, inner_payload = taught
                    with jobs_lock:
                        job_counter += 1
                        job_id = job_counter
                        jobs[job_id] = {
                            "status": "running",
                            "command": inner,
                            "started_at": time.time(),
                            "ended_at": None,
                        }
                    thread = threading.Thread(
                        target=_run_job, args=(job_id, inner_intent, inner_payload), daemon=True
                    )
                    thread.start()
                    print(f"Started background job #{job_id}: {inner}")
                    session_log.append({
                        "at": time.time(), "command": inner,
                        "result": f"background job #{job_id} started",
                    })
                    continue
            try:
                intents = []
                for cmd in commands:
                    reason = PARENTAL_AGENT.should_block_text(cmd)
                    if reason:
                        print(PARENTAL_AGENT.block_message(reason))
                        continue
                    intent, payload = _parse_intent(cmd)
                    acc = 1.0
                    if intent == "unknown":
                        # Try to understand it automatically (learned alias,
                        # classifier, then the local LLM for typos/paraphrasing)
                        # before ever asking the human to teach it.
                        resolved = _auto_resolve(cmd)
                        if resolved:
                            intent, payload, source = resolved
                            acc = 2.0 if source == "learned" else 0.6
                        else:
                            taught = _ask_user_to_teach(cmd)
                            if taught:
                                intent, payload = taught
                                acc = 2.0  # "learned" source, printed distinctly below
                            else:
                                intent = "unknown"
                    intents.append((intent, payload, acc))

                if parallel and len(intents) > 1:
                    confirm_actions = {"fs-mv", "fs-cp", "fs-rm", "install-app", "uninstall-app"}
                    if any(i in confirm_actions for i, _, _ in intents):
                        parallel = False

                if parallel and len(intents) > 1:
                    threads = []
                    for intent, payload, acc in intents:
                        t = threading.Thread(target=_execute_intent, args=(intent, payload))
                        t.start()
                        threads.append(t)
                    for t in threads:
                        t.join()
                    session_log.append({
                        "at": time.time(), "command": user_input,
                        "result": f"{len(intents)} commands run in parallel",
                    })
                    continue

                for intent, payload, acc in intents:
                    start = time.perf_counter()
                    result = _execute_intent(intent, payload, command=user_input)
                    duration = time.perf_counter() - start
                    if acc >= 2.0:
                        source = "learned"
                    elif acc >= 1.0:
                        source = "rule"
                    else:
                        source = f"model ({acc:.2f})"
                    try:
                        print(f"Parse: {source} | Time: {duration:.3f}s")
                    except BrokenPipeError:
                        pass
                    session_log.append({
                        "at": time.time(), "command": user_input,
                        "result": str(result) if result not in (None, "ok") else "done",
                    })
                    if result == "exit":
                        return
                    if result == "jobs":
                        with jobs_lock:
                            if not jobs:
                                print("No background jobs.")
                            else:
                                for job_id, info in jobs.items():
                                    print(f"#{job_id} {info['status']} - {info['command']}")
            except Exception as exc:
                print(f"Error: {exc}")
                session_log.append({
                    "at": time.time(), "command": user_input, "result": f"error: {exc}",
                })
    except KeyboardInterrupt:
        print("\nInterrupted.")
    finally:
        _send_session_summary(session_log, session_start)


def handle_text_command(text, confirm_llm=True):
    """Run `text` through the same parse/resolve/execute pipeline the
    terminal REPL uses. `confirm_llm=False` is for callers with no
    interactive stdin of their own to answer prompts on (e.g. the MCP
    server's run_commands tool): it skips both `_auto_resolve`'s "Run
    this?" confirmation and `_ask_user_to_teach`'s "what does this
    mean?" prompt, since either `input()` call would otherwise block
    forever, or -- worse, for a stdio-framed protocol like MCP -- read
    and consume whatever the caller sends *next* as if it were the
    answer, silently corrupting an unrelated request. With it False, an
    unresolved command just returns a message instead of asking."""
    commands, parallel = _split_commands(text)
    intents = []
    for cmd in commands:
        reason = PARENTAL_AGENT.should_block_text(cmd)
        if reason:
            return PARENTAL_AGENT.block_message(reason)
        intent, payload = _parse_intent(cmd)
        if intent == "unknown":
            resolved = _auto_resolve(cmd, confirm_llm=confirm_llm)
            if resolved:
                intent, payload, source = resolved
                if intent == "noop" and source == "declined":
                    return "Skipped."
            elif confirm_llm:
                taught = _ask_user_to_teach(cmd)
                if taught:
                    intent, payload = taught
            else:
                unmatched_commands.log_miss(cmd)
                return (f"I don't understand {cmd!r} yet. Say it in the "
                        f"terminal once (`krypton`) to teach it.")
        intents.append((intent, payload))

    results = []
    for intent, payload in intents:
        result = _execute_intent(intent, payload)
        if result == "exit":
            results.append("Bye.")
            continue
        results.append(result)
    return results[0] if len(results) == 1 else results


def main():
    parser = argparse.ArgumentParser(
        prog="krypton",
        description="Unified OS-agnostic CLI (macOS first, then Linux, then Windows).",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("system-info", help="Show unified system info JSON")
    sub.add_parser("process-list", help="List running processes")

    proc_start = sub.add_parser("process-start", help="Start a process")
    proc_start.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run")

    proc_kill = sub.add_parser("process-kill", help="Terminate a process")
    proc_kill.add_argument("pid", type=int, help="Process ID")

    fs_list = sub.add_parser("fs-list", help="List a directory")
    fs_list.add_argument("path", nargs="?", default=".")

    fs_mkdir = sub.add_parser("fs-mkdir", help="Create a directory")
    fs_mkdir.add_argument("path")

    fs_rm = sub.add_parser("fs-rm", help="Remove a file or directory")
    fs_rm.add_argument("path")

    fs_move = sub.add_parser("fs-mv", help="Move a file or directory")
    fs_move.add_argument("src")
    fs_move.add_argument("dst")

    fs_copy = sub.add_parser("fs-cp", help="Copy a file or directory")
    fs_copy.add_argument("src")
    fs_copy.add_argument("dst")

    sub.add_parser("network-info", help="Show basic network info")
    open_site = sub.add_parser("open-website", help="Open a website with memory")
    open_site.add_argument("site", help="Site or query to open")
    open_site.add_argument("--browser", help="Preferred browser name")

    daemon_p = sub.add_parser("daemon", help="Control the persistent voice daemon (start|stop|status|logs)")
    daemon_p.add_argument("daemon_args", nargs=argparse.REMAINDER,
                           help="start|stop|status|logs [options]")

    args = parser.parse_args()

    if args.command is None:
        _interactive()
        return

    try:
        if args.command == "system-info":
            _print_json(unified.get_system_info())
        elif args.command == "process-list":
            _print_json(unified.list_processes())
        elif args.command == "process-start":
            if not args.cmd:
                raise ValueError("process-start requires a command")
            pid = unified.start_process(args.cmd)
            _print_json({"pid": pid})
        elif args.command == "process-kill":
            unified.kill_process(args.pid)
            _print_json({"status": "terminated", "pid": args.pid})
        elif args.command == "fs-list":
            _print_json(unified.fs_list(args.path))
        elif args.command == "fs-mkdir":
            unified.fs_mkdir(args.path)
            _print_json({"status": "created", "path": args.path})
        elif args.command == "fs-rm":
            # This subcommand path is non-interactive by design (scripting/
            # automation use, like fs-mv/fs-cp below) — confirm=False keeps
            # that contract. Trash-not-permanent-delete still applies
            # unconditionally regardless of confirm.
            result = unified.fs_rm(args.path, confirm=False)
            _print_json(result)
        elif args.command == "fs-mv":
            unified.fs_move(args.src, args.dst)
            _print_json({"status": "moved", "src": args.src, "dst": args.dst})
        elif args.command == "fs-cp":
            unified.fs_copy(args.src, args.dst)
            _print_json({"status": "copied", "src": args.src, "dst": args.dst})
        elif args.command == "network-info":
            _print_json(unified.network_info())
        elif args.command == "open-website":
            result = unified.open_website(args.site, args.browser)
            _print_json(result)
        elif args.command == "daemon":
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
            from krypton_daemon.cli import main as _daemon_cli_main
            sys.exit(_daemon_cli_main(args.daemon_args))
        else:
            raise ValueError("Unknown command")
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        pass
    finally:
        # stdout may have closed underneath us at any point (piped into
        # `head`, reader exited early, etc.) — once a pipe breaks, every
        # later write to it fails the same way, including the flush
        # Python's own interpreter shutdown does. If that's still broken
        # here, redirect fd 1 to /dev/null first so shutdown's flush hits
        # a fd that always succeeds, instead of printing its own
        # "Exception ignored on flushing sys.stdout" warning.
        # https://docs.python.org/3/library/signal.html#note-on-sigpipe
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
