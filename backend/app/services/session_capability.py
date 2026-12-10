"""Issue #144: the session capability that binds one browser to one attempt.

Scope
-----
This module owns exactly two things: producing a capability and reducing it to the
digest that is persisted. It performs no database access, takes no lock, writes
no row, and decides no lifecycle question. The service that uses it
(``app.services.candidate_reentry``) owns those.

A capability is produced one of two ways, and the difference is deliberate:

* **Minted** from ``secrets.token_urlsafe``. Unpredictable, unrelated to anything,
  and impossible to reproduce. This is the default.
* **Derived** from a client-generated bootstrap nonce and a Backend-only key. Still
  unguessable, because the key is secret, but reproducible by the server. That
  reproducibility is what lets a browser whose initial response was lost ask for
  the same value again without the server ever storing it.

Both produce a value of the same shape, and both are verified the same way: by
digesting the presented value and comparing it to the persisted digest.

Why a capability and not a session id
-------------------------------------
Issue #113 already established that ``session_id`` is a *logical correlation
identifier*: the browser chooses it, it is not persisted, and it is not a
foreign key. A client-chosen value can never be proof of ownership, because any
second browser can choose the same one. Issue #144 therefore introduces a
separate, server-generated capability whose whole purpose is to be unguessable
and to be presented back by the browser that received it.

The two are deliberately distinct and both survive:

* ``session_id`` (client-supplied) groups the webcam and screen results of one
  initialization exchange. It carries no authority.
* ``session_capability`` (server-generated) is the ownership credential. It is
  the only thing that can claim or keep the active session.

Why only the digest is persisted
--------------------------------
The raw capability is a bearer credential: whoever holds it owns the attempt.
Storing it would mean a database read, a backup, or a log of the row is enough
to hijack a live assessment. Only the SHA-256 hex digest is stored, which is
enough to verify a presented capability in constant time and useless on its own.

SHA-256 is the right primitive here rather than a password hash. The capability
is 256 bits of ``secrets`` output, not a human-chosen password, so there is no
dictionary to attack and no need for a deliberately slow KDF; the digest exists
to avoid storing the secret, not to resist offline guessing.

Why the digest is compared with ``compare_digest``
-------------------------------------------------
``secrets.compare_digest`` runs in time independent of how many leading
characters match, so a wrong capability cannot be narrowed down by timing. A
plain ``==`` on the hex strings would leak that prefix length.

Why there is no expiry field
----------------------------
The capability's lifetime is not its own. It is valid exactly as long as the
attempt is eligible for re-entry: ``In Progress`` and before its individual
server deadline (section 5.3, page 5). That deadline is already persisted on the
attempt row and is already the authority for the end of the attempt, so a second
expiry would be a competing clock. ``is_capability_expired`` therefore reads the
attempt's deadline rather than inventing one.
"""

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timezone

# ``secrets.token_urlsafe(32)`` yields 43 URL-safe Base64 characters carrying 256
# bits of entropy. The length is asserted rather than assumed so a change to the
# generator cannot silently weaken the capability.
CAPABILITY_BYTES = 32
CAPABILITY_LENGTH = 43

# The URL-safe Base64 alphabet ``token_urlsafe`` emits. A presented capability
# outside it is malformed rather than merely wrong, so it is refused before any
# digest comparison is attempted.
_CAPABILITY_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)

# ``assessment_attempts.active_session_id_hash`` is ``String(64)``: the exact
# width of a SHA-256 hex digest. Anything else cannot be persisted.
DIGEST_LENGTH = 64

_DIGEST_ALPHABET = frozenset("0123456789abcdef")

# The bootstrap nonce is a client-generated identity for one browser's attempt to
# open a session. It is 256 bits of CSPRNG output rendered as 64 lowercase hex
# characters, so it fits the one authorized column's width and is trivially
# distinguishable from a capability (43 URL-safe characters) and from a digest
# (also 64 hex characters, but never accepted from a client).
BOOTSTRAP_NONCE_BYTES = 32
BOOTSTRAP_NONCE_LENGTH = 64

