"""Tier-routed alerts for real (non-dry-run) escalations and agent blocks.

Routing lives in engine_config["notifications"] ({tier: {email, sms}}) and
is edited from the control room's Settings page. Sends through the same
backend/gmail_client.py and backend/sms_client.py every other Krypton alert
uses, to the configured owner address/number only. Rate-limited per tier so
a burst of blocked agent calls can't turn into a burst of mail.
"""

from __future__ import annotations

import sys
import threading
import time

from krypton_core import engine_config

_MIN_INTERVAL = 60.0
_last_sent: dict[str, float] = {}
_lock = threading.Lock()


def _send(verdict: dict, route: dict) -> None:
    tier = verdict["tier"]
    what = "needs your approval" if verdict["status"] == "pending_escalation" else "was blocked"
    who = verdict.get("agent") or verdict["source"]
    summary = f"KRYPTON: {tier} action from {who} {what}"
    body = (f"{summary}.\n\nInput: {verdict['input']}\n\n"
            f"{(verdict.get('llm') or {}).get('explanation') or ''}\n\n"
            "Review it in the Krypton control room (Escalations).")
    if route.get("email"):
        try:
            import gmail_client
            cfg = gmail_client.get_config()
            if cfg.get("address") and cfg.get("password"):
                gmail_client.send_email(cfg["address"], summary, body)
        except Exception:
            pass
    if route.get("sms"):
        try:
            import sms_client
            if sms_client.is_configured():
                sms_client.send_sms(f"{summary}: {verdict['input'][:80]}")
        except Exception:
            pass


def _actionable(verdict: dict) -> bool:
    """Alert only when the owner can or should act: something is waiting for
    their approval, or an AI agent was stopped by policy. A command blocked at
    the local terminal is already in front of them."""
    if verdict.get("dryRun"):
        return False
    if verdict.get("status") == "pending_escalation":
        return True
    return verdict.get("status") == "blocked" and verdict.get("source") == "mcp"


def maybe_notify(verdict: dict) -> None:
    if "pytest" in sys.modules or not _actionable(verdict):
        return
    route = (engine_config.load().get("notifications") or {}).get(verdict.get("tier"), {})
    if not (route.get("email") or route.get("sms")):
        return
    with _lock:
        now = time.time()
        if now - _last_sent.get(verdict["tier"], 0) < _MIN_INTERVAL:
            return
        _last_sent[verdict["tier"]] = now
    threading.Thread(target=_send, args=(verdict, route), daemon=True).start()
