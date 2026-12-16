"""Minimal local-disk storage for candidate recording chunks."""

from __future__ import annotations

import os
from pathlib import Path


def recording_root() -> Path:
    root = Path(os.getenv("CANDIDATE_RECORDING_STORAGE_DIR", "./data/recordings"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def chunk_path(attempt_id: int, source: str, chunk_index: int) -> Path:
    if source not in {"webcam", "screen"} or chunk_index < 0:
        raise ValueError("invalid recording chunk")
    directory = recording_root() / str(attempt_id) / source
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{chunk_index:012d}.chunk"


def persist_chunk(*, attempt_id: int, source: str, chunk_index: int, upload) -> tuple[Path, int, bool]:
    """Persist one chunk atomically; return path, bytes, and duplicate flag."""
    destination = chunk_path(attempt_id, source, chunk_index)
    if destination.exists():
        size = 0
        with destination.open("rb") as existing:
            while True:
                incoming = upload.read(1024 * 1024)
                stored = existing.read(len(incoming)) if incoming else b""
                if incoming != stored:
                    raise ValueError("recording chunk retry does not match stored bytes")
                if not incoming:
                    if existing.read(1):
                        raise ValueError("recording chunk retry is shorter than stored bytes")
                    break
                size += len(incoming)
        return destination, size, True
    temporary = destination.with_suffix(".part")
    size = 0
    try:
        with temporary.open("wb") as target:
            while True:
                data = upload.read(1024 * 1024)
                if not data:
                    break
                target.write(data)
                size += len(data)
        if size == 0:
            temporary.unlink(missing_ok=True)
            raise ValueError("empty recording chunk")
        temporary.replace(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return destination, size, False


def finalize_recording(*, attempt_id: int, source: str) -> tuple[str, int, str]:
    """Atomically join the ordered MediaRecorder byte stream into a playable WebM.

    A missing index refuses finalization. The reference returned to callers is
    relative to the configured private recording root and is never an API URL.
    """
    directory = recording_root() / str(attempt_id) / source
    chunks = sorted(directory.glob("*.chunk"))
    if not chunks or [int(path.stem) for path in chunks] != list(range(len(chunks))):
        raise ValueError("recording chunks are missing or out of order")

    final_path = directory / "final.webm"
    temporary = directory / "final.webm.part"
    size = 0
    try:
        with temporary.open("wb") as target:
            for chunk in chunks:
                with chunk.open("rb") as source_file:
                    while data := source_file.read(1024 * 1024):
                        target.write(data)
                        size += len(data)
            target.flush()
            os.fsync(target.fileno())
        if size == 0:
            raise ValueError("recording is empty")
        with temporary.open("rb") as assembled:
            if assembled.read(4) != b"\x1a\x45\xdf\xa3":
                raise ValueError("recording is not a WebM stream")
        temporary.replace(final_path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return final_path.relative_to(recording_root()).as_posix(), size, "video/webm"
