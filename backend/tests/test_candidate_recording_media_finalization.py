from io import BytesIO

import pytest

from app.services.candidate_recording_media import (
    finalize_recording,
    persist_chunk,
    recording_root,
)


def test_finalization_joins_contiguous_chunks_in_index_order(tmp_path, monkeypatch):
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    persist_chunk(attempt_id=12, source="webcam", chunk_index=1, upload=BytesIO(b"second"))
    persist_chunk(attempt_id=12, source="webcam", chunk_index=0, upload=BytesIO(b"\x1a\x45\xdf\xa3first-"))

    reference, size, media_type = finalize_recording(attempt_id=12, source="webcam")

    final_file = recording_root() / reference
    assert final_file.read_bytes() == b"\x1a\x45\xdf\xa3first-second"
    assert size == len(b"\x1a\x45\xdf\xa3first-second")
    assert media_type == "video/webm"


def test_finalization_refuses_missing_chunk_indexes(tmp_path, monkeypatch):
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    persist_chunk(attempt_id=12, source="screen", chunk_index=0, upload=BytesIO(b"first"))
    persist_chunk(attempt_id=12, source="screen", chunk_index=2, upload=BytesIO(b"third"))

    with pytest.raises(ValueError, match="missing or out of order"):
        finalize_recording(attempt_id=12, source="screen")


def test_finalization_refuses_non_webm_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    persist_chunk(attempt_id=12, source="webcam", chunk_index=0, upload=BytesIO(b"not a video"))

    with pytest.raises(ValueError, match="not a WebM stream"):
        finalize_recording(attempt_id=12, source="webcam")


def test_duplicate_chunk_retry_must_match_persisted_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    persist_chunk(attempt_id=12, source="webcam", chunk_index=0, upload=BytesIO(b"original"))

    _, size, duplicate = persist_chunk(
        attempt_id=12, source="webcam", chunk_index=0, upload=BytesIO(b"original")
    )
    assert (size, duplicate) == (len(b"original"), True)
    with pytest.raises(ValueError, match="does not match"):
        persist_chunk(attempt_id=12, source="webcam", chunk_index=0, upload=BytesIO(b"corrupt"))
