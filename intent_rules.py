"""Intent parsing rules for the KRYPTON terminal.

Pure functions extracted from main.py so they can be unit-tested without
importing the heavy automation stack. Only `re` is needed at import time;
aios_unified is loaded lazily inside _parse_intent when required.
"""

import re


def _normalize_space(text):
    return re.sub(r"\s+", " ", text).strip()


def _normalize_open_compound(text):
    t = text.strip()
    if t.lower().startswith("opwn "):
        return "open " + t[5:].strip()
    if t.lower().startswith("open") and not t.lower().startswith("open "):
        # Handle inputs like "OpenChatGPT" -> "open chatgpt"
        return "open " + t[4:].strip()
    return t


_TODO_AT_RE = re.compile(
    r"(?i)^(.*?)\s+(?:at|by)\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s*$")
_TODO_IN_RE = re.compile(
    r"(?i)^(.*?)\s+in\s+(\d+(?:\.\d+)?\s*(?:h|hr|hrs|hour|hours|m|min|mins|"
    r"minute|minutes|s|sec|secs|second|seconds))\s*$")


def _split_todo_time(text):
    """'buy milk at 7:30 pm' -> ('buy milk', 'at', '7:30 pm')
    'buy milk in 20 minutes' -> ('buy milk', 'in', '20 minutes')
    'buy milk' -> ('buy milk', None, None)
    Anchored to a strict time/duration shape at the tail so ordinary task
    text containing "at"/"in" (e.g. "look at the report") isn't mistaken
    for a due time."""
    m = _TODO_AT_RE.match(text)
    if m and m.group(1).strip():
        return m.group(1).strip(), "at", m.group(2).strip()
    m = _TODO_IN_RE.match(text)
    if m and m.group(1).strip():
        return m.group(1).strip(), "in", m.group(2).strip()
    return text.strip(), None, None


_HOURS_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")


def _parse_hours_list(spec):
    """'48, 24, 2 hours' / '48h 24h 2h' -> [48.0, 24.0, 2.0]; None if no
    numbers are found."""
    nums = [float(x) for x in _HOURS_NUM_RE.findall(spec or "")]
    return nums or None


def _split_commands(text):
    t = _normalize_open_compound(text.strip())
    parallel = False
    if " simultaneously" in t.lower() or " at the same time" in t.lower():
        parallel = True
        t = re.sub(r"\s+(simultaneously|at the same time)\s*", " ", t, flags=re.I).strip()

    if ";" in t:
        parts = [p.strip() for p in t.split(";") if p.strip()]
        return parts, parallel

    if " then " in t.lower():
        parts = [p.strip() for p in re.split(r"\s+then\s+", t, flags=re.I) if p.strip()]
        if len(parts) > 1:
            return parts, parallel

    if " and " in t.lower():
        # Only split on "and" if it looks like multiple commands (multiple verbs)
        verb_hits = sum(1 for v in ["open", "list", "show", "start", "kill", "copy", "move", "create", "remove"] if v in t.lower())
        if verb_hits >= 2:
            parts = [p.strip() for p in re.split(r"\s+and\s+", t, flags=re.I) if p.strip()]
            if len(parts) > 1:
                return parts, parallel

    return [t], parallel


_TRACKPAD_WORD = r"(?:track\s*pad|touch\s*pad|mouse\s*pad|cursor|pointer)"
_KEYBOARD_WORD = r"(?:keyboard(?:\s+repeat)?|key\s*repeat|typing\s+repeat)"
_SPEED_WORD = r"(?:speed|sensitivity|tracking(?:\s+speed)?|repeat(?:\s+rate)?|rate)"
_UP_VERBS = r"(?:increase|raise|boost|speed\s+up|turn\s+up)"
_DOWN_VERBS = r"(?:decrease|reduce|lower|slow\s+down|turn\s+down)"


def _parse_input_setting(t):
    """Trackpad speed / keyboard key-repeat commands. `t` is lowercased,
    space-normalized input. Returns an intent tuple or None."""
    for device, intent in ((_TRACKPAD_WORD, "trackpad-speed"),
                           (_KEYBOARD_WORD, "keyboard-speed")):
        # "keyboard" alone needs a speed/repeat word ("set keyboard to fast"
        # is too vague); the trackpad words are unambiguous on their own.
        needs_speed = intent == "keyboard-speed"
        opt_speed = rf"(?:\s+{_SPEED_WORD})?"
        subject = rf"(?:the\s+)?(?:my\s+)?{device}"
        if re.match(rf"^(?:show|what\s+is|what's|check|get)?\s*{subject}{opt_speed}\??$", t) \
                and (not needs_speed or re.search(_SPEED_WORD, t)):
            return ("input-status", {})
        if re.match(rf"^{_UP_VERBS}\s+{subject}{opt_speed}$", t) or \
                re.match(rf"^(?:make\s+)?{subject}{opt_speed}\s+faster$", t):
            return (intent, {"level": "up"})
        if re.match(rf"^{_DOWN_VERBS}\s+{subject}{opt_speed}$", t) or \
                re.match(rf"^(?:make\s+)?{subject}{opt_speed}\s+slower$", t):
            return (intent, {"level": "down"})
        m = re.match(rf"^(?:set|change|put|make|adjust)?\s*{subject}{opt_speed}"
                     r"\s+(?:to\s+|at\s+|as\s+)?(?:level\s+)?([\w.]+)$", t)
        if m and (not needs_speed or re.search(_SPEED_WORD, t)):
            return (intent, {"level": m.group(1)})
    if t in {"input settings", "show input settings", "trackpad and keyboard settings",
             "keyboard and trackpad settings"}:
        return ("input-status", {})
    return None


