"""Application exception boundary for request-validation failures.

FastAPI's default ``RequestValidationError`` handler copies Pydantic's
``exc.errors()`` into the 422 body, and each error dict carries an ``input`` key
holding the value that was rejected. For an ordinary field that is a convenience.
For an ownership key it is a disclosure: a client that sends its live
``session_id`` under the wrong field name -- ``sessionId`` instead of
``session_id``, or a session id pasted into another field -- gets that value
echoed back verbatim, and a 422 body is exactly what error trackers, APM tools,
and analytics capture. Issue #144 promises the raw ``session_id`` never appears
in a ``422``, a log line, or an API response.

``input`` is therefore dropped from *every* validation error, whatever its type.
Restricting the rule to ``extra_forbidden`` would leave the guarantee true only
for the field names someone remembered to enumerate: a session id in the wrong
place fails ``uuid_parsing`` instead and would be echoed just as readily.
``type``, ``loc``, ``msg``, ``ctx``, and ``url`` all survive, so a client still
learns what was wrong and where -- which is what it needs, because the submitted
value is the one thing it already knows: it sent it.

Nothing is logged here. The handler returns a response and writes no log line, so
a rejected ownership key cannot reach the logs through this path either.
"""

from typing import Any

from fastapi import Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

# The one key in a Pydantic error dict that reproduces a submitted value.
_SUBMITTED_VALUE_KEY = "input"


def _without_submitted_value(error: Any) -> Any:
    """Return one validation error with the submitted value removed.

    Non-dict entries are passed through untouched: Pydantic always produces
    dicts, but this handler sits on a public boundary and must not raise on a
    shape it did not expect.
    """

    if not isinstance(error, dict):
        return error
    if _SUBMITTED_VALUE_KEY not in error:
        return error
    return {
        key: value for key, value in error.items() if key != _SUBMITTED_VALUE_KEY
    }


async def request_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Answer a validation failure without echoing any submitted value.

    ``jsonable_encoder`` is applied for the same reason FastAPI's default handler
    applies it: a ``ctx`` entry can hold a non-JSON value such as a ``ValueError``.
    """

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "detail": jsonable_encoder(
                [_without_submitted_value(error) for error in exc.errors()]
            )
        },
    )
