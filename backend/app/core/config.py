import os
import math
from typing import Mapping

from pydantic import SecretStr


INITIAL_HR_MANAGEMENT_USERNAME_ENV = "INITIAL_HR_MANAGEMENT_USERNAME"
INITIAL_HR_MANAGEMENT_PASSWORD_ENV = "INITIAL_HR_MANAGEMENT_PASSWORD"


DEFAULT_AGENT_SERVICE_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_AGENT_SERVICE_REQUEST_TIMEOUT_SECONDS = 35.0

# Upper bound for one Technical health dependency probe. The health route must
# answer even when a dependency hangs, so every probe is bounded by this value.
DEFAULT_HEALTH_CHECK_TIMEOUT_SECONDS = 3.0
HEALTH_CHECK_TIMEOUT_SECONDS_ENV = "HEALTH_CHECK_TIMEOUT_SECONDS"

# How many recent operational events the in-process diagnostics buffer keeps.
# Engineering default, not an approved product requirement: the PRD specifies no
# retention size for operational events. Change via the environment setting.
DEFAULT_OPERATIONAL_EVENT_BUFFER_SIZE = 500
OPERATIONAL_EVENT_BUFFER_SIZE_ENV = "OPERATIONAL_EVENT_BUFFER_SIZE"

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


def load_health_check_timeout_seconds(
    environ: Mapping[str, str] | None = None,
) -> float:
    """Load the positive upper bound for one health dependency probe.

    A malformed value is rejected rather than replaced with the default, so a
    deployment that asks for an unbounded probe is told the setting is invalid.
    """

    source = os.environ if environ is None else environ
    raw = source.get(HEALTH_CHECK_TIMEOUT_SECONDS_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_HEALTH_CHECK_TIMEOUT_SECONDS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(
            f"{HEALTH_CHECK_TIMEOUT_SECONDS_ENV} must be a positive number"
        ) from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{HEALTH_CHECK_TIMEOUT_SECONDS_ENV} must be a positive number")
    return value


def load_operational_event_buffer_size(
    environ: Mapping[str, str] | None = None,
) -> int:
    """Load the positive bound on recent operational events kept in memory."""

    source = os.environ if environ is None else environ
    return _positive_setting(
        source,
        OPERATIONAL_EVENT_BUFFER_SIZE_ENV,
        DEFAULT_OPERATIONAL_EVENT_BUFFER_SIZE,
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
