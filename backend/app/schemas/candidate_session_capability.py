"""Issue #144: session capability fields for the candidate recording contract.

Scope
-----
This module defines the field that carries a session capability across the
existing candidate recording-session boundary, and nothing else. It performs no
database access, takes no lock, produces no capability, and decides no ownership
question; ``app.services.candidate_reentry`` owns all of that.

Why the capability rides on the existing contract
-------------------------------------------------
Issue #144 forbids a new endpoint, and the browser has to present its capability
*before* it initializes either recording source. The recording-session contract
is the only existing candidate-facing exchange that already runs at that point in
the flow, is already authenticated by the invitation bearer token, and is already
called twice (once per source). It is therefore the place the capability is
presented.

Who generates the capability
----------------------------
The browser. It generates 32 bytes from ``crypto.getRandomValues``, encodes them
as 43 URL-safe Base64 characters without padding, persists the value in
session-scoped storage, and sends it on the first request and every retry. The
Backend only checks the shape, hashes the value, and compares the hash to the
persisted digest. The Backend never generates, derives, recovers, or returns the
raw capability.

There is no bootstrap nonce. An earlier design carried one so the server could
derive and re-issue the capability after a lost response; that design let any
browser that learned the nonce recompute the owner's capability, so it was
removed along with the derivation key.

Why ``session_id`` is still not the capability
----------------------------------------------
Issue #113 established ``session_id`` as a client-chosen correlation identifier
with no authority. That does not change: a client-chosen value cannot prove
ownership because any second browser can choose the same one. The capability is a
separate secret the browser keeps to itself. Both are present in the request, and
only the capability is authoritative.

Why the capability is kept out of ``repr()``
--------------------------------------------
The capability is a bearer credential: whoever holds it owns a live assessment.
Pydantic echoes field values in ``repr()``, and request models are routinely
logged. The request model therefore overrides ``__repr_args__`` to drop the
capability, the same way Issue #109's start request hides the invitation token.
The value is still available through ``model_dump()``, because the service has to
digest it; the protection is aimed at the representations that get logged.
"""

from typing import Annotated, Iterator

from pydantic import Field, SkipValidation

from app.schemas.base import StrictModel

# The capability is a bearer credential, so it is never validated inside Pydantic:
# a model-level validator would echo the offending value into a 422 body and,
# through request logging, into the logs. The shape is checked by the service
# through ``app.services.session_capability.is_well_formed_capability``, which
# raises a fixed domain error carrying no input.
_UnvalidatedCapability = Annotated[str | None, SkipValidation]


class SessionCapabilityRequestFields(StrictModel):
    """The capability a browser presents to claim or keep a session.

    ``session_capability`` is optional at the schema level because a request that
    omits it must still be *refused by the service* rather than rejected by the
    parser. Making it required here would turn a missing capability into a 422
    that distinguishes it from a wrong one, which section 9 (page 12) does not
    want.

    Unknown fields remain rejected by ``StrictModel``, so a smuggled
    ``active_session_id_hash``, ``attempt_id``, ``candidate_id``, or ``is_owner``
    cannot enter through this contract.
    """

    session_capability: _UnvalidatedCapability = Field(
        default=None,
        description=(
            "Browser-generated session capability: 32 CSPRNG bytes as 43 "
            "URL-safe Base64 characters. Required to claim or keep ownership of "
            "an active attempt. Never a client-chosen session id."
        ),
    )

    def __repr_args__(self) -> "Iterator[tuple[str, object]]":
        """Render every field except the bearer capability."""

        for name, value in super().__repr_args__():
            if name != "session_capability":
                yield name, value


class SessionCapabilityResponseFields(StrictModel):
    """The response half of the contract, which never carries the capability.

    The browser already holds the capability it generated, so there is nothing for
    the Backend to hand back. The field is retained as a permanently ``None``
    compatibility slot: the Frontend contract documents it as always null, and
    keeping it means a client that still reads the key does not break while the
    value it reads is never a credential.

    Deliberately absent: the persisted digest, the attempt id, the candidate id,
    the invitation token, and every recording field. The digest is what the server
    stores so that it never has to store the capability; returning it would defeat
    the point.
    """

    session_capability: str | None = None

    def __repr_args__(self) -> "Iterator[tuple[str, object]]":
        """Render every field except the capability slot."""

        for name, value in super().__repr_args__():
            if name != "session_capability":
                yield name, value
