import os
import math
from typing import Mapping

from pydantic import SecretStr


INITIAL_HR_MANAGEMENT_USERNAME_ENV = "INITIAL_HR_MANAGEMENT_USERNAME"
INITIAL_HR_MANAGEMENT_PASSWORD_ENV = "INITIAL_HR_MANAGEMENT_PASSWORD"


DEFAULT_AGENT_SERVICE_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_AGENT_SERVICE_REQUEST_TIMEOUT_SECONDS = 35.0

# Keep the existing setting name so Technical Support session behavior and
# deployments remain unchanged. It currently configures both independent stores.
DEFAULT_HR_SESSION_LIFETIME_SECONDS = 900
HR_SESSION_LIFETIME_SECONDS_ENV = "HR_SESSION_LIFETIME_SECONDS"

# Engineering defaults, not approved product requirements: the PRD specifies
# PNG/JPEG only but no numeric image limits. Change via environment settings.
DEFAULT_QUESTION_IMAGE_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_QUESTION_IMAGE_MAX_PIXELS = 20_000_000
QUESTION_IMAGE_MAX_BYTES_ENV = "QUESTION_IMAGE_MAX_BYTES"
QUESTION_IMAGE_MAX_PIXELS_ENV = "QUESTION_IMAGE_MAX_PIXELS"

# Engineering default, not an approved product requirement: the PRD specifies no
# batch size. A bound is required so one run cannot load every expired attempt, and
# the value is a deployment concern rather than a product rule. Change via
# environment settings.
DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE = 25
ASSESSMENT_TIMEOUT_BATCH_SIZE_ENV = "ASSESSMENT_TIMEOUT_BATCH_SIZE"


def load_agent_service_shared_secret(
    environ: Mapping[str, str] | None = None,
) -> SecretStr | None:
    source = os.environ if environ is None else environ
    value = source.get("AGENT_SERVICE_SHARED_SECRET", "").strip()
    return SecretStr(value) if value else None


SESSION_CAPABILITY_DERIVATION_SECRET_ENV = "SESSION_CAPABILITY_DERIVATION_SECRET"
MIN_SESSION_CAPABILITY_DERIVATION_SECRET_LENGTH = 32


def load_session_capability_derivation_secret(
    environ: Mapping[str, str] | None = None,
) -> SecretStr | None:
    """Load the dedicated key that derives session capabilities (Issue #144).

    A browser that never received the response carrying its capability has to be
    handed the same value again, or the attempt is lost to a dropped connection.
    That requires a value the server can recompute instead of remember, so the
    capability is derived from this key and a client-generated bootstrap nonce.

    The key is deliberately its own secret. Reusing the invitation token, the
    database credentials, or the Agent Service shared secret would fuse two
    unrelated trust boundaries: rotating either of those would silently invalidate
    every live session, and a leak of either would hand over session ownership.

    Returns:
        The key as a ``SecretStr``, or ``None`` when unset. ``None`` is returned
        rather than an empty key so the caller can refuse the ownership flow
        instead of deriving every capability from a value an attacker also knows.
        A refusal leaves the attempt unowned, which is recoverable; a claim made
        without a key would not be.

    Raises:
        ValueError: The value is set but shorter than 32 characters. A short key
            would make a derived capability guessable to anyone who learns one
            nonce, so it is rejected at load time rather than stretched.
    """

    source = os.environ if environ is None else environ
    value = source.get(SESSION_CAPABILITY_DERIVATION_SECRET_ENV, "").strip()
    if not value:
        return None
    if len(value) < MIN_SESSION_CAPABILITY_DERIVATION_SECRET_LENGTH:
        raise ValueError(
            f"{SESSION_CAPABILITY_DERIVATION_SECRET_ENV} must be at least "
            f"{MIN_SESSION_CAPABILITY_DERIVATION_SECRET_LENGTH} characters"
        )
    return SecretStr(value)