_BOOTSTRAP_NONCE_ALPHABET = _DIGEST_ALPHABET

# Domain separation for the derivation. Changing this string changes every derived
# capability, so it is a version marker rather than a tunable.
_DERIVATION_CONTEXT = b"okala/session-capability/v1"


def generate_session_capability() -> str:
    """Mint a new, unpredictable session capability.

    The value comes from ``secrets.token_urlsafe``, which is backed by the
    operating system's CSPRNG. It is never derived from the attempt id, the
    invitation token, the candidate, or the clock, so two capabilities for the
    same attempt are unrelated and one cannot be computed from the other.

    Returns:
        A 43-character URL-safe Base64 string carrying 256 bits of entropy. It is
        the only moment the raw value exists on the server; the caller must
        return it to the browser and must not persist or log it.
    """

    capability = secrets.token_urlsafe(CAPABILITY_BYTES)
    if len(capability) != CAPABILITY_LENGTH:  # pragma: no cover - defensive
        raise RuntimeError("Session capability generator produced an unexpected length")
    return capability


def is_well_formed_bootstrap_nonce(value: object) -> bool:
    """Whether ``value`` could be a bootstrap nonce a browser generated.

    The nonce is a shape-checked client value, exactly like ``session_id``: it is
    a stable identity for one browser's attempt to open a session, and it carries
    no authority on its own. Knowing a nonce is not enough to own an attempt,
    because the capability derived from it also requires the server's derivation
    key.

    It is deliberately a different shape from a capability (64 hex characters
    rather than 43 URL-safe Base64 characters), so a client cannot pass a
    capability where a nonce is expected or the reverse and have it accepted by
    accident.
    """

    if not isinstance(value, str):
        return False
    if len(value) != BOOTSTRAP_NONCE_LENGTH:
        return False
    return _BOOTSTRAP_NONCE_ALPHABET.issuperset(value)


def derive_session_capability(nonce: str, derivation_key: str) -> str:
    """Derive the capability for one bootstrap nonce, deterministically.

    This is the retry-safe half of the handoff. The initial response can be lost
    after the digest is already persisted, and the browser that never saw it must
    be able to ask again without a second browser being able to claim the attempt.
    A random capability cannot be reissued because the server deliberately does not
    store it, so the capability is instead a keyed function of a value the browser
    already holds:

    ``capability = base64url_nopad(HMAC-SHA256(key, context || nonce))``

    Three properties matter:

    * Deterministic. The same nonce and key always yield the same capability, so a
      retry reproduces the value the first response would have carried. Nothing is
      written on the retry, and the persisted digest does not change.
    * Keyed. The nonce alone is not authority. An attacker who observes or guesses
      a nonce still cannot compute the capability without the server's derivation
      key, which is why the nonce is not a credential and why the key is a
      dedicated secret rather than one already in circulation.
    * Domain separated. The context string keeps this derivation from ever
      coinciding with another HMAC the same key might be used for.

    Args:
        nonce: The browser's bootstrap nonce, already shape-checked.
        derivation_key: The Backend-only derivation secret. It must be a
            non-empty string of adequate length; the caller loads and validates
            it, and this function refuses an empty one rather than deriving from
            a value an attacker also knows.

    Returns:
        A 43-character URL-safe Base64 string that is a well-formed capability.

    Raises:
        ValueError: The nonce is malformed or the key is empty.
    """

    if not is_well_formed_bootstrap_nonce(nonce):
        raise ValueError("Not a well-formed bootstrap nonce")
    if not derivation_key:
        raise ValueError("A session capability derivation key is required")

    mac = hmac.new(
        derivation_key.encode("utf-8"),
        _DERIVATION_CONTEXT + nonce.encode("ascii"),
        hashlib.sha256,
    )
    # 32 bytes of HMAC output is exactly the entropy a minted capability carries,
    # and its unpadded Base64 rendering is exactly ``CAPABILITY_LENGTH``.
    capability = base64.urlsafe_b64encode(mac.digest()).decode("ascii").rstrip("=")
    if len(capability) != CAPABILITY_LENGTH:  # pragma: no cover - defensive
        raise RuntimeError("Session capability derivation produced an unexpected length")
    return capability


