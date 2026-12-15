"""Validated configuration for the scheduled assessment timeout worker (Issue #139).

This worker has its own enable flag, poll interval, and batch size. It
deliberately does not reuse ``RETENTION_WORKER_ENABLED`` or any retention or
storage setting: the two workers process unrelated workloads, and a deployment
must be able to enable one without enabling the other.

Configuration is read from the supplied mapping (normally ``os.environ``). This
module never reads ``.env`` files and never logs or returns secret values.

Operational defaults, not product requirements
----------------------------------------------
Neither the approved PRD nor Issue #139 defines a polling interval or a
guaranteed maximum scheduler delay. The 60-second default below mirrors the
existing retention worker convention and is an operational default only: a
deployment may change it, and nothing in the product promises that an expired
attempt is finalized within any particular delay. The persisted server deadline
remains authoritative; the interval only decides how often it is checked.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from typing import Mapping

from app.core.config import DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE
from app.worker.config import InvalidWorkerConfiguration

WORKER_ENABLED_ENV = "ASSESSMENT_TIMEOUT_WORKER_ENABLED"
POLL_INTERVAL_ENV = "ASSESSMENT_TIMEOUT_WORKER_POLL_INTERVAL_SECONDS"
BATCH_SIZE_ENV = "ASSESSMENT_TIMEOUT_WORKER_BATCH_SIZE"

# Operational default only; see the module docstring.
DEFAULT_POLL_INTERVAL_SECONDS = 60.0

# The batch bound is the same engineering default Issue #138 uses, so the worker
# and a direct caller of the batch service bound one run the same way.
DEFAULT_BATCH_SIZE = DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", ""})


@dataclass(frozen=True)
class AssessmentTimeoutWorkerConfig:
    """Immutable, validated settings for one worker process."""

    enabled: bool
    poll_interval_seconds: float
    batch_size: int


def _flag(environ: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = environ.get(name)
    if raw is None:
        return default
    normalized = str(raw).strip().casefold()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    raise InvalidWorkerConfiguration(f"{name} must be a boolean value")


def _positive_int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise InvalidWorkerConfiguration(f"{name} must be a positive integer") from None
    if value <= 0:
        raise InvalidWorkerConfiguration(f"{name} must be a positive integer")
    return value


def _positive_float(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        raise InvalidWorkerConfiguration(f"{name} must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise InvalidWorkerConfiguration(f"{name} must be a positive number")
    return value


def load_assessment_timeout_worker_config(
    environ: Mapping[str, str] | None = None,
) -> AssessmentTimeoutWorkerConfig:
    """Validate and return worker settings, enabled by default.

    A malformed value is reported rather than silently replaced with the default,
    so a deployment that asks for an unbounded or zero interval is told the
    setting is invalid instead of being given a bound it did not ask for.
    """

    source = os.environ if environ is None else environ
    return AssessmentTimeoutWorkerConfig(
        enabled=_flag(source, WORKER_ENABLED_ENV, default=True),
        poll_interval_seconds=_positive_float(
            source, POLL_INTERVAL_ENV, DEFAULT_POLL_INTERVAL_SECONDS
        ),
        batch_size=_positive_int(source, BATCH_SIZE_ENV, DEFAULT_BATCH_SIZE),
    )
