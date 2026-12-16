"""UTF-8 byte-bounded filename and slug helpers."""

from __future__ import annotations

import hashlib
from pathlib import PurePosixPath

MAX_FILENAME_BYTES = 120
MAX_PATH_COMPONENT_BYTES = 255


def has_overlong_path_component(
    rel_path: str,
    *,
    max_bytes: int = MAX_PATH_COMPONENT_BYTES,
) -> bool:
    """Return True if any path component in ``rel_path`` exceeds ``max_bytes`` UTF-8 bytes."""
    if not rel_path:
        return False
    return any(len(part.encode("utf-8")) > max_bytes for part in PurePosixPath(rel_path).parts)


def cap_utf8_slug(slug: str, *, max_bytes: int = MAX_FILENAME_BYTES) -> str:
    """Cap a slug to ``max_bytes`` UTF-8 bytes on a character boundary.

    Short slugs (<= ``max_bytes`` UTF-8 bytes) are returned unchanged.
    Longer slugs are truncated on a Unicode character boundary and suffixed
    with ``-<8 hex of sha256(full slug)>``.
    """
    encoded = slug.encode("utf-8")
    if len(encoded) <= max_bytes:
        return slug
    digest = hashlib.sha256(encoded).hexdigest()[:8]
    suffix = f"-{digest}"
    budget = max_bytes - len(suffix)
    if budget <= 0:
        return digest[:max_bytes]
    prefix_chars: list[str] = []
    used = 0
    for ch in slug:
        ch_len = len(ch.encode("utf-8"))
        if used + ch_len > budget:
            break
        prefix_chars.append(ch)
        used += ch_len
    prefix = "".join(prefix_chars).rstrip("-")
    return f"{prefix}{suffix}" if prefix else digest


def cap_filename(
    filename: str,
    *,
    max_bytes: int = MAX_FILENAME_BYTES,
    full_slug: str | None = None,
) -> str:
    """Cap a single filename (preserving its extension) to ``max_bytes`` UTF-8 bytes."""
    if not filename or filename in (".", ".."):
        return filename
    if len(filename.encode("utf-8")) <= max_bytes:
        return filename
    pure = PurePosixPath(filename)
    suffix = pure.suffix
    stem = pure.stem
    suffix_bytes = len(suffix.encode("utf-8"))
    if suffix and suffix_bytes < max_bytes - 10 and stem:
        hash_source = full_slug if full_slug is not None else stem
        capped_stem = _cap_with_hash_source(
            stem,
            hash_source=hash_source,
            max_bytes=max_bytes - suffix_bytes,
        )
        return f"{capped_stem}{suffix}"
    return _cap_with_hash_source(
        filename,
        hash_source=full_slug if full_slug is not None else filename,
        max_bytes=max_bytes,
    )


def _cap_with_hash_source(text: str, *, hash_source: str, max_bytes: int) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    digest = hashlib.sha256(hash_source.encode("utf-8")).hexdigest()[:8]
    suffix = f"-{digest}"
    budget = max_bytes - len(suffix)
    if budget <= 0:
        return digest[:max_bytes]
    prefix_chars: list[str] = []
    used = 0
    for ch in text:
        ch_len = len(ch.encode("utf-8"))
        if used + ch_len > budget:
            break
        prefix_chars.append(ch)
        used += ch_len
    prefix = "".join(prefix_chars).rstrip("-")
    return f"{prefix}{suffix}" if prefix else digest


def cap_page_path(rel_path: str, *, max_bytes: int = MAX_FILENAME_BYTES) -> str:
    """Cap the leaf filename component of a relative page path to ``max_bytes`` UTF-8 bytes.

    Directory components and short filenames (<= ``max_bytes`` UTF-8 bytes) stay unchanged.
    """
    if not rel_path or rel_path.endswith("/") or rel_path.endswith("\\"):
        return rel_path
    sep = "/" if "/" in rel_path or "\\" not in rel_path else "\\"
    head, sep_found, tail = rel_path.rpartition(sep)
    capped_tail = cap_filename(tail, max_bytes=max_bytes)
    if capped_tail == tail:
        return rel_path
    return f"{head}{sep_found}{capped_tail}" if sep_found else capped_tail
