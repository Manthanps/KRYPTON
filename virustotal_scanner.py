"""VirusTotal URL safety gate for AIOS.

Active only while parental control is enabled. Call gate_url(url) before
opening any website: it returns (allowed, message). The API key is read from
VIRUSTOTAL_API_KEY in the project's virustotal.env file (or a plain .env,
or the process environment).

Uses the VirusTotal v3 API with only the standard library (urllib), so no
new dependencies are needed. Free-tier keys allow 4 requests/minute — results
are cached per URL for the lifetime of the process to stay under that limit.
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if _BACKEND_DIR not in sys.path:
    # parental_control (and its own imports) resolve by plain name, so make
    # sure backend/ is importable even when this module is loaded from the
    # repo root (ai_brain / root os_actions path).
    sys.path.insert(0, _BACKEND_DIR)

import debug_agent
import parental_control as pc


_API_BASE = "https://www.virustotal.com/api/v3"
_ENV_LOADED = False
_WARNED_NO_KEY = False
_CACHE = {}  # url -> result dict
# url -> time it was last let through. One command can pass the same URL
# through gate_url() twice (workflow_engine gates, then aios_unified.open_website
# gates again); without this an inconclusive scan, which isn't cached, runs a
# second full VirusTotal round trip.
_RECENTLY_ALLOWED = {}
_RECENT_TTL = 60.0

BLOCK_MESSAGE = (
    "Blocked: this is not the right content "
    "(VirusTotal flagged this link as unsafe)."
)


def _project_root():
    return os.path.dirname(_BACKEND_DIR)


def _load_env():
    """Load KEY=VALUE pairs from .env into os.environ (existing vars win)."""
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    candidates = [
        os.path.join(folder, name)
        for folder in (_project_root(), _BACKEND_DIR)
        for name in ("virustotal.env", ".env")
    ]
    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = value
        except OSError as exc:
            # File exists (just checked above) but couldn't be read —
            # different from "not configured" (get_api_key() already
            # handles that fine with its own warning). Log it so a
            # permissions issue reads as a permissions issue, not as a
            # missing key the user has to guess about. Fail-open behavior
            # is unchanged either way — the next candidate is still tried.
            debug_agent.log_error("virustotal-load-env", exc, command=path)


def get_api_key():
    _load_env()
    key = os.environ.get("VIRUSTOTAL_API_KEY", "").strip()
    if not key or key == "your_api_key_here":
        return None
    return key


def _fail_closed():
    _load_env()
    return os.environ.get("VT_FAIL_CLOSED", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _request(url, data=None, headers=None, timeout=15):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _verdict_from_stats(stats):
    malicious = int(stats.get("malicious", 0) or 0)
    suspicious = int(stats.get("suspicious", 0) or 0)
    verdict = "unsafe" if (malicious + suspicious) > 0 else "safe"
    return {"verdict": verdict, "malicious": malicious, "suspicious": suspicious}


def scan_url(url, api_key=None, poll_timeout=20.0):
    """Scan a URL with VirusTotal.

    Returns {"verdict": "safe"|"unsafe"|"unknown", ...}. "unknown" means the
    scan could not complete (no key, network error, or analysis timed out).
    """
    api_key = api_key or get_api_key()
    if not api_key:
        return {"verdict": "unknown", "error": "no_api_key"}
    if url in _CACHE:
        return _CACHE[url]

    headers = {"x-apikey": api_key, "accept": "application/json"}

    # Fast path: VirusTotal usually already has a report for known URLs.
    url_id = base64.urlsafe_b64encode(url.encode()).decode().strip("=")
    try:
        data = _request(f"{_API_BASE}/urls/{url_id}", headers=headers)
        stats = data["data"]["attributes"].get("last_analysis_stats", {})
        result = _verdict_from_stats(stats)
        _CACHE[url] = result
        return result
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            return {"verdict": "unknown", "error": f"http_{exc.code}"}
    except Exception:
        return {"verdict": "unknown", "error": "network"}

    # Never-seen URL: submit it and poll the analysis until it completes.
    try:
        body = urllib.parse.urlencode({"url": url}).encode()
        submit = _request(
            f"{_API_BASE}/urls",
            data=body,
            headers={
                **headers,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        analysis_id = submit["data"]["id"]
        deadline = time.time() + poll_timeout
        while time.time() < deadline:
            analysis = _request(
                f"{_API_BASE}/analyses/{analysis_id}", headers=headers
            )
            attrs = analysis["data"]["attributes"]
            if attrs.get("status") == "completed":
                result = _verdict_from_stats(attrs.get("stats", {}))
                _CACHE[url] = result
                return result
            time.sleep(2)
        return {"verdict": "unknown", "error": "scan_timeout"}
    except Exception:
        return {"verdict": "unknown", "error": "network"}


def gate_url(url):
    """Return (allowed, message) for a URL about to be opened.

    Only scans while parental control is enabled — otherwise always allows.
    """
    global _WARNED_NO_KEY
    try:
        if not pc.is_enabled():
            return True, None
    except Exception:
        return True, None

    if not get_api_key():
        if not _WARNED_NO_KEY:
            _WARNED_NO_KEY = True
            print(
                "[virustotal] No VIRUSTOTAL_API_KEY set in .env — "
                "link safety scanning is skipped."
            )
        return True, None

    allowed_at = _RECENTLY_ALLOWED.get(url)
    if allowed_at is not None and time.time() - allowed_at < _RECENT_TTL:
        return True, None

    print(f"[virustotal] Scanning {url} ...")
    result = scan_url(url)
    if result["verdict"] == "unsafe":
        return False, BLOCK_MESSAGE
    if result["verdict"] == "unknown":
        if _fail_closed():
            return False, (
                "Blocked: could not verify this link is safe "
                "(VT_FAIL_CLOSED is enabled)."
            )
        print("[virustotal] Scan inconclusive — opening anyway.")
    _RECENTLY_ALLOWED[url] = time.time()
    return True, None
