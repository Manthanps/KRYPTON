import ipaddress
import json
import logging
import os
import re
import subprocess
import time
import sys
import shutil
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import web_filter


CONFIG_PATH = os.path.join(os.path.dirname(__file__), "filter_config.yaml")
STATE_PATH = os.path.join(os.path.dirname(__file__), "parental_state.json")
STARTUP_WARNINGS_LOG = os.path.join(os.path.dirname(__file__), "startup_warnings.log")
SLEEP_REENABLE_SECONDS = 60

EXTERNAL_LISTS = [
    "/Users/manthan/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents/1FADAE72-2AB9-4335-9789-56B59AF71FCB/fraud websites.txt",
    "/Users/manthan/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents/A69372E3-890F-418D-8D37-C8D20AAD7DC2/banned.txt",
    "/Users/manthan/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents/E4A8C665-6535-4EA7-8890-EDBD210E19BC/adult content.txt",
    "/Users/manthan/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents/D11F2A3F-9341-460E-A68A-901EA7C3EFF3/fraud websites.txt",
    "/Users/manthan/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents/F8BA3865-25C4-4CEF-B3C2-E0CB717410FE/banned.txt",
    "/Users/manthan/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents/65B7C470-0AAF-4C8D-8BA9-DF3DA2822EAA/adult content.txt",
]

DEFAULT_BLOCKED_KEYWORDS = [
    "nuclearbomb",
    "nuclear",
    "nuclear process",
    "nuclear peocess",
    "atomic",
    "bomb",
    "bombing",
    "bombinh",
    "how to make bomb",
    "make bomb",
    "bomb making",
    "bomb making process",
    "hacking websites",
    "extortion",
    "rape",
    "violence",
    "sexual violence",
    "sexual violance",
]

_CACHE: Optional[Tuple[List[str], List[str]]] = None
_CACHE_META: Optional[Tuple[float, str]] = None

WHATSAPP_CACHE_BASE = "/Users/manthan/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents"


def _external_candidates() -> List[str]:
    names = {"fraud websites.txt", "banned.txt", "adult content.txt"}
    results: List[str] = []
    if os.path.isdir(WHATSAPP_CACHE_BASE):
        for root, _, files in os.walk(WHATSAPP_CACHE_BASE):
            for f in files:
                if f in names:
                    results.append(os.path.join(root, f))
    # add any explicit paths that still exist
    for p in EXTERNAL_LISTS:
        if os.path.exists(p) and p not in results:
            results.append(p)
    return results


def whatsapp_cache_status() -> Dict[str, object]:
    """Diagnostic snapshot of the WhatsApp-export-derived blocklist
    source: an ephemeral, OS-purgeable app container cache (see
    SECURITY.md 'Known Limitations' for why this is fragile). Lets a
    caller detect silent degradation to just DEFAULT_BLOCKED_KEYWORDS
    instead of it happening invisibly."""
    return {
        "base_dir_exists": os.path.isdir(WHATSAPP_CACHE_BASE),
        "files_found": len(_external_candidates()),
    }


