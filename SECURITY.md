# AVA-OS Security Enforcement Matrix

| **Specification Aspect** | **Enforcement Mechanism**               | **System Layer**     | **Integrity Risk Prevented**      |
| ------------------------ | --------------------------------------- | -------------------- | --------------------------------- |
| OS permission model      | Kernel-level access control enforcement | Execution Layer      | Unauthorized resource access      |
| Command structure        | Schema-based intent validation          | Intent Engine        | Ambiguous or malformed commands   |
| Execution boundaries     | User-level execution only               | Execution Layer      | Privilege escalation              |
| Workflow consistency     | Dependency-aware task graph validation  | Workflow Planner     | Partial or inconsistent execution |
| System configuration     | No kernel or binary modification        | System Architecture  | OS instability                    |
| Upgrade compatibility    | Python-based user-space operation       | Implementation Layer | OS update interference            |

## Safety-net (secure mode) removal flow

Disabling secure mode — whether permanently or for a timed window —
requires two independent factors, implemented in
[`parental_control.py`](parental_control.py), [`main.py`](main.py)
(`_disable_safety_net_two_factor`), [`otp_channel.py`](otp_channel.py),
and [`challenge_store.py`](challenge_store.py):

1. **System auth** — the machine's login password, or Touch ID if `sudo`
   is configured with `pam_tid`, via `sudo -v`. Proves the requester is
   physically at this device, unlocked.
2. **Encrypted email OTP** — a 6-character one-time code is generated,
   hashed (PBKDF2-HMAC-SHA256, salted, 200k iterations) and stored in a
   SQLite challenge table with a 5-minute TTL and a 3-attempt cap
   (`challenge_store.py`). The plaintext code is never persisted or
   logged. It's encrypted with AES-256-GCM under a freshly generated
   passphrase (`otp_channel.py`) and the ciphertext is emailed; the
   passphrase itself is shown only on the terminal that issued the
   request and is never emailed, logged, or written to disk. Every
   confirm attempt is audit-logged (timestamp, outcome, attempt count)
   without ever logging the blob, passphrase, or code.

An earlier iteration tried dropping the encryption (plain code emailed
directly) to avoid a real usability bug: Gmail displays the blob
word-wrapped across two visual lines, and a paste that turns that wrap
into an actual newline caused Krypton's `input()` prompt to silently
truncate at the first line, corrupting the pasted value. Rather than
drop the encryption, `_read_pasted_blob` in `main.py` now reassembles a
paste split across multiple lines — base64url never contains whitespace,
so accumulated lines are joined with no separator and re-checked until
they decode. That fixes the actual bug without giving up the
channel-separation the encryption provides.

### Comparison to the Aadhaar e-KYC encryption model

Aadhaar's password-protected e-KYC PDF uses a **fixed, publicly-derivable
password**: the first four letters of the holder's name (uppercase) plus
their four-digit birth year. This is a documented weakness — anyone who
knows those two public facts (a name and a birth year, both easy to
obtain) can open the file. The password isn't a secret; it's a formula.

Krypton's passphrase is the opposite on every axis that matters:

| | Aadhaar e-KYC PDF | Krypton |
|---|---|---|
| Derivation | Fixed formula from public identity facts | `secrets.choice` over a 62-char alphabet, length 20 (~119 bits) |
| Reuse | Same password for every PDF that person ever receives | Freshly generated per request, single-use |
| Where it's knowable | Derivable by anyone who knows the name + birth year | Exists only in the memory of the process that issued the request and on the terminal screen it printed to |
| Delivery channel | None — it's computed, not transmitted | Shown once, on a channel already gated behind factor 1 (system auth) |

There is nothing to *derive* in Krypton's scheme — an attacker without
the terminal has no way to reconstruct the passphrase from any public or
stored fact, unlike Aadhaar's name+DOB formula.

### Threat model: what this protects against

**Single-channel interception.** An attacker who compromises exactly one
of the two channels — the mailbox (stolen credentials, an old backup, a
synced copy on another device) *or* a passive observer on the SMTP path —
gets nothing usable on their own. The mailbox holds only ciphertext; the
passphrase needed to turn that ciphertext into a usable code exists
solely in the memory of the process that issued the request and on the
screen of the terminal it's running in. Both "what you have" (the
terminal/passphrase) and "what you can receive" (the mailbox) must be
compromised together, and even then the attempt cap and TTL bound how
long and how many guesses that combined compromise is worth.

