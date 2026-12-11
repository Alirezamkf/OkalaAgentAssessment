"""Finalize active recording metadata after an authoritative attempt ending."""

from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.recording_metadata import RecordingMetadata, RecordingStatus

__all__ = [
    "InconsistentRecordingFinalizationStateError",
    "RecordingFinalizationError",
    "finalize_attempt_recordings",
]

RECORDING_SOURCES = ("webcam", "screen")


class RecordingFinalizationError(Exception):
    """Base class for recording-finalization failures."""


class InconsistentRecordingFinalizationStateError(RecordingFinalizationError):
    """A terminal attempt has recording metadata in a nonterminal state."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def finalize_attempt_recordings(
    db: Session,
    attempt_id: int,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    """Complete only sources still recording for an already-ended attempt.

    This function owns no transaction boundary: it neither commits nor rolls
    back. The caller must invoke it after the authoritative attempt transition
    and commit or roll back the attempt and recording changes together.

    Missing rows stay missing. Completed, Interrupted, and Failed sources are
    preserved independently. Pending or Starting rows contradict the terminal
    attempt and raise so the caller can roll back. A RecordingGap event has no
    special handling: a recovered source is simply Recording and completes here.
    """

    recordings = db.scalars(
        select(RecordingMetadata)
        .where(
            RecordingMetadata.attempt_id == attempt_id,
            RecordingMetadata.source.in_(RECORDING_SOURCES),
        )
        .order_by(RecordingMetadata.source)
        .with_for_update()
    ).all()

    seen_sources: set[str] = set()
    for recording in recordings:
        if recording.source in seen_sources:
            raise InconsistentRecordingFinalizationStateError(
                f"Attempt {attempt_id} has duplicate {recording.source} recording metadata"
            )
        seen_sources.add(recording.source)

        if recording.status in (RecordingStatus.PENDING, RecordingStatus.STARTING):
            raise InconsistentRecordingFinalizationStateError(
                f"Attempt {attempt_id} ended while {recording.source} recording "
                f"was {recording.status.value}"
            )
        if (
            recording.status is RecordingStatus.RECORDING
            and recording.ended_at is not None
        ):
            raise InconsistentRecordingFinalizationStateError(
                f"Attempt {attempt_id} has an active {recording.source} recording "
                "with an end timestamp"
            )

    clock = now_fn or _utc_now
    changed = False
    for recording in recordings:
        if recording.status is not RecordingStatus.RECORDING:
            continue
        recording.transition_to(RecordingStatus.COMPLETED)
        recording.ended_at = _as_utc(clock())
        changed = True

    if changed:
        db.flush()
