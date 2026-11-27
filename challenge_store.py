"""Persistent, single-use OTP challenge storage for the safety-net
two-factor disable flow.

Backed by SQLite (one file, no extra infra) instead of an in-memory dict
so a challenge survives a process restart and so attempt/TTL state can't
be reset just by restarting Krypton mid-attack.

Security decisions, inline because this needs to survive into a writeup:

* We store a salted hash of the OTP, never the plaintext. If the DB file
  is read (backup, disk theft, accidental commit) the attacker gets a
  hash, not a usable code — and the hash uses PBKDF2 with a high
  iteration count specifically to make offline brute-forcing the ~62^6
  code space expensive even with GPUs, not just "harder than plaintext."
* TTL (10 minutes) bounds how long a leaked/intercepted code stays useful.
  Short enough that a code sitting in an inbox after the legitimate
  request window has little value; long enough to absorb real-world
  Gmail delivery/sync lag on top of the time a human needs to read the
  email, decrypt it, and type the code back — 5 minutes measured too
  tight in practice and caused legitimate attempts to expire before the
  user could even paste the blob back in.
* Attempt cap (3) bounds online guessing against the (relatively small,
  62^6) code space. Combined with the TTL, an attacker gets at most 3
  guesses in a 5-minute window per issued challenge, not an open-ended
  brute force.
* Comparison uses hmac.compare_digest, not ==, so a timing side-channel
  can't be used to recover the hash byte-by-byte.
* Single-use: confirming successfully (or exhausting attempts) marks the
  challenge consumed; issuing a new challenge for the same user_id
  invalidates any prior unconsumed one, so there's never more than one
  live code per user_id and old codes can't be replayed later.
* Every confirm attempt is audit-logged (timestamp, outcome, attempt
  count) to security_audit.log — but never the OTP, the encrypted blob,
  or the passphrase, so the log itself can't become a way to recover a
  live code even if it leaks.
"""

import hashlib
import hmac
import json
import os
import sqlite3
import time

DB_PATH = os.path.join(os.path.dirname(__file__), "challenge_store.db")
AUDIT_LOG_PATH = os.path.join(os.path.dirname(__file__), "security_audit.log")

TTL_SECONDS = 10 * 60
MAX_ATTEMPTS = 3
_HASH_ITERATIONS = 200_000
_SALT_LEN = 16

# How long a freshly issued challenge blocks a new one for the same
# user_id. Matches the OTP's own expiry window in spirit (a legitimate
# in-flight attempt shouldn't get clobbered by a second request), and
# stops each new request from re-sending the verification email — both
# a mailbox-spam vector and, without this, a way to silently invalidate
# a code the user is mid-way through decrypting.
ISSUE_COOLDOWN_SECONDS = 60


def _redact_user_id(user_id: str) -> str:
    """Log-safe identifier — enough to correlate attempts across a log
    file, not the full address, in case the log ever leaks."""
    if "@" in user_id:
        local, _, domain = user_id.partition("@")
        return f"{local[:2]}***@{domain}"
    return user_id[:2] + "***"


def _log_attempt(user_id: str, ok: bool, reason: str, attempts: int) -> None:
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "user": _redact_user_id(user_id),
        "ok": ok,
        "reason": reason,
        "attempts": attempts,
    }
    try:
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS challenges (
            user_id TEXT PRIMARY KEY,
            otp_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            expires_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            used INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        )
        """
    )
    return conn


def _hash_otp(otp: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", otp.encode("utf-8"), salt, _HASH_ITERATIONS
    ).hex()


def seconds_until_can_issue(user_id: str, cooldown_seconds: int = ISSUE_COOLDOWN_SECONDS, now=None) -> float:
    """How many seconds remain before a new challenge may be issued for
    user_id. 0 means a new challenge can be issued right now — either
    none exists yet, or the previous one is older than the cooldown."""
    now = time.time() if now is None else now
    with _connect() as conn:
        row = conn.execute(
            "SELECT created_at FROM challenges WHERE user_id = ?", (user_id,),
        ).fetchone()
        if row is None:
            return 0.0
        created_at = row[0]
        return max(0.0, cooldown_seconds - (now - created_at))


def issue_challenge(user_id: str, otp: str, ttl_seconds: int = TTL_SECONDS, now=None) -> None:
    """Persist a new challenge for user_id, replacing any prior one.

    Only the salted hash of otp is stored — the caller is responsible for
    delivering the plaintext otp out-of-band (e.g. by email) and must not
    log or persist it anywhere else.
    """
    now = time.time() if now is None else now
    salt = os.urandom(_SALT_LEN)
    otp_hash = _hash_otp(otp, salt)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO challenges (user_id, otp_hash, salt, expires_at, attempts, used, created_at)
            VALUES (?, ?, ?, ?, 0, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                otp_hash=excluded.otp_hash,
                salt=excluded.salt,
                expires_at=excluded.expires_at,
                attempts=0,
                used=0,
                created_at=excluded.created_at
            """,
            (user_id, otp_hash, salt.hex(), now + ttl_seconds, now),
        )


def confirm_challenge(user_id: str, otp_attempt: str, now=None):
    """Verify otp_attempt against the stored challenge for user_id.

    Returns (True, "ok") on success. Returns (False, reason) otherwise,
    where reason is one of "no_challenge", "expired", "used",
    "locked", or "mismatch" (with remaining-attempts count embedded for
    the caller to relay to the user).
    """
    now = time.time() if now is None else now
    with _connect() as conn:
        row = conn.execute(
            "SELECT otp_hash, salt, expires_at, attempts, used FROM challenges WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            _log_attempt(user_id, False, "no_challenge", 0)
            return False, "no_challenge"

        otp_hash, salt_hex, expires_at, attempts, used = row

        if used:
            _log_attempt(user_id, False, "used", attempts)
            return False, "used"
        if now > expires_at:
            _log_attempt(user_id, False, "expired", attempts)
            return False, "expired"
        if attempts >= MAX_ATTEMPTS:
            conn.execute("UPDATE challenges SET used = 1 WHERE user_id = ?", (user_id,))
            _log_attempt(user_id, False, "locked", attempts)
            return False, "locked"

        salt = bytes.fromhex(salt_hex)
        candidate_hash = _hash_otp(otp_attempt, salt)
        match = hmac.compare_digest(candidate_hash, otp_hash)

        if match:
            conn.execute("UPDATE challenges SET used = 1 WHERE user_id = ?", (user_id,))
            _log_attempt(user_id, True, "ok", attempts)
            return True, "ok"

        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            conn.execute(
                "UPDATE challenges SET attempts = ?, used = 1 WHERE user_id = ?",
                (attempts, user_id),
            )
            _log_attempt(user_id, False, "locked", attempts)
            return False, "locked"

        conn.execute(
            "UPDATE challenges SET attempts = ? WHERE user_id = ?",
            (attempts, user_id),
        )
        remaining = MAX_ATTEMPTS - attempts
        _log_attempt(user_id, False, "mismatch", attempts)
        return False, f"mismatch:{remaining}"


def attempts_remaining(user_id: str, now=None) -> int:
    """How many confirm attempts are left for user_id's live challenge.
    Returns 0 if there is no live (unexpired, unused) challenge."""
    now = time.time() if now is None else now
    with _connect() as conn:
        row = conn.execute(
            "SELECT expires_at, attempts, used FROM challenges WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            return 0
        expires_at, attempts, used = row
        if used or now > expires_at:
            return 0
        return max(0, MAX_ATTEMPTS - attempts)
