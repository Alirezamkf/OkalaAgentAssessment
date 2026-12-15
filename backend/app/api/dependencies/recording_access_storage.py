"""Default fail-closed storage dependency for recording availability APIs.

A concrete storage provider is intentionally not selected by the backend
contract. Deployments and tests may override this dependency with an injected
provider. Until then, resources are reported unavailable rather than exposing
or fabricating playback locations.
"""

from app.storage.recording_access_storage import RecordingResourceStorage


class UnavailableRecordingResourceStorage:
    """Safe fallback when no recording storage provider is configured."""

    def has_live_resource(self, reference: str) -> bool:
        return False

    def has_finalized_resource(self, reference: str) -> bool:
        return False


def get_recording_resource_storage() -> RecordingResourceStorage:
    """Return the configured provider, or a fail-closed unavailable provider."""

    return UnavailableRecordingResourceStorage()