def _parse_intent(text):
    raw = _normalize_space(text)
    t = raw.lower()
    if t in {"exit", "quit", "bye"}:
        return ("exit", {})
    if t in {"help", "menu", "options"}:
        return ("help", {})
    # "run X in the background" / "list background jobs" -- checked this
    # early because X is often itself a recognized command (cpu info,
    # system info, disk usage...) whose own check further down would
    # otherwise steal the match and run it in the foreground instead.
    if re.search(r"(?i)\b(?:background|running)\s+jobs\b", t):
        return ("jobs", {})
    m = re.search(r"(?i)\b(?:run|execute|start|put)?\s*(.+?)\s+in\s+the\s+background\b", raw)
    if m and m.group(1).strip():
        return ("background", {"command": _clean_tail(m.group(1))})
    if t.startswith("meaning of "):
        return ("meaning", {"word": t.replace("meaning of ", "", 1).strip()})
    if t.startswith("what is meaning of "):
        return ("meaning", {"word": t.replace("what is meaning of ", "", 1).strip()})
    if t.startswith("my name is "):
        return ("set-user", {"name": t.replace("my name is ", "", 1).strip()})
    if t in {"secure mode status", "secure status", "parental status", "parental control status"}:
        return ("parental-status", {})
    if t in {"secure mode on", "secure on", "parental on", "parental control on"}:
        return ("parental-on", {})
    m = re.match(
        r"(?i)^(?:secure\s+mode|secure|parental(?:\s+control)?)\s+off\s+for\s+(.+)$",
        raw)
    if m:
        return ("parental-off-timed", {"duration": m.group(1).strip()})
    if t in {"secure mode off", "secure off", "parental off", "parental control off"}:
        return ("parental-off", {})
    if t in {"debug report", "debugging report"}:
        return ("debug-report", {})
    # learned command aliases
    if t in {"list learned commands", "show learned commands", "learned commands"}:
        return ("alias-list", {})
    m = re.match(r"(?i)^forget\s+command\s+(.+)$", raw)
    if m:
        return ("alias-forget", {"text": m.group(1).strip()})
    # verb variety + quoted text ("delete the command "X""), checked before
    # the generic remove/delete-file rules further down so a quoted taught
    # command doesn't get mistaken for a file path
    m = re.search(
        r'(?i)\b(?:forget|delete|remove)\b\s+(?:the\s+)?command\s+"([^"]+)"', raw)
    if m:
        return ("alias-forget", {"text": m.group(1).strip()})
    if t in {"update ai brain", "regenerate ai brain", "refresh ai brain"}:
        return ("brain-update", {})
    if t in {"ai brain status", "brain status"}:
        return ("brain-status", {})
    # timers / alarms / stopwatch
    if t in {"list timers", "show timers", "active timers", "timers"}:
        return ("timer-list", {})
    m = re.match(r"(?i)^cancel\s+(?:timer|alarm)\s+(\d+)$", t)
    if m:
        return ("timer-cancel", {"id": int(m.group(1))})
    m = re.match(
        r"(?i)^(?:set\s+|start\s+)?(?:an?\s+)?alarm\s+(?:for\s+|at\s+)?(.+)$", raw)
    if m:
        return ("alarm-set", {"time": m.group(1).strip()})
    m = re.match(
        r"(?i)^(?:set\s+|start\s+)?(?:an?\s+)?timer\s+(?:for\s+)?(.+)$", raw)
    if m:
        return ("timer-set", {"duration": m.group(1).strip()})
    if t in {"start stopwatch", "stopwatch start"}:
        return ("stopwatch-start", {})
    if t in {"stop stopwatch", "stopwatch stop", "pause stopwatch"}:
        return ("stopwatch-stop", {})
    if t in {"reset stopwatch", "stopwatch reset"}:
        return ("stopwatch-reset", {})
    if t in {"lap", "stopwatch lap", "lap stopwatch"}:
        return ("stopwatch-lap", {})
    if t in {"stopwatch", "stopwatch status", "show stopwatch"}:
        return ("stopwatch-status", {})
    # trackpad speed / keyboard repeat (input_settings.py)
    hit = _parse_input_setting(t)
    if hit:
        return hit
    # to-do list / reminders (due-time notification handled by todo_tools +
    # clock_tools, the same in-process timer mechanism alarms use)
    if t in {"list todos", "show todos", "todos", "todo list", "show my todos",
             "list my todos", "my todos"}:
        return ("todo-list", {})
    m = re.match(r"(?i)^(?:complete|finish|done\s+with|done)\s+todo\s+(\d+)$", t)
    if m:
        return ("todo-complete", {"id": int(m.group(1))})
    m = re.match(r"(?i)^(?:remove|delete|cancel)\s+todo\s+(\d+)$", t)
    if m:
        return ("todo-remove", {"id": int(m.group(1))})
    # These specific to-do phrases must be checked before the generic
    # todo-add catch-all just below -- "todo reminder settings" and
    # "todo reminders" both start with the bare "todo " prefix that
    # catch-all also matches, so it would otherwise steal them as the
    # to-do text "reminder settings" / "reminders".
    if t in {"todo reminder settings", "show reminder settings", "reminder settings",
             "show todo reminders", "todo reminders"}:
        return ("todo-reminder-settings", {})
    # Loose form: a query verb anywhere near "(default/todo) reminder(s)
    # settings/offsets/are", so wrapped phrasing ("Could you check my todo
    # reminder settings?", "see what my default reminders are") still
    # resolves -- the exact-phrase set above only ever caught the bare form.
    if re.search(
        r"(?i)\b(?:check|see|show|review|look\s+at|view|what(?:'s|\s+are))\b.*?"
        r"(?:default\s+)?(?:to-?do\s+)?reminders?\s+(?:settings|offsets|are)\b",
        raw,
    ):
        return ("todo-reminder-settings", {})
    # Loose+anchored in one: re.search catches both "set reminders to X"
    # at the start of input and the same phrase embedded in a longer
    # sentence; the verb/noun alternations cover "update the reminder
    # offsets to X" / "change reminder times to X" too, not just "set".
    m = re.search(
        r"(?i)\b(?:set|change|update)\b\s+(?:the\s+)?(?:default\s+)?(?:to-?do\s+)?"
        r"reminders?(?:\s+(?:offsets?|times?))?\s+to\s+(.+)$", raw)
    if m:
        return ("todo-set-reminders", {"spec": _clean_tail(m.group(1))})
    if t in {"scan gmail for todos", "scan gmail for to-dos", "update todos from gmail",
             "update to-dos from gmail", "check gmail for deadlines",
             "check gmail for todos", "gmail todo scan", "gmail to-do scan"}:
        return ("todo-gmail-scan", {})
    # Loose form: a scan-ish verb plus, anywhere after it in either order,
    # both a mail-source word (gmail/inbox/email) and a task word
    # (deadline/submission date/todo) -- covers "update my todos from
    # gmail", "look for new deadlines in gmail", "pull deadlines out of my
    # inbox", etc. that the exact-phrase set above never matched. Guarded
    # against "saying" -- that's the signature of composing a gmail-message
    # ("send a gmail to X saying the deadline is extended"), where "deadline"
    # is message content, not a scan request, and would otherwise get
    # misrouted here instead of to gmail-message.
    if not re.search(r"(?i)\bsaying\b", raw) and re.search(
        r"(?i)\b(?:scan|check|look\s+(?:for|through)|pull|update)\b"
        r"(?=.*(?:gmail|inbox|email))"
        r"(?=.*(?:deadlines?|submission\s+dates?|to-?dos?))",
        raw,
    ):
        return ("todo-gmail-scan", {})
    m = re.match(
        r"(?i)^(?:add\s+(?:a\s+)?to-?do|new\s+to-?do|to-?do|remind\s+me\s+to)\s+(.+)$",
        raw)
    if m:
        task, mode, when = _split_todo_time(m.group(1).strip())
        return ("todo-add", {"text": task, "mode": mode, "when": when})
    # Loose/embedded to-do & reminder phrasing -- re.search (not anchored)
    # so these also match wrapped in politeness/question/voice-style/slang
    # framing ("Could you please make a note to X?", "Hey Krypton, mark
    # todo 6 as done."). Kept together here, ahead of the generic "list "
    # (fs-list), "delete "/"remove " (fs-rm), and "add X to Y" (smart-file)
    # catch-alls further down, which would otherwise steal these phrasings
    # (e.g. "list active todos" as fs-list path "active todos", or "add a
    # reminder to X" as a smart-file append with path "X" and text "a
    # reminder").
    m = re.search(
        r"(?i)\b(?:cancel|remove|delete|drop)\b\s+(?:the\s+)?todo\s+"
        r"(?:number\s+|#\s*)?(\d+)", raw)
    if m:
        return ("todo-remove", {"id": int(m.group(1))})
    m = re.search(
        r"(?i)\b(?:complete|finish|mark|check\s+off)\b\s+(?:the\s+)?todo\s+"
        r"(?:number\s+|#\s*)?(\d+)\b(?:\s+as\s+(?:done|complete|finished))?",
        raw)
    if m:
        return ("todo-complete", {"id": int(m.group(1))})
    if re.search(r"(?i)\bto-?dos?\b", t) and re.search(r"(?i)\b(?:list|show)\b", t):
        return ("todo-list", {})
    m = re.search(
        r"(?i)\b(?:add|create)\b\s+(?:a\s+)?to-?do\s+(?:item\s+)?"
        r"(?:for\s+|to\s+)?(.+)$", raw)
    if m:
        task, mode, when = _split_todo_time(_clean_tail(m.group(1)))
        return ("todo-add", {"text": task, "mode": mode, "when": when})
    m = re.search(r"(?i)\bremind\s+me\s+to\s+(.+)$", raw)
    if m:
        task, mode, when = _split_todo_time(_clean_tail(m.group(1)))
        return ("todo-add", {"text": task, "mode": mode, "when": when})
    m = re.search(
        r"(?i)\b(?:make|jot down|write down|create)\s+(?:a\s+)?note\s+"
        r"(?:to|that)\s+(.+)$", raw)
    if m:
        task, mode, when = _split_todo_time(_clean_tail(m.group(1)))
        return ("todo-add", {"text": task, "mode": mode, "when": when})
    m = re.search(r"(?i)\bnote\s+down\s+(?:that\s+)?(.+)$", raw)
    if m:
        task, mode, when = _split_todo_time(_clean_tail(m.group(1)))
        return ("todo-add", {"text": task, "mode": mode, "when": when})
    m = re.search(
        r"(?i)\b(?:add|set)\s+(?:a\s+)?reminder\s+(?:to|for)\s+(.+)$", raw)
    if m:
        task, mode, when = _split_todo_time(_clean_tail(m.group(1)))
        return ("todo-add", {"text": task, "mode": mode, "when": when})
    if (
        re.search(r"\b(?:previous|last|past|earlier|old)\b.*\baudit(?:ing)?s?\b.*\breport\b", t)
        or re.search(r"\baudit(?:ing)?s?\b.*\breport\b.*\b(?:previous|last|past|earlier|old)\b", t)
    ):
        return ("audit-last-report", {})
    if (
        re.search(r"\baudit(?:ing)?s?\b.*\bhistor(?:y|ies)\b", t)
        or re.search(r"\b(?:previous|past|earlier)\b.*\baudit(?:ing)?s?\b", t)
    ):
        return ("audit-history", {})
    m = re.match(r"(?i)^(?:send\s+)?whatsapp\s+(?:message\s+)?(?:to\s+)?(.+?)\s*:\s*(.+)$", raw)
    if m:
        return ("whatsapp-message", {"chat": m.group(1).strip(),
                                     "message": m.group(2).strip()})
    m = re.match(r"(?i)^(?:send\s+)?(?:a\s+)?(?:whatsapp\s+message|message)\s+(?:to\s+)?(.+?)\s+on\s+whatsapp$", raw)
    if not m:
        m = re.match(r"(?i)^send\s+(?:a\s+)?whatsapp\s+(?:message\s+)?to\s+(.+)$", raw)
    if not m:
        # 'whatsapp <chat>' without a colon: use the rest as the chat name
        # and ask for the message, instead of falling into the app-typing
        # fallback that dumps the whole command into WhatsApp's search box.
        m = re.match(r"(?i)^(?:send\s+)?whatsapp\s+(.+)$", raw)
    if m:
        return ("whatsapp-message", {"chat": m.group(1).strip(), "message": ""})
    # send file <name> : <email>  (colon syntax, like 'gmail addr: msg')
    m = re.match(
        r"(?i)^(?:send|email|mail|share)\s+(?:the\s+)?file\s+(.+?)\s*:\s*(\S+@\S+)$",
        raw,
    )
    if m:
        return ("share-file", {"path": m.group(1).strip(), "channel": "gmail",
                               "to": m.group(2).strip()})
    m = re.match(
        r"(?i)^(?:send|email|mail|share)\s+(?:the\s+)?file\s+(.+?)"
        r"(?:\s+via\s+(gmail|email|mail|drive|google\s+drive|gdrive|whatsapp(?:\s+web)?))?"
        r"(?:\s+to\s+(.+?))?$",
        raw,
    )
    if m:
        return ("share-file", {"path": m.group(1).strip(),
                               "channel": (m.group(2) or "gmail").strip(),
                               "to": (m.group(3) or "").strip()})
    m = re.match(r"(?i)^(?:send|email|mail)\s+(\S+\.[A-Za-z0-9]+)\s+to\s+(\S+@\S+)$", raw)
    if m:
        return ("share-file", {"path": m.group(1), "channel": "gmail",
                               "to": m.group(2).strip()})
    # gmail someone@x.com: hello  |  send email to someone@x.com: hello
    m = re.match(r"(?i)^(?:send\s+)?(?:gmail|email|mail)\s+(?:to\s+)?(\S+@\S+)\s*:\s*(.+)$", raw)
    if m:
        return ("gmail-message", {"to": m.group(1).strip(),
                                  "message": m.group(2).strip()})
    m = re.match(r"(?i)^(?:send\s+)?gmail\s+(?:to\s+)?(\S+@\S+)$", raw)
    if m:
        return ("gmail-message", {"to": m.group(1).strip(), "message": ""})
    # summarize gmail  |  scrape gmail and summarize  |  summarize last 20 emails
    m = re.match(
        r"(?i)^(?:scrape\s+(?:my\s+)?gmail\s+and\s+)?summari[sz]e\s+"
        r"(?:my\s+)?(?:last\s+(\d+)\s+)?(?:gmail|emails?|mails?|inbox)"
        r"(?:\s+(?:messages|inbox))?$", t)
    if m or t in {"gmail summary", "mail summary", "email summary",
                  "inbox summary"}:
        limit = int(m.group(1)) if m and m.group(1) else 10
        return ("gmail-summary", {"limit": limit})
    # download from gmail  |  download mail attachments
    if re.match(r"(?i)^download\s+(?:from\s+)?(?:gmail|mail|email)(?:\s+attachments?)?$", t) \
            or re.match(r"(?i)^download\s+attachments?$", t):
        return ("gmail-download", {})
    # linked apps/sites (Google account connections) -- revoke checked
    # first since both mention "connections"/"websites" and a wrapped
    # "please remove connections 1,3,5" must not be read as a plain listing
    m = re.search(
        r"(?i)\b(?:remove|delete|disconnect|revoke|drop)\s+connections?\s+"
        r"(?:number\s+|#\s*)?(.+)$", raw)
    if m:
        return ("gmail-connections-revoke", {"serials": _clean_tail(m.group(1))})
    if t in {"list connected websites", "list linked websites", "gmail connections",
             "linked apps", "list linked apps", "connected apps", "connected websites",
             "show connected websites", "which websites are linked to gmail",
             "linked websites"} or re.search(r"(?i)\bconnected\s+websites?\b", t):
        return ("gmail-connections-list", {})
    # drive login | login to drive | connect drive -- checked before the
    # generic " open " substring rule further down, and before
    # download/upload-from-drive so verb choice (not position) decides
    if re.match(r"(?i)^(?:drive\s+login|log\s*in\s+(?:to\s+)?(?:google\s+)?drive|login\s+(?:to\s+)?(?:google\s+)?drive|connect\s+(?:google\s+)?drive)$", t) \
            or re.search(
                r"(?i)\b(?:connect(?:\s+to)?|access|sign\s*(?:in|into)|log\s*(?:in|into)|open)\b"
                r".*\bgoogle\s+drive\b", t):
        return ("drive-login", {})
    # download <name> from drive  |  download from drive <name>
    m = re.match(r"(?i)^download\s+(.+?)\s+from\s+(?:google\s+)?drive$", raw)
    if not m:
        m = re.match(r"(?i)^download\s+from\s+(?:google\s+)?drive\s+(.+)$", raw)
    if m:
        return ("drive-download", {"name": m.group(1).strip()})
    # upload <file> to drive
    m = re.match(r"(?i)^upload\s+(.+?)\s+to\s+(?:google\s+)?drive$", raw)
    if m:
        return ("share-file", {"path": m.group(1).strip(), "channel": "drive",
                               "to": ""})
    m = re.match(
        r"(?i)^(?:send|resend|email|mail)\s+(?:the\s+|a\s+)?"
        r"(?:mails?|emails?|audit\s+report|audit|report)"
        r"(?:\s+to\s+(\S+@\S+))?$",
        raw,
    )
    if m:
        return ("send-mail", {"to": (m.group(1) or "").strip()})
    if (
        t in {"audit", "audit report", "audit the report", "generate audit report", "run audit report"}
        or re.search(r"\baudit(?:ing)?\b.*\breport\b", t)
        or re.search(r"\breport\b.*\baudit(?:ing)?\b", t)
    ):
        return ("audit-report", {"prompt": raw})
    if t in {"debug watch", "watch debug"}:
        return ("debug-watch", {})
    if t.startswith("debug run ") or t.startswith("debug monitor ") or (t.startswith("debug ") and t not in {"debug report", "debugging report", "debug watch", "watch debug"}):
        raw_cmd = raw
        lower_cmd = raw.lower()
        if lower_cmd.startswith("debug run "):
            rest = raw_cmd[len("debug run "):].strip()
        elif lower_cmd.startswith("debug monitor "):
            rest = raw_cmd[len("debug monitor "):].strip()
        else:
            rest = raw_cmd[len("debug "):].strip()
        ae = False
        show_logs = True
        show_metrics = True
        llm_root = False
        llm_model = None
        # simple flags in the natural language command
        if " --ae" in lower_cmd or " with ae" in lower_cmd or " with anomaly" in lower_cmd:
            ae = True
            rest = re.sub(r"(--ae|with ae|with anomaly)", "", rest, flags=re.I).strip()
        if " with llm" in lower_cmd or " llm root" in lower_cmd or " root cause" in lower_cmd:
            llm_root = True
            rest = re.sub(r"(with llm|llm root|root cause)", "", rest, flags=re.I).strip()
        # Optional model selection: "model=qwen2.5:7b" or "model qwen2.5:7b"
        m = re.search(r"\bmodel\s*[:=]\s*([^\s]+)", rest, flags=re.I)
        if not m:
            m = re.search(r"\bmodel\s+([^\s]+)", rest, flags=re.I)
        if m:
            llm_model = m.group(1).strip()
            rest = re.sub(r"\bmodel\s*[:=]?\s*[^\s]+", "", rest, flags=re.I).strip()
        if " quiet" in lower_cmd or " silent" in lower_cmd:
            show_logs = False
            show_metrics = False
            rest = re.sub(r"(quiet|silent)", "", rest, flags=re.I).strip()
        return ("debug-run", {"cmd": rest, "ae": ae, "show_logs": show_logs, "show_metrics": show_metrics, "llm_root": llm_root, "llm_model": llm_model})
    if t.startswith("rag ingest ") or t.startswith("learn website "):
        url = raw.split(" ", 2)[2].strip()
        return ("rag-ingest", {"url": url})
    if t.startswith("rag ask "):
        return ("rag-ask", {"question": raw[len("rag ask "):].strip()})
    if t.startswith("ask docs "):
        return ("rag-ask", {"question": raw[len("ask docs "):].strip()})
    if t in {"rag stats", "rag status"}:
        return ("rag-stats", {})
    if t.startswith("set browser "):
        return ("set-browser", {"name": t.replace("set browser ", "", 1).strip()})
    if t == "show browser":
        return ("show-browser", {})
    if t.startswith("secure write "):
        name, rest = t.replace("secure write ", "", 1).split(" and ", 1) if " and " in t else (t.replace("secure write ", "", 1), "")
        return ("secure-write", {"path": name.strip(), "content": rest.strip()})
    if t.startswith("secure read "):
        return ("secure-read", {"path": t.replace("secure read ", "", 1).strip()})
    if t.startswith("secure encrypt "):
        return ("secure-encrypt", {"path": t.replace("secure encrypt ", "", 1).strip()})
    if t.startswith("secure decrypt "):
        return ("secure-decrypt", {"path": t.replace("secure decrypt ", "", 1).strip()})
    if t in {"nlp status", "show nlp status"}:
        return ("nlp-status", {})
    if "environment" in t or "env vars" in t:
        return ("show-env", {})
    if "cpu info" in t or "check cpu" in t or t == "cpu":
        return ("cpu-info", {})
    if "ram" in t or "memory usage" in t or "check memory" in t:
        return ("memory-info", {})
    if "disk usage" in t or "check disk" in t or "storage" in t:
        return ("disk-info", {})
    if t in {"current directory", "pwd", "where am i"}:
        return ("cwd", {})
    if t.startswith("change directory to "):
        return ("chdir", {"path": t.replace("change directory to ", "", 1).strip()})
    if t.startswith("make directory "):
        return ("mkdir", {"name": t.replace("make directory ", "", 1).strip()})
    if t.startswith("remove directory "):
        return ("rmdir", {"name": t.replace("remove directory ", "", 1).strip()})
    if "show process id" in t or t == "pid":
        return ("pid", {})
    if "simulate cache" in t:
        return ("cache-sim", {})
    if "simulate pipeline" in t:
        return ("pipeline-sim", {})
    if t.startswith("run instruction "):
        return ("run-instruction", {"instr": t.replace("run instruction ", "", 1).strip()})
    if t.startswith("create file ") and " and " in t:
        name, rest = t.replace("create file ", "", 1).split(" and ", 1)
        return ("create-file-content", {"name": name.strip(), "content": rest.strip()})
    if t.startswith("create file "):
        return ("create-file", {"name": t.replace("create file ", "", 1).strip()})
    m = re.match(r"(?i)^add\s+(.+)\s+to\s+(.+)$", raw)
    if m:
        text = m.group(1).strip()
        path = m.group(2).strip()
        if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
            text = text[1:-1]
        return ("smart-file", {"args": ["append", path, text]})
    m = re.match(r"(?i)^display\s+file\s+(.+)$", raw)
    if m:
        path = m.group(1).strip()
        return ("smart-file", {"args": ["read", path]})
    # "list/show/display the files in <path>" -- checked before both the
    # single-file "display X" rule right below (which would otherwise read
    # "the files in D:\Backup" as one filename to open) and the generic
    # "list " catch-all further down (which would read it as fs-list on
    # the literal string "files in D:\Backup" instead of parsing out the
    # path)
    m = re.match(
        r"(?i)^(?:list|show|display)\s+(?:all\s+)?(?:the\s+)?files?\s+"
        r"(?:in|at|from)\s+(.+)$", raw)
    if m:
        return ("fs-list", {"path": _clean_tail(m.group(1))})
    # ditto for timers, the RAG stats, running processes, and learned
    # commands: each has its own "list "/"display " phrasing that the
    # generic fs-list "list " / smart-file "display " catch-alls below
    # would otherwise swallow before these more specific rules ever run
    m = re.search(r"(?i)\bcancel\b\s+(?:the\s+)?timer\s+(?:number\s+|#\s*)?(\d+)", raw)
    if m:
        return ("timer-cancel", {"id": int(m.group(1))})
    if re.search(r"(?i)\btimers?\b", t) and re.search(
            r"(?i)\b(?:list|show|running|active|every|all)\b", t):
        return ("timer-list", {})
    if re.search(r"(?i)\blearned\s+commands?\b", t):
        return ("alias-list", {})
    # "list running apps" would otherwise be fs-list on a folder named
    # "running apps"; "open apps" only mid-sentence so "open apps folder"
    # style requests at the start are left to the open-* rules.
    if re.search(r"(?i)\b(?:running|active)\s+(?:apps|applications)\b", t) \
            or re.search(r"(?i)\b(?:apps|applications)\s+(?:that\s+)?(?:are\s+)?(?:running|open)\b", t) \
            or re.search(r"(?i)\b(?:list|show|which|what)\b.*\bopen\s+(?:apps|applications)\b", t):
        return ("app-list", {})
    if "devices" in t or "usb" in t:
        return ("devices", {})
    if "connections" in t or "interfaces" in t:
        return ("connections", {})
    if re.search(r"(?i)\b(?:ai\s+)?brain\b.*\b(?:status|doing|holding\s+up)\b", t):
        return ("brain-status", {})
    if "system info" in t or t == "system":
        return ("system-info", {})
    if "network info" in t or t == "network":
        return ("network-info", {})
    # GhostFlow-backed workflow automation (learned/discovered workflows, not
    # the bare "workflow" intent above which runs a fixed open-app/site
    # macro) -- checked before the generic "list "/fs-list catch-all further
    # down for the same shadowing reason as the rag/timer checks here.
    if re.search(r"(?i)\bworkflow\s+(?:automation\s+)?status\b", t) or re.search(
        r"(?i)\bstatus\s+of\s+(?:my\s+)?workflows?\b", t
    ):
        return ("workflow-status", {})
    if re.search(r"(?i)\b(?:list|show)\b.*\b(?:discovered|learned|automated)?\s*workflows\b", t):
        return ("workflow-list", {})
    # "run workflow X" alone stays a dry run (real=False) -- executing a
    # discovered workflow's recorded file/folder/command steps for real is
    # CRITICAL-risk, so it only happens when the phrasing explicitly asks
    # for that (checked first so these more specific patterns aren't
    # shadowed by the plain one below).
    m = re.search(r"(?i)\b(?:really|actually)\s+run\s+workflow\s+(\S+)", raw)
    if m:
        return ("workflow-run", {"id": _clean_tail(m.group(1)), "real": True})
    m = re.search(r"(?i)\brun\s+workflow\s+(\S+)\s+(?:for\s+real|live|really)\b", raw)
    if m:
        return ("workflow-run", {"id": _clean_tail(m.group(1)), "real": True})
    m = re.search(r"(?i)\brun\s+workflow\s+(\S+)", raw)
    if m:
        return ("workflow-run", {"id": _clean_tail(m.group(1)), "real": False})
    if re.search(r"(?i)\brag\s+stats?\b", t):
        return ("rag-stats", {})
    if re.search(r"(?i)\brunning\s+processes?\b", t) \
            or re.search(r"(?i)\bprocess(?:es)?\s+list\b", t) \
            or re.search(r"(?i)\blist\s+(?:of\s+)?(?:all\s+)?process(?:es)?\b", t):
        return ("process-list", {})
    m = re.match(r"(?i)^display\s+(.+)$", raw)
    if m:
        path = m.group(1).strip()
        return ("smart-file", {"args": ["read", path]})
    m = re.match(r"(?i)^share\s+(.+?)\s+via\s+(.+)$", raw)
    if m:
        path = m.group(1).strip()
        channel = m.group(2).strip()
        return ("share-file", {"path": path, "channel": channel})
    m = re.match(r"(?i)^edit\s+(.+)\s+to\s+(.+)$", raw)
    if m:
        path = m.group(2).strip()
        return ("edit-file", {"path": path})
    m = re.match(r"(?i)^edit\s+(.+)$", raw)
    if m:
        path = m.group(1).strip()
        return ("edit-file", {"path": path})
    if t.startswith("file ") or t.startswith("fm ") or t.startswith("sfm ") or t.startswith("smart file "):
        if t.startswith("file "):
            rest = raw[5:]
        elif t.startswith("fm "):
            rest = raw[3:]
        elif t.startswith("sfm "):
            rest = raw[4:]
        else:
            rest = raw[11:]
        args = shlex.split(rest)
        return ("smart-file", {"args": args})
    if t.startswith("open ") and " and " in t:
        parts = t.split(" and ", 1)
        target = parts[0].replace("open ", "").strip()
        action_text = parts[1].strip()
        return ("workflow", {"target": target, "action": action_text})

    if "process list" in t or t == "processes":
        return ("process-list", {})
    if t.startswith("start process "):
        return ("process-start", {"cmd": t.replace("start process ", "", 1)})
    if t.startswith("kill process "):
        pid_str = t.replace("kill process ", "", 1).strip()
        return ("process-kill", {"pid": pid_str})
    if t.startswith("ist files") or t.startswith("lst files") or t.startswith("lsit files"):
        return ("fs-list", {"path": "."})
    if t.startswith("list files") or t.startswith("list ") or t.startswith("ls"):
        if t.startswith("list files"):
            path = t[len("list files"):].strip()
        elif t.startswith("list "):
            path = t[len("list "):].strip()
        elif t.startswith("ls "):
            path = t[len("ls "):].strip()
        else:
            path = t[len("ls"):].strip()
        return ("fs-list", {"path": path or "."})
    if t.startswith("create folder "):
        return ("fs-mkdir", {"path": t.replace("create folder ", "", 1).strip()})
    if t.startswith("open project "):
        return ("open-project", {"path": t.replace("open project ", "", 1).strip()})
    if t.startswith("delete file "):
        path = t.replace("delete file ", "", 1).strip()
        return ("fs-rm", {"path": path})
    if t.startswith("remove file "):
        path = t.replace("remove file ", "", 1).strip()
        return ("fs-rm", {"path": path})
    if t.startswith("remove ") or t.startswith("delete "):
        path = t.replace("remove ", "", 1).replace("delete ", "", 1).strip()
        return ("fs-rm", {"path": path})
    if t.startswith("move "):
        rest = t.replace("move ", "", 1).strip()
        parts = rest.split(" to ")
        if len(parts) == 2:
            return ("fs-mv", {"src": parts[0].strip(), "dst": parts[1].strip()})
    if t.startswith("copy "):
        rest = t.replace("copy ", "", 1).strip()
        parts = rest.split(" to ")
        if len(parts) == 2:
            return ("fs-cp", {"src": parts[0].strip(), "dst": parts[1].strip()})
    if "memory" in t and "warning" in t:
        return ("memory-warning", {})
    if "external storage" in t or "external disk" in t:
        return ("external-storage", {})
    if t == "jobs":
        return ("jobs", {})
    if t.startswith("background "):
        return ("background", {"command": t.replace("background ", "", 1).strip()})
    if t.startswith("install "):
        app = _clean_tail(t.replace("install ", "", 1))
        return ("install-app", {"app": app})
    if t.startswith("uninstall "):
        app = _clean_tail(t.replace("uninstall ", "", 1))
        return ("uninstall-app", {"app": app})
    if t.startswith("delete app "):
        app = _clean_tail(t.replace("delete app ", "", 1))
        return ("uninstall-app", {"app": app})
    # Workflow: "open X and do Y" (e.g., "open youtube and play x", "open pages app and type hello")
    if t.startswith("open "):
        # Split on " and " / " then " (first occurrence only)
        for sep in [" and ", " then "]:
            if sep in t:
                left, right = t.split(sep, 1)
                target = left.replace("open ", "", 1).strip()
                action = right.strip()
                if target and action:
                    return ("workflow", {"target": target, "action": action})
    if t.startswith("open app "):
        app = t.replace("open app ", "", 1).strip()
        return ("open-app", {"app": app})
    if t.startswith("close app ") or t.startswith("quit app "):
        app = t.replace("close app ", "", 1).replace("quit app ", "", 1).strip()
        return ("close-app", {"app": app})
    if t.startswith("open ") and t.endswith(" app"):
        app = t.replace("open ", "", 1).replace(" app", "", 1).strip()
        return ("open-app", {"app": app})
    if t.startswith("remember shortcut ") or t.startswith("learn shortcut "):
        phrase = "remember shortcut " if t.startswith("remember shortcut ") else "learn shortcut "
        body = t.replace(phrase, "", 1).strip()
        if body.startswith("for "):
            body = body.replace("for ", "", 1).strip()
        if ":" in body:
            left, right = body.split(":", 1)
            left = left.strip()
            keys = right.strip()
            if " " in left:
                app, action = left.split(" ", 1)
            elif ":" in left:
                app, action = left.split(":", 1)
            else:
                app, action = left, "search"
            return ("remember-shortcut", {"app": app.strip(), "action": action.strip(), "keys": keys})
    if "youtube" in t and ("play" in t or "songs" in t or "song" in t):
        query = t.replace("open", "").replace("youtube", "").replace("play", "").strip()
        return ("youtube-play", {"query": query})
    if t.startswith("open "):
        site = t.replace("open ", "", 1).strip()
        if site.startswith("up "):
            site = site[3:].strip()
        site = _clean_tail(site)
        # If this matches an installed app, open the app instead of a web search.
        try:
            import aios_unified as unified
            if unified._find_app_paths(site, include_system=True):
                return ("open-app", {"app": site})
        except Exception:
            pass
        return ("open-website", {"site": site})
    if " open " in t and "app" not in t and "application" not in t:
        site = t.split(" open ", 1)[1].strip()
        if site.startswith("up "):
            site = site[3:].strip()
        site = _clean_tail(site)
        if site:
            try:
                import aios_unified as unified
                if unified._find_app_paths(site, include_system=True):
                    return ("open-app", {"app": site})
            except Exception:
                pass
            return ("open-website", {"site": site})
    if t.startswith("search "):
        return ("search-web", {"query": t.replace("search ", "", 1).strip()})
    if t.startswith("find file "):
        return ("find-file", {"query": t.replace("find file ", "", 1).strip()})
    if "continue my work" in t or "resume project" in t:
        return ("resume-project", {})

    if t.startswith("http://") or t.startswith("https://"):
        return ("open-website", {"site": t})
    if "." in t and " " not in t:
        return ("open-website", {"site": t})

    broad = _broad_fallback(raw, t)
    if broad:
        return broad

    return ("unknown", {})


