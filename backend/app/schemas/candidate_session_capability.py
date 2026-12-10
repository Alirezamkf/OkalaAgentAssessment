"""Issue #144: session capability fields for the candidate recording contract.

Scope
-----
This module defines the fields that carry a session capability and its bootstrap
nonce across the existing candidate recording-session boundary, and nothing else.
It performs no database access, takes no lock, produces no capability, and
decides no ownership question; ``app.services.candidate_reentry`` owns all of that.

Why the capability rides on the existing contract
-------------------------------------------------
Issue #144 forbids a new endpoint, and the initial browser has to receive the
capability *before* it initializes either recording source. The recording-session
contract is the only existing candidate-facing exchange that already runs at that
point in the flow, is already authenticated by the invitation bearer token, and
is already called twice (once per source). It is therefore the place the
capability is handed over and presented back.

Why ``session_id`` is still not the capability
----------------------------------------------
Issue #113 established ``session_id`` as a client-chosen correlation identifier
with no authority. That does not change: a client-chosen value cannot prove
ownership because any second browser can choose the same one. The capability is
a separate, server-generated field. Both are present in the request, and only the
capability is authoritative.

Why the capability is kept out of ``repr()``
--------------------------------------------
The capability is a bearer credential: whoever holds it owns a live assessment.
Pydantic echoes field values in ``repr()``, and request models are routinely
logged. Both models therefore override ``__repr_args__`` to drop the capability,
the same way Issue #109's start request hides the invitation token. The value is
still available through ``model_dump()``, because the service has to digest it;
the protection is aimed at the representations that get logged.

Why the response carries it only on a handoff
---------------------------------------------
Returning the capability on every response would put it in every log, proxy
trace, and browser devtools entry for the whole attempt. It is therefore an
optional field that is populated only when this call is the one that handed
ownership over, and is ``None`` on every ordinary status update.
"""

from typing import Annotated, Iterator

from pydantic import Field, SkipValidation

from app.schemas.base import StrictModel

# The capability is a bearer credential, so it is never validated inside Pydantic:
# a model-level validator would echo the offending value into a 422 body and,
# through request logging, into the logs. The shape is checked by the service
# through ``app.services.session_capability.is_well_formed_capability``, which
# raises a fixed domain error carrying no input.
#
# ``Annotated[..., SkipValidation]`` is used rather than the bare marker because
# Pydantic 2.14 rejects a second bare ``SkipValidation`` field in one model
# ("Input should be a dictionary or an instance of SkipValidation"), and this model
# carries two unvalidated credential-shaped fields.
_UnvalidatedCapability = Annotated[str | None, SkipValidation]

# The bootstrap nonce is not a credential, but it is the input the capability is
# derived from, so it gets the same treatment: no Pydantic validator, no echo in a
# 422 body, and no appearance in ``repr()``. A nonce in a log is not enough to own
# an attempt, but it is one half of the derivation and there is no reason to
# publish it.
_UnvalidatedNonce = Annotated[str | None, SkipValidation]


class SessionCapabilityRequestFields(StrictModel):
    """The capability a browser presents, and the nonce it bootstraps with.

    ``session_capability`` is optional at the schema level because the field is
    absent on the very first call of a session that has not yet been handed
    ownership, and because a request that omits it must still be *refused by the
    service* rather than rejected by the parser. Making it required here would
    turn a missing capability into a 422 that distinguishes it from a wrong one,
    which section 9 (page 12) does not want.

    ``bootstrap_nonce`` is the client-generated, stable identity for one browser's
    attempt to open a session. It exists so a lost initial response can be
    recovered: the server derives the capability from it, so the same browser
    retrying with the same nonce gets the same value back. It is deliberately
    *not* an ownership credential. Any browser can choose any nonce, so the nonce
    proves nothing on its own; only the derived capability, which requires the
    server's derivation key, can match the persisted digest.

    Unknown fields remain rejected by ``StrictModel``, so a smuggled
    ``active_session_id_hash``, ``attempt_id``, ``candidate_id``, or ``is_owner``
    cannot enter through this contract.
    """

    session_capability: _UnvalidatedCapability = Field(
        default=None,
        description=(
            "Server-generated session capability. Required to claim or keep "
            "ownership of an active attempt. Never a client-chosen session id."
        ),
    )
    bootstrap_nonce: _UnvalidatedNonce = Field(
        default=None,
        description=(
            "Client-generated, stable bootstrap nonce for this browser. Used only "
            "to derive the session capability so a lost response can be recovered. "
            "Carries no ownership authority on its own."
        ),
    )

    def __repr_args__(self) -> "Iterator[tuple[str, object]]":
        """Render every field except the bearer capability and the nonce."""

        for name, value in super().__repr_args__():
            if name not in {"session_capability", "bootstrap_nonce"}:
                yield name, value


class SessionCapabilityResponseFields(StrictModel):
    """The capability handed to the browser that owns the session.

    ``session_capability`` is populated only on the response that established
    ownership: the initial handoff, or the re-entry that took an unowned
    attempt. It is ``None`` on every ordinary update, so the credential is not
    repeated on each call.

    Deliberately absent: the persisted digest, the attempt id, the candidate id,
    the invitation token, and every recording field. The digest is what the
    server stores so that it never has to store this value; returning both would
    defeat the point.
    """

    session_capability: str | None = None

    def __repr_args__(self) -> "Iterator[tuple[str, object]]":
        """Render every field except the bearer capability."""

        for name, value in super().__repr_args__():
            if name != "session_capability":
                yield name, value
