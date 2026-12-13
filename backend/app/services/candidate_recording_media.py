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
        return destination, destination.stat().st_size, True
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
