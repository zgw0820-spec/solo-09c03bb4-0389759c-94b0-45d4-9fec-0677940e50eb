"""Fixture helpers for producing damaged WAL tails from a valid WAL."""

from __future__ import annotations

from app.wal import FRAME_HEADER_SIZE, parse_wal


def truncate_after_last_commit(wal_bytes: bytes) -> bytes:
    """Cut the file in the middle of the frame following the last commit."""
    parsed = parse_wal(wal_bytes)
    if parsed.last_verified_commit_frame is None:
        raise ValueError("WAL contains no commit frame to anchor truncation")
    frame_size = FRAME_HEADER_SIZE + parsed.page_size
    last_commit_end = 32 + parsed.last_verified_commit_frame * frame_size
    # Keep a partial next frame so the parser reports "truncated" rather than
    # treating the file as ending cleanly at a commit boundary.
    cut = min(last_commit_end + frame_size // 2, len(wal_bytes))
    return wal_bytes[:cut]


def truncate_after_frame(
    wal_bytes: bytes, keep_frames: int, partial_ratio: float = 0.5
) -> bytes:
    """Keep ``keep_frames`` complete frames plus a partial next frame.

    Used to simulate a WAL truncated in the middle of a specific
    transaction (e.g. an auto_vacuum root-page migration): the parser must
    keep only the contiguous valid prefix before the cut.
    """
    parsed = parse_wal(wal_bytes)
    if not 0 <= keep_frames < len(parsed.frames):
        raise ValueError(f"cannot keep {keep_frames} of {len(parsed.frames)} frames")
    frame_size = FRAME_HEADER_SIZE + parsed.page_size
    partial = int(frame_size * partial_ratio)
    cut = 32 + keep_frames * frame_size + partial
    return wal_bytes[: min(cut, len(wal_bytes))]


def corrupt_trailing_frame(wal_bytes: bytes, xor_byte: int = 0xFF) -> bytes:
    """Flip one page-body byte of the final frame, breaking its checksum."""
    parsed = parse_wal(wal_bytes)
    if not parsed.frames:
        raise ValueError("WAL contains no frame to corrupt")
    return corrupt_frame(wal_bytes, len(parsed.frames), xor_byte=xor_byte)


def corrupt_frame(wal_bytes: bytes, frame_index: int, xor_byte: int = 0xFF) -> bytes:
    """Flip one page-body byte of ``frame_index`` (1-based), breaking its
    cumulative checksum so every frame from it onwards is rejected."""
    parsed = parse_wal(wal_bytes)
    if not 1 <= frame_index <= len(parsed.frames):
        raise ValueError(
            f"frame index {frame_index} out of range 1..{len(parsed.frames)}"
        )
    frame_size = FRAME_HEADER_SIZE + parsed.page_size
    page_body_offset = 32 + (frame_index - 1) * frame_size + FRAME_HEADER_SIZE + 97
    blob = bytearray(wal_bytes)
    blob[page_body_offset] ^= xor_byte
    return bytes(blob)
