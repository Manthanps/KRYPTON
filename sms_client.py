"""Send texts via the Twilio REST API.

Reads TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER (the
Twilio-assigned sending number), and KRYPTON_SMS_NUMBER (the destination)
from gmail.env/google.env/twilio.env, falling back to the macOS Keychain
for each, matching gmail_client.py's config pattern. No local Messages/
iMessage automation -- that path only relays through a paired iPhone,
which isn't universally available (e.g. Android phones).
"""

import os
import subprocess

import requests

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATHS = [
    os.path.join(ROOT_DIR, "gmail.env"),
    os.path.join(ROOT_DIR, "google.env"),
    os.path.join(ROOT_DIR, "twilio.env"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "gmail.env"),
]

TWILIO_API_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"


def _load_env(path):
    values = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    return values


def _load_env_files(paths=None):
    if paths is None:
        paths = ENV_PATHS
    values = {}
    for path in paths:
        values.update(_load_env(path))
    return values


def _keychain(service):
    """Read a secret from the macOS Keychain, e.g. stored with:
    security add-generic-password -s krypton-twilio-auth-token -a krypton -w
    """
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True, text=True, timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _first_value(env, *keys, keychain_service=None):
    for key in keys:
        value = os.environ.get(key) or env.get(key)
        if value:
            return value
    return _keychain(keychain_service) if keychain_service else ""


def get_config():
    env = _load_env_files()
    return {
        "number": _first_value(env, "KRYPTON_SMS_NUMBER",
                                keychain_service="krypton-sms-number"),
        "account_sid": _first_value(env, "TWILIO_ACCOUNT_SID",
                                     keychain_service="krypton-twilio-account-sid"),
        "auth_token": _first_value(env, "TWILIO_AUTH_TOKEN",
                                    keychain_service="krypton-twilio-auth-token"),
        "from_number": _first_value(env, "TWILIO_FROM_NUMBER",
                                     keychain_service="krypton-twilio-from-number"),
    }


def is_configured():
    config = get_config()
    return bool(config["number"] and config["account_sid"]
                and config["auth_token"] and config["from_number"])


def send_sms(message, to=None):
    """Send `message` via Twilio to `to` (or the configured
    KRYPTON_SMS_NUMBER). Returns {'status': 'ok'|'error', 'message': ...}.
    """
    config = get_config()
    number = to or config["number"]
    missing = [
        name for name, value in
        [("KRYPTON_SMS_NUMBER", number), ("TWILIO_ACCOUNT_SID", config["account_sid"]),
         ("TWILIO_AUTH_TOKEN", config["auth_token"]),
         ("TWILIO_FROM_NUMBER", config["from_number"])]
        if not value
    ]
    if missing:
        return {"status": "error",
                "message": f"Twilio not configured, missing: {', '.join(missing)}."}

    try:
        resp = requests.post(
            TWILIO_API_URL.format(sid=config["account_sid"]),
            auth=(config["account_sid"], config["auth_token"]),
            data={"To": number, "From": config["from_number"], "Body": message},
            timeout=15,
        )
    except requests.RequestException as exc:
        return {"status": "error", "message": f"Request to Twilio failed: {exc}"}

    if resp.status_code in (200, 201):
        return {"status": "ok", "message": "sent"}

    try:
        detail = resp.json().get("message", resp.text)
    except ValueError:
        detail = resp.text
    return {"status": "error", "message": f"Twilio error ({resp.status_code}): {detail}"}