**Distinguishing failure modes.** `otp_channel.decrypt_otp` returns the
same generic failure (`None`) whether the passphrase was wrong or the
blob was malformed/tampered — an attacker probing the scheme gets no
signal about which half they're missing.

### Threat model: what this does *not* protect against

**Full endpoint compromise.** Anyone with code execution or an active
session on the machine at the moment a request is issued can simply read
the passphrase off the terminal, or the plaintext code out of process
memory, or the decrypted `parental_state.json` after the fact — the same
level of access that lets them pass factor 1 in the first place. This
scheme authenticates *who can reach the terminal and the mailbox*, not
*whether the endpoint itself is trustworthy*; it is not designed to, and
cannot, resist an attacker who already owns the device.

## Known Limitations

### The WhatsApp-export blocklist source is fragile

The live site/keyword blocklist (`parental_control._load_rules()`) is
built from three sources: `filter_config.yaml`, a hardcoded
`DEFAULT_BLOCKED_KEYWORDS` list (~17 terms), and a set of `.txt` files
scraped from `~/Library/Containers/net.whatsapp.WhatsApp/Data/tmp/documents/`
— an ephemeral cache the WhatsApp macOS app uses for one specific
document-export workflow (`_external_candidates()` in
[`parental_control.py`](parental_control.py)).

**What this ingestion mechanism actually is.** It's not a maintained
blocklist file — it's a scrape of files matching `fraud websites.txt`,
`banned.txt`, and `adult content.txt` wherever they happen to land inside
that container path, produced as a side effect of exporting/sharing text
through WhatsApp on this one machine.

**Why it's fragile.** The container cache is entirely OS-managed: macOS
can purge `Data/tmp/` at any time (app updates, storage pressure, a
WhatsApp reinstall) with no warning and no API to detect it in advance.
Nothing about this path is documented or guaranteed by Apple or WhatsApp
— it was observed to work, not designed to be relied on.

**What silent degradation looks like in practice.** If the cache
directory disappears or empties out, `_external_candidates()` quietly
returns an empty list, `_load_rules()` falls back to just
`filter_config.yaml`'s handful of entries plus the ~17 hardcoded
keywords, and — until this change — nothing surfaced that the effective
blocklist had shrunk. A parent relying on the fuller list would have no
signal that coverage had quietly dropped.

**Mitigation shipped now:** `parental_control.warn_if_blocklist_degraded()`,
called once at interactive startup ([`main.py`](main.py)), logs a visible
warning (printed + `logging.warning`) if the cache directory is missing
or yields no files. This makes the degraded state *visible*; it does not
fix the underlying fragility.

**What a more robust design would look like (future work, not
implemented here):** a maintained, version-controlled blocklist file with
an explicit import/update step the user controls, rather than passively
scraping a live app's undocumented cache behavior — removing the
dependency on WhatsApp's storage internals entirely.

### Userspace-proxy filtering is inherently bypassable

[`web_filter.py`](web_filter.py)'s enforcement mechanism is a local HTTP/S
proxy (`ProxyHandler`/`start_proxy_server`) plus an optional `/etc/hosts`
rewrite (`write_hosts`). Both only filter traffic that actually flows
through them.

This is an architectural boundary, not a patchable bug: nothing in this
design forces the OS or browser to route traffic through the proxy in the
first place. A moderately capable user bypasses the entire filter by:

- not configuring the system/browser proxy settings to point at it,
- using a browser profile or app that ignores the configured proxy,
- or using a VPN, which re-routes traffic below the point the proxy can see it.

None of these require defeating the filter's matching logic — they avoid
the filter's traffic path entirely.

**What a stronger enforcement mechanism would require (future work):** a
system-level control the user can't route around by choice — an OS
network extension (e.g. NEFilterProvider on macOS), an MDM-enforced
network/proxy profile, or DNS-level filtering enforced upstream of the
device (e.g. at a router or a managed DNS resolver) — as opposed to a
cooperative userspace proxy that depends on the OS being configured to
use it.
