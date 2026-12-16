"""Private local-disk provider for finalized recording files."""

from collections.abc import Iterator
from pathlib import Path

from app.storage.recording_access_storage import RecordingResourceStorage
from app.services.candidate_recording_media import recording_root


class UnavailableRecordingResourceStorage:
    """Safe fallback when no recording storage provider is configured."""

    def has_live_resource(self, reference: str) -> bool:
        return False

    def has_finalized_resource(self, reference: str) -> bool:
        return False

    def finalized_size(self, reference: str) -> int | None:
        return None

    def stream_finalized_resource(self, reference: str, start: int, length: int, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        return iter(())


class LocalRecordingResourceStorage:
    """Filesystem-backed provider rooted under private application storage."""

    def _path(self, reference: str) -> Path | None:
        if not reference or Path(reference).is_absolute():
            return None
        root = recording_root().resolve()
        path = (root / reference).resolve()
        if root not in path.parents or path.suffix != ".webm" or path.name != "final.webm":
            return None
        return path

    def has_live_resource(self, reference: str) -> bool:
        return False

    def has_finalized_resource(self, reference: str) -> bool:
        path = self._path(reference)
        return path is not None and path.is_file() and path.stat().st_size > 0

    def finalized_size(self, reference: str) -> int | None:
        path = self._path(reference)
        if path is None or not path.is_file():
            return None
        return path.stat().st_size

    def stream_finalized_resource(self, reference: str, start: int, length: int, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        path = self._path(reference)
        if path is None:
            return iter(())

        def chunks():
            remaining = length
            with path.open("rb") as media:
                media.seek(start)
                while remaining:
                    block = media.read(min(chunk_size, remaining))
                    if not block:
                        break
                    remaining -= len(block)
                    yield block
        return chunks()


def get_recording_resource_storage() -> RecordingResourceStorage:
    """Return the configured private local-disk provider."""

    return LocalRecordingResourceStorage()