def is_well_formed_capability(value: object) -> bool:
    """Whether ``value`` could be a capability this server minted.

    This is a shape check, not an authentication check: it says the value is a
    string of the right length drawn from the right alphabet. It deliberately
    does not say the value is *correct* for any attempt, which only a digest
    comparison against a persisted row can answer.

    A malformed value is refused before any comparison so that a truncated,
    padded, or non-string capability cannot reach the digest step at all.
    """

    if not isinstance(value, str):
        return False
    if len(value) != CAPABILITY_LENGTH:
        return False
    return _CAPABILITY_ALPHABET.issuperset(value)


def digest_session_capability(capability: str) -> str:
    """Reduce a capability to the SHA-256 hex digest that is persisted.

    The digest is deterministic and unsalted on purpose: verification has to
    recompute it from the presented capability and compare, so there is nothing
    to look up and no per-row salt to store. The input is 256 bits of CSPRNG
    output, so the absence of a salt costs nothing.

    Args:
        capability: The raw capability, as minted or as presented.

    Returns:
        The lowercase 64-character hex digest.

    Raises:
        ValueError: The value is not a well-formed capability. Refusing here
            keeps a malformed value from being digested into a plausible-looking
            row value.
    """

    if not is_well_formed_capability(capability):
        raise ValueError("Not a well-formed session capability")
    return hashlib.sha256(capability.encode("utf-8")).hexdigest()


def is_well_formed_digest(value: object) -> bool:
    """Whether ``value`` could be a digest this module produced.

    Used to refuse a corrupted or hand-edited persisted value rather than
    comparing against it, so a row that does not hold a real digest fails closed.
    """

    if not isinstance(value, str):
        return False
    if len(value) != DIGEST_LENGTH:
        return False
    return _DIGEST_ALPHABET.issuperset(value)


def capability_matches_digest(capability: str, stored_digest: str | None) -> bool:
    """Whether a presented capability is the one the stored digest belongs to.

    Fails closed on every unusable input: a missing digest (no browser holds
    ownership), a malformed digest (a corrupted row), and a malformed capability
    all return ``False`` rather than raising or guessing.

    The comparison itself is ``secrets.compare_digest``, so the time taken does
    not depend on how much of the digest matched.

    Args:
        capability: The raw capability presented by the browser.
        stored_digest: The value read from
            ``assessment_attempts.active_session_id_hash``.

    Returns:
        ``True`` only when the digest of ``capability`` equals ``stored_digest``.
    """

    if not is_well_formed_digest(stored_digest):
        return False
    if not is_well_formed_capability(capability):
        return False
    return secrets.compare_digest(digest_session_capability(capability), stored_digest)


def is_capability_expired(deadline_at: datetime | None, now: datetime) -> bool:
    """Whether the attempt's own deadline has passed.

    The capability has no independent expiry; it lives exactly as long as the
    attempt is re-enterable, and section 5.3 (page 5) makes the individual server
    deadline the authority for that. A missing deadline is treated as expired,
    because an ``In Progress`` attempt without a deadline is a corrupt row and
    the safe reading of a corrupt row is "not usable".

    Args:
        deadline_at: The attempt's persisted ``deadline_at``.
        now: The server instant to compare against.

    Returns:
        ``True`` when the deadline is absent or has been reached.
    """

    if deadline_at is None:
        return True
    if deadline_at.tzinfo is None or deadline_at.utcoffset() is None:
        deadline_at = deadline_at.replace(tzinfo=timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        now = now.replace(tzinfo=timezone.utc)
    return now >= deadline_at