def load_initial_hr_management_credentials(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, SecretStr]:
    """Load required bootstrap credentials without exposing the password."""

    source = os.environ if environ is None else environ
    username = source.get(INITIAL_HR_MANAGEMENT_USERNAME_ENV, "").strip()
    password = source.get(INITIAL_HR_MANAGEMENT_PASSWORD_ENV, "")
    if not username or not password.strip():
        raise RuntimeError(
            "INITIAL_HR_MANAGEMENT_USERNAME and "
            "INITIAL_HR_MANAGEMENT_PASSWORD are required"
        )
    return username, SecretStr(password)


class Settings:
    environment: str = os.getenv("ENVIRONMENT", "development")
    frontend_origins: list[str] = [
        origin.strip()
        for origin in os.getenv("FRONTEND_URL", "http://localhost:3000").split(",")
        if origin.strip()
    ]
    database_url: str = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    agent_service_url: str = os.getenv("AGENT_SERVICE_URL", "http://localhost:8001")
    agent_service_shared_secret: SecretStr | None = load_agent_service_shared_secret()
    # Iran is the project's configured default region; override for another deployment.
    candidate_phone_region: str | None = os.getenv("CANDIDATE_PHONE_REGION", "IR") or None


settings = Settings()


def _positive_setting(
    environ: Mapping[str, str], name: str, default: int
) -> int:
    raw = environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def load_hr_session_lifetime_seconds(
    environ: Mapping[str, str] | None = None,
) -> int:
    """Load the configured session lifetime from the supplied mapping."""

    source = os.environ if environ is None else environ
    return _positive_setting(
        source,
        HR_SESSION_LIFETIME_SECONDS_ENV,
        DEFAULT_HR_SESSION_LIFETIME_SECONDS,
    )


def load_question_image_limits(
    environ: Mapping[str, str] | None = None,
) -> tuple[int, int]:
    """Load bounded question-image limits from the supplied mapping."""

    source = os.environ if environ is None else environ
    return (
        _positive_setting(
            source, QUESTION_IMAGE_MAX_BYTES_ENV, DEFAULT_QUESTION_IMAGE_MAX_BYTES
        ),
        _positive_setting(
            source, QUESTION_IMAGE_MAX_PIXELS_ENV, DEFAULT_QUESTION_IMAGE_MAX_PIXELS
        ),
    )


def load_assessment_timeout_batch_size(
    environ: Mapping[str, str] | None = None,
) -> int:
    """Load the configured expired-attempt batch size.

    The batch size bounds how many attempts one run may load, so it must be a
    positive integer. A malformed or non-positive value is rejected rather than
    silently replaced with the default: a deployment that asks for an unbounded
    scan must be told the setting is invalid, not given a bound it did not ask for.
    """

    source = os.environ if environ is None else environ
    return _positive_setting(
        source,
        ASSESSMENT_TIMEOUT_BATCH_SIZE_ENV,
        DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE,
    )


def load_agent_service_timeouts(
    environ: Mapping[str, str] | None = None,
) -> tuple[float, float]:
    """Load positive Agent Service connect and request timeouts in seconds.

    Validation happens when the Agent client is constructed, not while the
    Backend starts, so unrelated Backend routes remain available if these
    optional integration settings are malformed.
    """

    source = os.environ if environ is None else environ
    values: list[float] = []
    for name, default in (
        (
            "AGENT_SERVICE_CONNECT_TIMEOUT_SECONDS",
            DEFAULT_AGENT_SERVICE_CONNECT_TIMEOUT_SECONDS,
        ),
        (
            "AGENT_SERVICE_REQUEST_TIMEOUT_SECONDS",
            DEFAULT_AGENT_SERVICE_REQUEST_TIMEOUT_SECONDS,
        ),
    ):
        try:
            value = float(source.get(name, str(default)))
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a positive number") from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be a positive number")
        values.append(value)
    return values[0], values[1]
