"""One-time codes for gating temporary secure-mode-off windows.

Uses `secrets`, not `random` — this gates a safety control, so the code
must be unpredictable, not just look random.
"""

import secrets
import string

_ALPHABET = string.ascii_letters + string.digits  # alphanumeric, no spaces


def generate(length=6):
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))
