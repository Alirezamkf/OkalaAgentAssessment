"""Validated configuration for the retention worker.

The worker is fail-closed: destructive processing stays disabled unless the
deployment explicitly sets ``RETENTION_WORKER_ENABLED`` to a truthy value.
Enabling the worker is a technical precondition only. The PRD's DD-14 retention
assumption still requires recorded business approval before production
activation, and the worker does not create or imitate an approval record.

Configuration is read from the supplied mapping (normally ``os.environ``).
This module never reads ``.env`` files and never logs or returns secret values.
"""

from dataclasses import dataclass
import math
import os
from typing import Mapping

from app.services.retention_purge import (
    PURGE_ENABLED_ENV,
    PURGE_POLICY_APPROVED_ENV,
    load_purge_policy,
)

WORKER_ENABLED_ENV = "RETENTION_WORKER_ENABLED"
POLL_INTERVAL_ENV = "RETENTION_WORKER_POLL_INTERVAL_SECONDS"
BATCH_SIZE_ENV = "RETENTION_WORKER_BATCH_SIZE"
LEASE_SECONDS_ENV = "RETENTION_WORKER_LEASE_SECONDS"

DEFAULT_POLL_INTERVAL_SECONDS = 60.0
DEFAULT_BATCH_SIZE = 10
DEFAULT_LEASE_SECONDS = 300

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", ""})


class InvalidWorkerConfiguration(ValueError):
    """A worker setting is missing, malformed, or outside a safe range."""


@dataclass(frozen=True)
class RetentionWorkerConfig:
    """Immutable, validated settings for one worker process."""

    enabled: bool
    poll_interval_seconds: float
    batch_size: int
    lease_seconds: int
    purge_allowed: bool = False

    @property
    def allows_destructive_processing(self) -> bool:
        """Whether this configuration permits claims and deletion."""

        return self.enabled and self.purge_allowed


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


def load_worker_config(environ: Mapping[str, str] | None = None) -> RetentionWorkerConfig:
    """Validate and return worker settings, with destructive processing off by default."""

    source = os.environ if environ is None else environ
    purge_allowed = load_purge_policy(source).allows_purge
    config = RetentionWorkerConfig(
        enabled=_flag(source, WORKER_ENABLED_ENV),
        poll_interval_seconds=_positive_float(
            source, POLL_INTERVAL_ENV, DEFAULT_POLL_INTERVAL_SECONDS
        ),
        batch_size=_positive_int(source, BATCH_SIZE_ENV, DEFAULT_BATCH_SIZE),
        lease_seconds=_positive_int(source, LEASE_SECONDS_ENV, DEFAULT_LEASE_SECONDS),
        purge_allowed=purge_allowed,
    )
    if config.enabled and not purge_allowed:
        raise InvalidWorkerConfiguration(
            "Retention worker is enabled but the purge policy is not explicitly "
            f"enabled and approved; set {PURGE_ENABLED_ENV} and "
            f"{PURGE_POLICY_APPROVED_ENV} only after DD-14 business approval"
        )
    return config