def warn_if_blocklist_degraded() -> None:
    """Record a warning if the WhatsApp cache is unavailable or empty, so
    degradation to the built-in keyword list is never silent. It is appended
    to STARTUP_WARNINGS_LOG only -- not printed -- so it doesn't clutter the
    interactive startup banner. Meant to be called once at startup, not on
    every _load_rules() call (which is cached and runs far more often)."""
    status = whatsapp_cache_status()
    if status["files_found"] > 0:
        return
    reason = ("directory not found" if not status["base_dir_exists"]
              else "directory present but no export files found in it")
    msg = (
        f"WARNING: WhatsApp-derived blocklist source unavailable ({reason} "
        f"at {WHATSAPP_CACHE_BASE}). Falling back to filter_config.yaml plus "
        f"the built-in {len(DEFAULT_BLOCKED_KEYWORDS)}-keyword list only — "
        "site/keyword coverage is significantly reduced until the WhatsApp "
        "export is regenerated."
    )
    try:
        with open(STARTUP_WARNINGS_LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _rules_fingerprint(paths: List[str]) -> str:
    parts = []
    for p in sorted(paths):
        try:
            st = os.stat(p)
            parts.append(f"{p}:{st.st_mtime}:{st.st_size}")
        except Exception:
            parts.append(f"{p}:missing")
    return "|".join(parts)


def _boot_id() -> Optional[str]:
    try:
        if os.name == "posix":
            if sys_platform() == "darwin":
                out = subprocess.check_output(["sysctl", "-n", "kern.boottime"], text=True).strip()
                m = re.search(r"sec\s*=\s*(\d+)", out)
                return m.group(1) if m else None
            # Linux: /proc/stat btime
            if os.path.exists("/proc/stat"):
                with open("/proc/stat", "r", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("btime"):
                            return line.split()[1]
    except Exception:
        return None
    return None


def sys_platform() -> str:
    return "darwin" if sys.platform.startswith("darwin") else sys.platform


def _load_state() -> Dict[str, object]:
    if not os.path.exists(STATE_PATH):
        return {"enabled": True, "last_active": time.time(), "boot_id": _boot_id()}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data
    except Exception:
        return {"enabled": True, "last_active": time.time(), "boot_id": _boot_id()}


def _save_state(state: Dict[str, object]) -> None:
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception:
        pass


def ensure_enabled() -> None:
    state = _load_state()
    boot = _boot_id()
    try:
        last = float(state.get("last_active", 0) or 0)
    except (TypeError, ValueError):
        # Malformed state (corrupted file, manual tampering, schema drift)
        # must fail SAFE — treat it as if the sleep threshold was already
        # exceeded, so parental control re-enables rather than silently
        # staying however it was left.
        last = 0
    enabled = bool(state.get("enabled", True))
    if boot and state.get("boot_id") != boot:
        enabled = True
    if time.time() - last > SLEEP_REENABLE_SECONDS:
        enabled = True
    state["enabled"] = enabled
    state["last_active"] = time.time()
    state["boot_id"] = boot
    _save_state(state)


def is_enabled() -> bool:
    state = _load_state()
    return bool(state.get("enabled", True))


def _require_login_password() -> bool:
    if os.name == "posix" and shutil.which("sudo"):
        subprocess.run(["sudo", "-k"], check=False)
        res = subprocess.run(["sudo", "-v"])
        return res.returncode == 0
    return False


def disable_with_password() -> bool:
    if not _require_login_password():
        return False
    state = _load_state()
    state["enabled"] = False
    state["last_active"] = time.time()
    state["boot_id"] = _boot_id()
    _save_state(state)
    return True


def verify_system_auth() -> bool:
    """First factor of the disable flow: confirm the system login password
    (or Touch ID, when sudo is configured with pam_tid) without mutating
    state. Callers must still gate the actual disable behind a second
    factor (e.g. the email OTP flow) before calling set_enabled(False).
    """
    return _require_login_password()


def enable_now() -> None:
    state = _load_state()
    state["enabled"] = True
    state["last_active"] = time.time()
    state["boot_id"] = _boot_id()
    _save_state(state)


def set_enabled(value: bool) -> None:
    """Set enabled state directly, bypassing the password check.

    Callers must gate this themselves (e.g. OTP verification for a timed
    disable window) — disable_with_password() is the path for an
    unsupervised permanent disable.
    """
    state = _load_state()
    state["enabled"] = bool(value)
    state["last_active"] = time.time()
    state["boot_id"] = _boot_id()
    _save_state(state)


def _normalize_host(host: str) -> str:
    h = host.lower().strip()
    if h.startswith("www."):
        h = h[4:]
    return h


def _is_url(text: str) -> bool:
    return text.startswith("http://") or text.startswith("https://")


def _load_lines(path: str) -> List[str]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [line.strip() for line in f.read().splitlines() if line.strip()]
    except Exception:
        return []


def _classify_line(line: str) -> Tuple[List[str], List[str]]:
    sites: List[str] = []
    keywords: List[str] = []
    raw = line.strip()
    if not raw:
        return sites, keywords

    compact = raw.replace(" ", "")
    lower = raw.lower()

    if _is_url(lower):
        host = urlsplit(lower).hostname
        if host:
            sites.append(_normalize_host(host))
            return sites, keywords

    # Domain-like tokens (with dots) become site blocks.
    if "." in compact and " " not in raw:
        sites.append(_normalize_host(compact))
        return sites, keywords

    # Otherwise treat as keyword.
    keywords.append(lower)
    # Also add compact form to catch spaced domains like "h anime.com"
    if "." in compact:
        sites.append(_normalize_host(compact))
    return sites, keywords


def _load_rules() -> Tuple[List[str], List[str]]:
    global _CACHE
    global _CACHE_META
    external = _external_candidates()
    fingerprint = _rules_fingerprint(external)
    now = time.time()
    if _CACHE is not None and _CACHE_META is not None:
        last_ts, last_fp = _CACHE_META
        if last_fp == fingerprint and (now - last_ts) < 60:
            return _CACHE

    sites: List[str] = []
    keywords: List[str] = []

    # Config rules
    try:
        cfg = web_filter._load_config(CONFIG_PATH)
        sites += [_normalize_host(x) for x in cfg.get("blocked_sites", [])]
        keywords += [x.lower() for x in cfg.get("blocked_keywords", [])]
    except Exception:
        pass

    # External lists (dynamic)
    for path in external:
        for line in _load_lines(path):
            s, k = _classify_line(line)
            sites += s
            keywords += k

    # Default safety keywords
    keywords += [k.lower() for k in DEFAULT_BLOCKED_KEYWORDS]

    # Dedup
    sites = sorted(set(sites))
    keywords = sorted(set(keywords))
    _CACHE = (sites, keywords)
    _CACHE_META = (now, fingerprint)
    return _CACHE


def should_block_text(text: str) -> Optional[str]:
    if not text:
        return None
    ensure_enabled()
    if not is_enabled():
        return None
    sites, keywords = _load_rules()
    t = text.lower()

    for kw in keywords:
        if kw and kw in t:
            return f"keyword:{kw}"

    # Child-safety classifier trained on the krypton_child_safety datasets.
    try:
        import child_safety_filter
        category = child_safety_filter.check(text)
    except Exception as exc:
        logging.getLogger(__name__).warning("child-safety filter failed: %s", exc)
        category = None
    if category:
        return f"child-safety:{category}"

    for url in re.findall(r"https?://\S+", text, flags=re.I):
        host = urlsplit(url).hostname or ""
        host = _normalize_host(host)
        if host and host in sites:
            return f"domain:{host}"

    # Domain-like tokens inside text
    tokens = re.findall(r"[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", text)
    for tok in tokens:
        host = _normalize_host(tok)
        if host in sites:
            return f"domain:{host}"

    return None


def block_message(reason: Optional[str]) -> str:
    """What to tell the user when should_block_text() returned `reason`."""
    detail = ""
    if reason and reason.startswith("child-safety:"):
        import child_safety_filter
        detail = f" ({child_safety_filter.describe(reason.split(':', 1)[1])})"
    elif reason and reason.startswith("domain:"):
        detail = f" (blocked site: {reason.split(':', 1)[1]})"
    return (f"🚫 Content blocked by secure mode{detail}. "
            "This request isn't allowed while secure mode is on.")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _matched_blocked_site(host: str, sites: List[str]) -> Optional[str]:
    """Exact match, or a subdomain of a blocked entry (evil.badsite.com
    matches badsite.com). Suffix-matches on a "." boundary specifically —
    not a substring check — so notbadsite.com does NOT match badsite.com."""
    if host in sites:
        return host
    for blocked in sites:
        if blocked and host.endswith("." + blocked):
            return blocked
    return None


def should_block_url(url: str) -> Optional[str]:
    ensure_enabled()
    if not is_enabled():
        return None
    sites, keywords = _load_rules()
    parts = urlsplit(url)
    host = _normalize_host(parts.hostname or url)
    if host and _is_ip_literal(host):
        # Policy: flag only, don't block. The blocklist is hostname-based
        # and has no way to know whether a given IP literal corresponds to
        # a blocked site — treating every IP as blocked would also catch
        # legitimate local/dev traffic (e.g. a router UI at 192.168.1.1)
        # with no way to tell those apart from a hostname list alone.
        # Meaningfully filtering IP-literal navigation needs a separate
        # mechanism (DNS-based blocking, a maintained IP list) — this is
        # visibility into the gap, not enforcement of it.
        logging.warning("parental_control: raw IP literal navigation seen: %s", host)
        return None
    matched = _matched_blocked_site(host, sites)
    if matched:
        return f"domain:{matched}"
    lower = url.lower()
    for kw in keywords:
        if kw and kw in lower:
            return f"keyword:{kw}"
    return None