_TRAILING_FILLER = re.compile(
    r"(?i)[\s,.!?]*\b(please|kindly|now|right away|right now|real quick|"
    r"instantly|immediately|for me|thanks|thank you|asap|at once|"
    r"straight away|without delay|for real|no cap|fr\s*fr|say less|"
    r"k|pl0x|plz|rn)\b[\s,.!?]*$"
)


def _clean_tail(s):
    """Strip trailing politeness/urgency filler and punctuation picked up
    when a broad-fallback regex captures 'the rest of the sentence' as a
    parameter (app name, filename, query, duration, ...)."""
    s = (s or "").strip()
    prev = None
    while prev != s:
        prev = s
        s = _TRAILING_FILLER.sub("", s).strip()
    return s.strip(" ,.!?\"'")


def _broad_fallback(raw, t):
    """Last-resort, tolerant matching for the same intents the rules above
    already handle -- tried only after every narrower/anchored rule above
    has failed, so it can never shadow or change behavior for anything that
    already matched. Where the specific rules above require the command to
    start with an exact verb ("kill process ", "install ", "set alarm "),
    these use `re.search` with verb synonyms so wrapper text (politeness,
    questions, negation, urgency, filler) and reordering don't break the
    match -- the same tolerance the working `"cpu info" in t`-style checks
    above already get from being substring checks instead of anchored ones.
    """
    # secure mode off for <duration> (verb variety: pause/disable/deactivate,
    # not just "turn off"; checked before the plain on/off/status fallback
    # below so a duration clause doesn't get swallowed as a bare "off")
    m = re.search(
        r"(?i)\b(?:turn\s+off|disable|pause|deactivate)\b\s+secure\s+mode\s+"
        r"for\s+(.+)$", raw)
    if m:
        return ("parental-off-timed", {"duration": _clean_tail(m.group(1))})
    if re.search(r"(?i)\bsecure\s+mode\b.*\bstatus\b", t):
        return ("parental-status", {})
    if re.search(r"(?i)\b(?:turn\s+on|enable|activate)\b.*\bsecure\s+mode\b", t) \
            or re.search(r"(?i)\bsecure\s+mode\b.*\bon\b", t):
        return ("parental-on", {})
    if re.search(r"(?i)\b(?:turn\s+off|disable|pause|deactivate)\b.*\bsecure\s+mode\b", t) \
            or re.search(r"(?i)\bsecure\s+mode\b.*\boff\b", t):
        return ("parental-off", {})

    # stopwatch (lap/reset/stop checked before the start default)
    if "stopwatch" in t:
        if re.search(r"(?i)\blap\b", t):
            return ("stopwatch-lap", {})
        if re.search(r"(?i)\breset\b", t):
            return ("stopwatch-reset", {})
        if re.search(r"(?i)\bstop\b", t):
            return ("stopwatch-stop", {})
        return ("stopwatch-start", {})

    # AI brain update (status is checked earlier, in the hoisted cluster
    # above, before update so "brain status" phrasings don't get read as
    # a rebuild request)
    if re.search(r"(?i)\b(?:update|rebuild|refresh|retrain|re-?sync)\b.*\bbrain\b", t):
        return ("brain-update", {})

    # rag ingest / ask / stats
    m = re.search(r"(?i)\bingest\b\s+(?:the\s+)?url\s+(\S+)", raw)
    if m:
        return ("rag-ingest", {"url": _clean_tail(m.group(1))})
    m = re.search(r"(?i)\bask\b\s+(?:the\s+)?rag\s+system\b\s*[:\-]?\s*(.+)$", raw)
    if m:
        return ("rag-ask", {"question": _clean_tail(m.group(1))})
    if re.search(r"(?i)\brag\s+stats?\b", t):
        return ("rag-stats", {})

    # google drive download / upload (login itself is handled up in
    # _parse_intent proper, before the generic " open " substring rule)
    m = re.search(r"(?i)\b(?:download|pull|fetch|grab)\b\s+(\S+)\s+from\s+drive\b", raw)
    if m:
        return ("drive-download", {"name": _clean_tail(m.group(1))})
    m = re.search(r"(?i)\b(?:upload|push|send\s+up|throw)\b\s+(\S+)\s+(?:over\s+)?to\s+drive\b", raw)
    if m:
        return ("share-file", {"path": _clean_tail(m.group(1)), "channel": "drive", "to": ""})
    if re.search(r"(?i)\b(?:download|pull|fetch|bring\s+down|grab)\b.*\battachment.*\bgmail\b", t):
        return ("gmail-download", {})
    if re.search(
        r"(?i)\b(?:brief\s+me\s+on|summary\s+of|summarize|summarise|recap|sum\s+up)\b.*"
        r"\b(?:gmail|inbox|emails?|mails?)\b", t,
    ):
        return ("gmail-summary", {"limit": 10})

    # gmail message: "send a/an gmail/email/mail to X saying Y" (no colon)
    m = re.search(r"(?i)\b(?:gmail|email|mail)\b.*?\bto\s+(\S+@\S+)\s+saying\s+(.+)$", raw)
    if m:
        return ("gmail-message", {"to": m.group(1).strip(),
                                   "message": _clean_tail(m.group(2))})

    # process list / kill
    if re.search(r"(?i)\brunning\s+processes?\b", t) \
            or re.search(r"(?i)\bprocess(?:es)?\s+list\b", t) \
            or re.search(r"(?i)\blist\s+(?:of\s+)?(?:all\s+)?process(?:es)?\b", t):
        return ("process-list", {})
    m = re.search(r"(?i)\b(?:kill|stop|terminate|end)\b\s+(?:the\s+)?process\s+(\S+)", raw)
    if m:
        return ("process-kill", {"pid": _clean_tail(m.group(1))})

    # create file
    m = re.search(
        r"(?i)\b(?:create|make|add)\b\s+(?:me\s+|us\s+)?(?:a\s+)?file\s+"
        r"(?:named|called)\s+(\S+)", raw)
    if m:
        return ("create-file", {"name": _clean_tail(m.group(1))})

    # secure encrypt/decrypt/read (write is deliberately not covered here:
    # plain "write to X" is too ambiguous with the open-ended file-editing
    # commands to guess a payload for)
    m = re.search(r"(?i)\bdecrypt\b\s+(?:the\s+)?(?:file\s+)?(\S+)", raw)
    if m:
        return ("secure-decrypt", {"path": _clean_tail(m.group(1))})
    m = re.search(r"(?i)\bencrypt\b\s+(?:the\s+)?(?:file\s+)?(\S+)", raw)
    if m:
        return ("secure-encrypt", {"path": _clean_tail(m.group(1))})
    m = re.search(r"(?i)\bsecurely\s+read\s+(?:the\s+)?(?:file\s+)?(\S+)", raw) or re.search(
        r"(?i)\bread\s+(?:the\s+)?(?:file\s+)?(\S+)\s+securely\b", raw)
    if m:
        return ("secure-read", {"path": _clean_tail(m.group(1))})
    m = re.search(r"(?i)\bsecurely\s+write\s+to\s+(\S+)", raw)
    if m:
        return ("secure-write", {"path": _clean_tail(m.group(1)), "content": ""})

    # files in a directory
    m = re.search(
        r"(?i)\b(?:list|show|display)\b\s+(?:all\s+)?(?:the\s+)?files?\s+"
        r"(?:in|at|from)\s+(.+)$", raw)
    if m:
        return ("fs-list", {"path": _clean_tail(m.group(1))})

    # timers / alarms (cancel/list checked before set: "cancel timer 5"
    # would otherwise never match a set/start/create verb and fall through)
    m = re.search(r"(?i)\bcancel\b\s+(?:the\s+)?timer\s+(?:number\s+|#\s*)?(\d+)", raw)
    if m:
        return ("timer-cancel", {"id": int(m.group(1))})
    if re.search(r"(?i)\b(?:running|active|all)\s+timers\b", t) \
            or re.search(r"(?i)\btimers\b.*\b(?:list|running|active|show)\b", t):
        return ("timer-list", {})
    m = re.search(
        r"(?i)\b(?:set|start|create)\b\s+(?:up\s+)?(?:an?\s+)?timer\s+"
        r"(?:for\s+)?(.+)$", raw)
    if m:
        return ("timer-set", {"duration": _clean_tail(m.group(1))})
    m = re.search(
        r"(?i)\b(?:set|start|create|schedule)\b\s+(?:up\s+)?(?:an?\s+)?alarm\s+"
        r"(?:for\s+|at\s+)?(.+)$", raw)
    if m:
        return ("alarm-set", {"time": _clean_tail(m.group(1))})

    # send file <name> to <email> (verb variety incl. "forward")
    m = re.search(
        r"(?i)\b(?:send|forward|email|mail|share)\b\s+(?:the\s+)?file\s+"
        r"(\S+)\s+to\s+(\S+@\S+)", raw)
    if m:
        return ("share-file", {"path": _clean_tail(m.group(1)), "channel": "gmail",
                               "to": m.group(2).strip()})
    # share <file> via <channel>
    m = re.search(
        r"(?i)\b(?:share|send|forward)\b\s+(\S+\.\w+)\s+via\s+"
        r"(gmail|drive|whatsapp)\b", raw)
    if m:
        return ("share-file", {"path": _clean_tail(m.group(1)),
                               "channel": m.group(2).lower()})

    # install / uninstall (checked in this order since "uninstall" only
    # matches \binstall\b's word boundary if checked second, but keeping
    # uninstall first is clearer and avoids relying on that)
    m = re.search(r"(?i)\buninstall\b\s+(.+)$", raw)
    if m:
        return ("uninstall-app", {"app": _clean_tail(m.group(1))})
    m = re.search(r"(?i)\binstall\b\s+(.+)$", raw)
    if m:
        return ("install-app", {"app": _clean_tail(m.group(1))})

    # generic "send mail"/"send an email" (checked after the more specific
    # gmail-message and share-file patterns above, so a phrase with a
    # message body or filename never gets flattened into a bare send-mail)
    m = re.search(r"(?i)\b(?:send|forward|email|mail)\b\s+(?:an?\s+)?(?:email|mail)\b"
                  r"(?:\s+to\s+(\S+@\S+))?", raw)
    if m:
        return ("send-mail", {"to": (m.group(1) or "").strip()})

    # search the web (checked after the specific "find file " rule above)
    m = re.search(r"(?i)\b(?:search(?:\s+for)?|find|look\s+up)\b\s+(.+)$", raw)
    if m:
        return ("search-web", {"query": _clean_tail(m.group(1))})

    # open youtube and play <song> (verb variety beyond play/song)
    if "youtube" in t and ("play" in t or "song" in t or "put on" in t
                            or "listen to" in t or "blast" in t):
        query = re.sub(r"(?i)\b(?:play|put\s+on|listen\s+to|blast|on\s+youtube|youtube)\b", "", raw)
        return ("youtube-play", {"query": _clean_tail(query)})

    # close vs open app (close checked first: "close X" always means close,
    # while a bare "open X" is ambiguous between an app and a website, so it
    # reuses the existing installed-app lookup instead of guessing; "exit"
    # is deliberately excluded from the verb list -- it's the top-level
    # program-exit command and a bare "exit"/"quit" is already handled at
    # the very top of _parse_intent, so only "quit <something>" belongs here)
    m = re.search(r"(?i)\b(?:clos(?:e|ing)|quit)\b\s+(?:out\s+of\s+)?(.+)$", raw)
    if m:
        return ("close-app", {"app": _clean_tail(m.group(1))})
    m = re.search(r"(?i)\bopen\b\s+(?:up\s+)?(.+)$", raw)
    if m:
        site = _clean_tail(m.group(1))
        if site:
            try:
                import aios_unified as unified
                if unified._find_app_paths(site, include_system=True):
                    return ("open-app", {"app": site})
            except Exception:
                pass
            return ("open-website", {"site": site})

    return None
