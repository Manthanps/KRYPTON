"""Encrypted transport for one-time codes sent over email.

Why encrypt the OTP before emailing it at all: email is not a trusted
channel end-to-end (stored at rest on Gmail's servers, in IMAP/POP
backups, in the recipient's own mail archive, sometimes relayed through
sync gateways). Anyone who later gains read access to that mailbox alone
— without ever touching the machine that issued the request — is a
realistic attacker. Encrypting the code means mailbox access alone is
worthless; the decryption passphrase never leaves the terminal that
issued the request and is never written to disk, logged, or emailed.

This module only handles the crypto. It knows nothing about challenge
storage, TTLs, or attempt limits — that's challenge_store.py, so the two
concerns (transport confidentiality vs. verification/replay protection)
stay independently swappable.

Comparison to Aadhaar e-KYC's password-protected PDF scheme: Aadhaar
derives its PDF-open password from a fixed public formula (first 4
letters of the holder's name, uppercase, + 4-digit birth year) — anyone
who knows those two public facts can open the file; it's a documented
weakness, not a secret. Here the "password" (passphrase) is generated
fresh per request with `secrets.choice` from a 62-character alphabet at
length 20 (~119 bits of entropy), never derived from or tied to any
identity fact, used exactly once, and shown only on the terminal that
issued the request — a channel already gated behind factor 1 (system
auth). There is nothing for an attacker to derive; they would have to
observe the actual random value.
"""

import base64
import os
import secrets
import string

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
from cryptography.exceptions import InvalidTag

_PASSPHRASE_ALPHABET = string.ascii_letters + string.digits
_SALT_LEN = 16
_NONCE_LEN = 12
_KEY_LEN = 32  # AES-256
_KDF_ITERATIONS = 480_000  # OWASP 2023 minimum for PBKDF2-HMAC-SHA256


def generate_passphrase(length: int = 20) -> str:
    """A random passphrase for deriving the per-message encryption key.

    Generated fresh per request and never persisted anywhere — it exists
    only in the issuing process's memory and on the terminal screen.
    """
    return "".join(secrets.choice(_PASSPHRASE_ALPHABET) for _ in range(length))


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=_KEY_LEN,
        salt=salt,
        iterations=_KDF_ITERATIONS,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_otp(otp: str, passphrase: str) -> str:
    """Encrypt otp under a key derived from passphrase. Returns a single
    base64 blob (salt || nonce || ciphertext) safe to paste into an email.
    """
    salt = os.urandom(_SALT_LEN)
    nonce = os.urandom(_NONCE_LEN)
    key = _derive_key(passphrase, salt)
    ciphertext = AESGCM(key).encrypt(nonce, otp.encode("utf-8"), None)
    return base64.urlsafe_b64encode(salt + nonce + ciphertext).decode("ascii")


def decrypt_otp(blob: str, passphrase: str):
    """Decrypt a blob produced by encrypt_otp. Returns the plaintext OTP on
    success, or None on any failure (bad passphrase, tampered/truncated
    blob, wrong format) — callers must treat None as "show a friendly
    error," never let the underlying exception surface or crash the flow.
    Deliberately a single failure mode: distinguishing "wrong passphrase"
    from "malformed blob" in the response would hand an attacker a signal
    about which half of the two-channel scheme they're missing.
    """
    try:
        raw = base64.urlsafe_b64decode(blob.encode("ascii"))
        salt, nonce, ciphertext = (
            raw[:_SALT_LEN],
            raw[_SALT_LEN:_SALT_LEN + _NONCE_LEN],
            raw[_SALT_LEN + _NONCE_LEN:],
        )
        key = _derive_key(passphrase, salt)
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)
        return plaintext.decode("utf-8")
    except (InvalidTag, ValueError, IndexError, UnicodeDecodeError):
        return None
