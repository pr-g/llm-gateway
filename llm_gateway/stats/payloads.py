"""Compression helpers for locally stored request/response payloads."""

from __future__ import annotations

import zlib


def encode_payload(
    text: str, max_bytes: int = 0
) -> tuple[bytes | None, int, bool]:
    """Encode text for storage, returning (blob, original_size, truncated)."""
    if not text:
        return None, 0, False
    raw = text.encode("utf-8", errors="replace")
    original_size = len(raw)
    truncated = False
    if max_bytes > 0 and len(raw) > max_bytes:
        raw = raw[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")
        truncated = True
    try:
        return zlib.compress(raw, 6), original_size, truncated
    except zlib.error:
        return raw, original_size, truncated


def decode_payload(blob: object, encoding: str = "zlib") -> str:
    """Decode a stored payload blob back to UTF-8 text."""
    if blob is None:
        return ""
    if isinstance(blob, memoryview):
        raw = blob.tobytes()
    elif isinstance(blob, bytes):
        raw = blob
    else:
        raw = bytes(blob)
    if str(encoding or "").lower() == "zlib":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
    return raw.decode("utf-8", errors="replace")
