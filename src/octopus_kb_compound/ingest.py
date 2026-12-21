from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import errno
import hashlib
import io
import ipaddress
import ntpath
import os
from pathlib import Path
import re
import stat
import sys
import threading
from typing import Any, Iterator, Sequence
import urllib.error
import urllib.request
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import zipfile

from octopus_kb_compound import __version__
from octopus_kb_compound.config import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_MAX_TOTAL_IMAGE_BYTES,
)
from octopus_kb_compound.filenames import (
    MAX_FILENAME_BYTES,
    cap_utf8_slug,
    has_overlong_path_component,
)
from octopus_kb_compound.frontmatter import render_frontmatter
from octopus_kb_compound.lang import detect_lang
from octopus_kb_compound.links import mask_markdown_code, parse_markdown_images
from octopus_kb_compound.models import PageMeta
from octopus_kb_compound.proposals import ValidateInputError
from octopus_kb_compound.resolver import MANAGED_DIR, require_control_dir, require_safe_inplace_leaf
from octopus_kb_compound.txn import _vault_ingest_lock, guarded_replace, guarded_unlink

_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_PDF_JOINED_RUN_MIN_LEN = 26
_PDF_JOINED_RUN_THRESHOLD = 10
_URL_FOR_LATIN_COUNT_RE = re.compile(
    r"(?ai:(?:https?|ftp)://|mailto:|www\.)(?:\[[0-9a-fA-F:.]+\])?"
    r"(?:[^\s<>()\[\]\"']|\([^\s<>()\[\]\"']*\))+"
)
_LONG_LATIN_RUN_RE = re.compile(rf"[A-Za-z]{{{_PDF_JOINED_RUN_MIN_LEN},}}", re.ASCII)

_IMAGE_MIME_EXT: dict[str, str] = {
    "image/png": "png",
    "image/x-png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/pjpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/x-bmp": "bmp",
    "image/x-ms-bmp": "bmp",
    "image/tiff": "tiff",
    "image/tif": "tiff",
    "image/x-tiff": "tiff",
    "image/svg+xml": "svg",
    "image/x-icon": "ico",
    "image/vnd.microsoft.icon": "ico",
    "image/avif": "avif",
    "image/x-emf": "emf",
    "image/x-wmf": "wmf",
    "image/emf": "emf",
    "image/wmf": "wmf",
}
_UNSUPPORTED_IMAGE_EXTS: frozenset[str] = frozenset({"emf", "wmf"})

# Strictly linear O(N) scan for image-only data:image/<subtype>(;param=value)*;base64,<payload>.
# Subtype forbids '/' (no slash backtracking); payload uses the base64 alphabet only so
# surrounding punctuation and prose stay byte-identical.
_DATA_IMAGE_HEADER_PATTERN = (
    r"data:(image/[A-Za-z0-9.+-]+)"
    r"(?:;[A-Za-z0-9-]+=(?:\"[^\"\n]*\"|[^;,\s\"]+))*"
    r";base64,"
)
_DATA_IMAGE_HEADER_RE = re.compile(_DATA_IMAGE_HEADER_PATTERN, re.IGNORECASE | re.ASCII)
_DATA_BASE64_URI_RE = re.compile(
    _DATA_IMAGE_HEADER_PATTERN + r"(?:[A-Za-z0-9+/]+={0,2})?",
    re.IGNORECASE | re.ASCII,
)
_DATA_IMAGE_BASE64_INVARIANT_RE = _DATA_IMAGE_HEADER_RE
_B64_PAYLOAD_RE = re.compile(r"[A-Za-z0-9+/=]+", re.ASCII)

_LINK_ESCAPE_TABLE: dict[int, str] = {
    ord("%"): "%25",
    ord(" "): "%20",
    ord("("): "%28",
    ord(")"): "%29",
    ord("<"): "%3C",
    ord(">"): "%3E",
    ord("\t"): "%09",
    ord("\n"): "%0A",
    ord("\r"): "%0D",
}


@dataclass(slots=True)
class IngestResult:
    path: Path
    source_file: str | None = None
    source_sha256: str | None = None
    original_format: str | None = None
    asset_count: int | None = None
    images_dropped: int | str | None = None
    images_unsupported: int = 0
    warnings: list[str] = field(default_factory=list)
    original_path: Path | None = None


class OptionalDependencyMissing(RuntimeError):
    pass


def _validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Only http/https URLs are allowed, got: {parsed.scheme or 'missing'}")

    host = parsed.hostname or ""
    if not host or host.lower() == "localhost":
        raise ValueError("localhost URLs are not allowed")

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return

    if address.is_loopback or address.is_private:
        raise ValueError(f"Private network URLs are not allowed: {host}")


def fetch_url_as_markdown(url: str, *, timeout: int = 30) -> tuple[str, dict[str, str]]:
    _validate_url(url)

    req = urllib.request.Request(
        f"https://r.jina.ai/{url}",
        headers={
            "Accept": "text/markdown",
            "User-Agent": f"octopus-kb/{__version__}",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read(_MAX_RESPONSE_BYTES + 1)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to fetch markdown from Jina Reader: {exc}") from exc

    if len(payload) > _MAX_RESPONSE_BYTES:
        raise RuntimeError("Fetched markdown exceeded the 5 MB response limit")

    body = payload.decode("utf-8")
    extracted_title = _extract_title(body)
    if extracted_title:
        meta: dict[str, str] = {
            "title": extracted_title,
            "source_url": url,
            "ingest_method": "jina-reader",
            "fetched_at": _now_iso(),
        }
    else:
        raw_slug = _raw_slug_from_url(url)
        meta = {
            "title": cap_utf8_slug(raw_slug, max_bytes=MAX_FILENAME_BYTES),
            "slug_source": raw_slug,
            "source_url": url,
            "ingest_method": "jina-reader",
            "fetched_at": _now_iso(),
        }
    return body, meta


def check_ingest_file_size(
    file_path: str | Path,
    *,
    max_file_bytes: int | None = None,
) -> int:
    """Verify ``file_path`` does not exceed ``max_file_bytes`` before conversion."""
    limit = DEFAULT_MAX_FILE_BYTES if max_file_bytes is None else max_file_bytes
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValidateInputError(f"invalid_max_file_bytes:{limit!r}")
    size = Path(file_path).stat().st_size
    if size > limit:
        raise ValidateInputError(f"ingest_file_too_large:{size}>{limit}")
    return size


_SOURCE_SNAPSHOT = threading.local()


@contextmanager
def _use_source_snapshot(
    path_key: str, data: bytes, sha256_hex: str
) -> Iterator[None]:
    prev = getattr(_SOURCE_SNAPSHOT, "current", None)
    _SOURCE_SNAPSHOT.current = (path_key, data, sha256_hex)
    try:
        yield
    finally:
        _SOURCE_SNAPSHOT.current = prev


def _read_source_bytes_once(
    file_path: str | Path,
    *,
    max_file_bytes: int | None = None,
) -> bytes:
    """Enforce ``max_file_bytes`` and read ``file_path`` in a single open."""
    limit = DEFAULT_MAX_FILE_BYTES if max_file_bytes is None else max_file_bytes
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValidateInputError(f"invalid_max_file_bytes:{limit!r}")
    fd = os.open(Path(file_path), os.O_RDONLY)
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(file_path))
        if st.st_size > limit:
            raise ValidateInputError(f"ingest_file_too_large:{st.st_size}>{limit}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise ValidateInputError(f"ingest_file_too_large:{total}>{limit}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def convert_file_to_markdown(
    file_path: str,
    *,
    max_file_bytes: int | None = None,
) -> tuple[str, dict[str, Any]]:
    source_path = Path(file_path)
    snapshot = getattr(_SOURCE_SNAPSHOT, "current", None)
    if snapshot is not None and snapshot[0] == str(source_path):
        data: bytes | None = snapshot[1]
        source_sha256: str | None = snapshot[2]
        limit = DEFAULT_MAX_FILE_BYTES if max_file_bytes is None else max_file_bytes
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidateInputError(f"invalid_max_file_bytes:{limit!r}")
        if len(data) > limit:
            raise ValidateInputError(f"ingest_file_too_large:{len(data)}>{limit}")
    else:
        check_ingest_file_size(source_path, max_file_bytes=max_file_bytes)
        data = None
        source_sha256 = None

    try:
        import markitdown
        MarkItDown = markitdown.MarkItDown
        StreamInfo = getattr(markitdown, "StreamInfo", None)
    except ImportError as exc:
        raise OptionalDependencyMissing(
            "markitdown is required for file conversion. "
            "Install with: pip install octopus-kb[ingest]"
        ) from exc

    if data is None:
        data = _read_source_bytes_once(source_path, max_file_bytes=max_file_bytes)
        source_sha256 = hashlib.sha256(data).hexdigest()

    original_format = source_path.suffix.lstrip(".").lower()
    ext_with_dot = f".{original_format}" if original_format else None
    stream_info = (
        StreamInfo(extension=ext_with_dot, filename=source_path.name)
        if StreamInfo is not None
        else None
    )
    try:
        converter = MarkItDown()
        convert_kwargs: dict[str, Any] = {}
        if stream_info is not None:
            convert_kwargs["stream_info"] = stream_info
        elif ext_with_dot is not None:
            convert_kwargs["file_extension"] = ext_with_dot
        if original_format == "docx":
            convert_kwargs["keep_data_uris"] = True
        result = converter.convert_stream(io.BytesIO(data), **convert_kwargs)
    except OptionalDependencyMissing:
        raise
    except Exception as exc:
        detail = " ".join(str(exc).splitlines()).strip()
        if len(detail) > 200:
            detail = detail[:197] + "..."
        if not detail:
            detail = type(exc).__name__
        raise ValidateInputError(
            f"ingest_conversion_failed:{type(exc).__name__}: {detail}"
        ) from exc
    body = result.text_content
    ingest_method = "markitdown"
    conversion_warnings: list[str] = []
    if original_format == "pdf":
        markitdown_runs, joined_chars = _joined_latin_stats(body)
        if markitdown_runs >= _PDF_JOINED_RUN_THRESHOLD:
            fallback_body: str | None = None
            try:
                from pdfminer.high_level import extract_text as pdfminer_extract_text

                extracted = pdfminer_extract_text(io.BytesIO(data))
                if isinstance(extracted, str):
                    fallback_body = extracted
            except Exception:
                fallback_body = None
            fallback_runs, fallback_joined_chars = _joined_latin_stats(fallback_body or "")
            if (
                fallback_body is not None
                and fallback_runs * 4 <= markitdown_runs
                and fallback_joined_chars <= joined_chars
                and _alnum_count(fallback_body) * 5 >= _alnum_count(body) * 4
            ):
                body = fallback_body
                ingest_method = "pdfminer"
                conversion_warnings.append(
                    "warning: PDF converter output had joined words; used plain text extraction "
                    "(pdfminer) instead, table layout may be lost"
                )
            else:
                conversion_warnings.append(
                    "warning: PDF converter output may have joined words"
                )
    docx_title = None
    if original_format == "docx":
        docx_title = _docx_title(data)
        images_dropped: int | str = 0
    else:
        images_dropped = "unknown"
    meta_out: dict[str, Any] = {
        "source_file": source_path.name,
        "source_sha256": source_sha256,
        "original_format": original_format,
        "converted_at": _now_iso(),
        "ingest_method": ingest_method,
        "images_dropped": images_dropped,
        "title": docx_title or _extract_title(body) or source_path.stem,
    }
    if conversion_warnings:
        meta_out["warnings"] = conversion_warnings
    return body, meta_out


class _DocxTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("DOCTYPE in DOCX part")


def _docx_title(data: bytes) -> str | None:
    """Best-effort Title paragraph lookup in the same snapshot used for conversion."""
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    remaining = 4 * 1024 * 1024
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            def read_part(name: str) -> ET.Element:
                nonlocal remaining
                info = archive.getinfo(name)
                if info.file_size > remaining or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValueError("Oversized or unsupported DOCX part")
                with archive.open(info) as part:
                    xml = part.read(remaining + 1)
                if len(xml) != info.file_size:
                    raise ValueError("Invalid DOCX part size")
                remaining -= len(xml)
                return ET.fromstring(xml, parser=ET.XMLParser(target=_DocxTreeBuilder()))

            title_ids = {"Title"}
            if "word/styles.xml" in archive.namelist():
                styles = read_part("word/styles.xml")
                if styles.tag != w + "styles":
                    return None
                for style in styles.findall(w + "style"):
                    style_id = style.get(w + "styleId")
                    name = style.find(w + "name")
                    if not style_id:
                        continue
                    if (
                        style.get(w + "type") == "paragraph"
                        and name is not None
                        and name.get(w + "val", "").casefold() == "title"
                    ):
                        title_ids.add(style_id)
                    else:
                        title_ids.discard(style_id)

            document = read_part("word/document.xml")
            if document.tag != w + "document":
                return None
            for paragraph in document.iterfind(f"{w}body/{w}p"):
                style = paragraph.find(f"{w}pPr/{w}pStyle")
                if style is not None and style.get(w + "val") in title_ids:
                    text = "".join(t.text or "" for t in paragraph.iter(w + "t"))
                    title = " ".join(text.split())
                    if title:
                        return title if len(title) <= 200 else None
    except Exception:
        return None
    return None


def _joined_latin_stats(text: str) -> tuple[int, int]:
    stripped = _URL_FOR_LATIN_COUNT_RE.sub(" ", text)
    runs = chars = 0
    for match in _LONG_LATIN_RUN_RE.finditer(stripped):
        runs += 1
        chars += match.end() - match.start()
    return runs, chars


def _alnum_count(text: str) -> int:
    return sum(map(str.isalnum, re.sub(r"\(cid:\d+\)", "", text)))


def _escape_markdown_link_target(rel_posix: str) -> str:
    """Escape ``%``, spaces, ``()``, and ``<>`` in a POSIX relative Markdown link target."""
    return rel_posix.translate(_LINK_ESCAPE_TABLE)


def _safe_source_basename(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    name = ntpath.basename(stripped.replace("\\", "/"))
    return name or None


def _lstat_exists(path: Path) -> bool:
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _read_regular_file_nofollow(path: Path, rel_label: str) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValidateInputError(
                f"control_tree_unsafe:{rel_label} (control_dir_symlink:{rel_label})"
            ) from exc
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValidateInputError(f"control_tree_unsafe:{rel_label}")
        if fst.st_nlink > 1:
            raise ValidateInputError(f"control_tree_unsafe:{rel_label}:hardlink")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _cleanup_unpublished(
    page_path: Path,
    created: Sequence[tuple[Path, tuple[int, int] | None, str]],
    created_dirs: Sequence[Path] = (),
) -> list[Path]:
    """Clean up files created by this ingest ONLY when ``os.lstat(page_path)`` raises ``FileNotFoundError``.

    Removes only files in ``created`` whose ``(st_dev, st_ino)`` AND SHA-256 content still match
    what this call recorded. Records without a known identity (``dev_ino is None``), content or
    identity mismatches, unstable reads, I/O errors, or any non-``FileNotFoundError`` page lstat
    outcome keep the file(s) intact and report ``ingest_retained:<paths>`` on stderr.
    """
    if not created and not created_dirs:
        return []
    try:
        os.lstat(page_path)
    except FileNotFoundError:
        pass
    except OSError:
        retained = [p for p, _, _ in created]
        if retained:
            print(f"ingest_retained:{','.join(str(p) for p in retained)}", file=sys.stderr)
        return retained
    else:
        retained = [p for p, _, _ in created]
        if retained:
            print(f"ingest_retained:{','.join(str(p) for p in retained)}", file=sys.stderr)
        return retained

    retained_rev: list[Path] = []
    guard_triggered = False
    rev_created = list(reversed(created))
    for idx, (file_path, dev_ino, expected_sha) in enumerate(rev_created):
        if dev_ino is None or not expected_sha:
            retained_rev.append(file_path)
            continue
        try:
            outcome = guarded_unlink(
                file_path,
                dev_ino,
                expected_sha=expected_sha,
                absent_guard=page_path,
            )
        except OSError:
            try:
                os.lstat(file_path)
            except FileNotFoundError:
                pass
            except OSError:
                retained_rev.append(file_path)
            else:
                retained_rev.append(file_path)
            continue
        if not outcome.ok:
            retained_rev.append(file_path)
            if outcome.reason == "guard_present":
                guard_triggered = True
                for rem_path, _, _ in rev_created[idx + 1 :]:
                    retained_rev.append(rem_path)
                break

    if not guard_triggered:
        for dir_path in reversed(created_dirs):
            try:
                dir_path.rmdir()
            except OSError:
                pass

    retained = list(reversed(retained_rev))
    if retained:
        print(f"ingest_retained:{','.join(str(p) for p in retained)}", file=sys.stderr)
    return retained


def _parse_base64_data_uri(target: str) -> tuple[str, str] | None:
    """Return ``(mime, base64_payload)`` for ``data:image/<subtype>[;params];base64,<payload>`` or ``None``."""
    match = _DATA_IMAGE_HEADER_RE.match(target)
    if match is None:
        return None
    return match.group(1).lower(), target[match.end() :]


def _validate_positive_limit(value: int | None, default: int, name: str) -> int:
    limit = default if value is None else value
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValidateInputError(f"invalid_{name}:{limit!r}")
    return limit


def _max_base64_decoded_size(payload: str) -> int | None:
    """Compute exact upper bound on strict base64 decoded byte length from encoded length & padding.

    Returns ``None`` when ``payload`` is empty or its length is not a multiple of 4.
    """
    n = len(payload)
    if n == 0 or (n % 4) != 0:
        return None
    if payload.endswith("=="):
        pad = 2
    elif payload.endswith("="):
        pad = 1
    else:
        pad = 0
    size = (n // 4) * 3 - pad
    return size if size >= 0 else None


def _advance_line_break(text: str, pos: int) -> int | None:
    if pos >= len(text):
        return None
    if text[pos] == "\n":
        return pos + 1
    if text[pos] == "\r" and pos + 1 < len(text) and text[pos + 1] == "\n":
        return pos + 2
    return None


def _skip_horiz_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] in (" ", "\t"):
        pos += 1
    return pos


def _has_wrapped_destination_boundary(masked: str, pos: int) -> bool:
    """Return True iff the wrapped destination is followed (after optional horizontal spaces
    and at most one line break) by ``)``, or (when preceded by whitespace/line break) by a
    title opener ``"``, ``'``, or ``(``.

    Does not scan for the end of the title, keeping the wrapped-image scan strictly O(N)
    while preserving single- and double-quoted multi-line titles and parenthesised titles.
    """
    n = len(masked)
    ws_start = pos
    cur = _skip_horiz_ws(masked, pos)
    lb = _advance_line_break(masked, cur)
    if lb is not None:
        cur = _skip_horiz_ws(masked, lb)
    if cur >= n:
        return False
    if masked[cur] == ")":
        return True
    return cur > ws_start and masked[cur] in ('"', "'", "(")


# A pipe after an even number of backslashes still separates table cells.
_ALT_PIPE = re.compile(r"(?<!\\)((?:\\\\)*)\|")


def _find_wrapped_base64_image_destinations(masked: str) -> list[tuple[int, int, int, int]]:
    """Return destination start/end and alt start/end for wrapped images outside code.

    Strictly O(N) over ``masked``: one linear stack pass locates unescaped ``![...]``
    closing brackets, and each ``](`` starting a ``data:image/...;base64,`` destination
    checks whether the base64 payload stops at LF/CRLF and continues with ASCII base64
    characters on one or more subsequent lines before ``)`` or a title opener ``"``, ``'``,
    or ``(``. Complete payloads followed by a newline and ``)`` or a title are not matched here.
    """
    n = len(masked)
    image_alts: list[tuple[int, int]] = []
    stack: list[int | None] = []
    pos = 0
    while pos < n:
        ch = masked[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch == "!" and pos + 1 < n and masked[pos + 1] == "[":
            stack.append(pos + 2)
            pos += 2
            continue
        if ch == "[":
            stack.append(None)
            pos += 1
            continue
        if ch == "]":
            alt_start = stack.pop() if stack else None
            if alt_start is not None:
                image_alts.append((alt_start, pos))
            pos += 1
            continue
        pos += 1

    spans: list[tuple[int, int, int, int]] = []
    scan_floor = 0
    for alt_start, close_idx in image_alts:
        if close_idx < scan_floor:
            continue
        open_paren = close_idx + 1
        if open_paren >= n or masked[open_paren] != "(":
            continue
        cur = _skip_horiz_ws(masked, open_paren + 1)
        lb0 = _advance_line_break(masked, cur)
        if lb0 is not None:
            cur = _skip_horiz_ws(masked, lb0)
        if cur >= n:
            continue

        angle = False
        dest_start = cur
        if masked[cur] == "<":
            angle = True
            cur += 1

        hdr = _DATA_IMAGE_HEADER_RE.match(masked, cur)
        if hdr is None:
            continue
        cur = hdr.end()

        first_chunk = _B64_PAYLOAD_RE.match(masked, cur)
        if first_chunk is not None:
            cur = first_chunk.end()

        continuation_lines = 0
        while True:
            after_ws = _skip_horiz_ws(masked, cur)
            next_line = _advance_line_break(masked, after_ws)
            if next_line is None:
                break
            line_start = _skip_horiz_ws(masked, next_line)
            cont = _B64_PAYLOAD_RE.match(masked, line_start)
            if cont is None:
                break
            cur = cont.end()
            continuation_lines += 1

        if continuation_lines == 0:
            continue

        dest_end = cur
        if angle:
            if cur >= n or masked[cur] != ">":
                continue
            dest_end = cur + 1
            cur = dest_end

        if not _has_wrapped_destination_boundary(masked, cur):
            continue

        spans.append((dest_start, dest_end, alt_start, close_idx))
        scan_floor = dest_end

    return spans


def _extract_docx_images(
    body: str,
    *,
    vault_root: Path,
    page_path: Path,
    doc_slug: str,
    max_image_bytes: int,
    max_total_image_bytes: int,
) -> tuple[str, dict[str, bytes], int, int, list[str]]:
    """Find, bound, decode, deduplicate, and rewrite DOCX ``data:`` media URIs.

    Uses a linear scan over code-masked output so converter media is processed
    even when Markdown image syntax is unbalanced (e.g. ``[`` / ``]`` / ``\\`` in alt text).
    Returns ``(rewritten_body, assets_by_filename, images_dropped, images_unsupported, warnings)``.
    """
    masked = mask_markdown_code(body)
    wrapped_spans = _find_wrapped_base64_image_destinations(masked)
    wf_images_raw = [
        img
        for img in parse_markdown_images(body)
        if img.target.strip().lower().startswith("data:image/")
    ]
    n_wrap = len(wrapped_spans)
    wf_images: list[Any] = []
    wrap_idx = 0
    for img in wf_images_raw:
        while wrap_idx < n_wrap and wrapped_spans[wrap_idx][1] <= img.span[0]:
            wrap_idx += 1
        if wrap_idx < n_wrap and wrapped_spans[wrap_idx][0] < img.span[1]:
            continue
        wf_images.append(img)

    raw_uri_spans = [(m.start(), m.end()) for m in _DATA_BASE64_URI_RE.finditer(masked)]
    if not wf_images and not wrapped_spans and not raw_uri_spans:
        return body, {}, 0, 0, []

    # Merge wrapped destinations, well-formed image links, and standalone data-URI hits into one
    # disjoint document-order list. Any raw URI match overlapping a well-formed image or wrapped
    # destination is handled by that hit.
    hits: list[tuple[int, int, str, Any]] = []
    wf_idx = 0
    n_wf = len(wf_images)
    wrap_idx = 0
    for start, end in raw_uri_spans:
        while wf_idx < n_wf and wf_images[wf_idx].span[1] <= start:
            wf_idx += 1
        if wf_idx < n_wf and wf_images[wf_idx].span[0] < end:
            continue
        while wrap_idx < n_wrap and wrapped_spans[wrap_idx][1] <= start:
            wrap_idx += 1
        if wrap_idx < n_wrap and wrapped_spans[wrap_idx][0] < end:
            continue
        hits.append((start, end, "uri", body[start:end]))
    wrapped_alts = []
    for start, end, alt_start, alt_end in wrapped_spans:
        hits.append((start, end, "wrapped", None))
        # Keep only outermost alt spans so nested brackets are scanned once.
        while wrapped_alts and wrapped_alts[-1][0] > alt_start:
            wrapped_alts.pop()
        wrapped_alts.append((alt_start, alt_end))
    for start, end in wrapped_alts:
        for pipe in _ALT_PIPE.finditer(body, start, end):
            hits.append((pipe.end() - 1, pipe.end(), "pipe", None))
    for img in wf_images:
        hits.append((img.span[0], img.span[1], "image", img))
    hits.sort(key=lambda item: item[0])

    warnings: list[str] = []
    images_dropped = 0
    total_bytes = 0
    assets_by_sha256: dict[str, str] = {}
    assets_by_filename: dict[str, bytes] = {}
    seen_payload_to_sha256: dict[str, str] = {}
    unsupported_files: set[str] = set()
    replacements: list[tuple[int, int, str]] = []

    def _escaped_rel_for_asset(filename: str) -> str:
        asset_path = vault_root / "raw" / "assets" / doc_slug / filename
        rel_posix = os.path.relpath(asset_path, page_path.parent).replace(os.sep, "/")
        return _escape_markdown_link_target(rel_posix)

    def _process_data_uri(raw_uri: str) -> str | None:
        nonlocal images_dropped, total_bytes
        parsed_uri = _parse_base64_data_uri(raw_uri)
        if parsed_uri is None:
            images_dropped += 1
            warnings.append("warning: malformed image data URI in DOCX; replaced with placeholder")
            return None
        mime, payload = parsed_uri
        if not payload:
            images_dropped += 1
            warnings.append(
                f"warning: empty base64 payload for image ({mime}); replaced with placeholder"
            )
            return None

        # Fast path: exact encoded payload already retained -> reuse without decoding or double-billing.
        cached_sha = seen_payload_to_sha256.get(payload)
        if cached_sha is not None:
            return _escaped_rel_for_asset(assets_by_sha256[cached_sha])

        # Bound maximum decoded size BEFORE allocating / calling base64.b64decode.
        estimated_bytes = _max_base64_decoded_size(payload)
        if estimated_bytes is None:
            images_dropped += 1
            warnings.append(
                f"warning: invalid base64 payload for image ({mime}); replaced with placeholder"
            )
            return None
        if estimated_bytes > max_image_bytes:
            images_dropped += 1
            warnings.append(
                f"warning: image ({mime}, ~{estimated_bytes} bytes) exceeds ingest.max_image_bytes "
                f"({max_image_bytes} bytes); replaced with placeholder"
            )
            return None
        remaining_budget = max_total_image_bytes - total_bytes
        if estimated_bytes > remaining_budget:
            images_dropped += 1
            warnings.append(
                f"warning: document total image bytes ({total_bytes + estimated_bytes}) exceed "
                f"ingest.max_total_image_bytes ({max_total_image_bytes} bytes); replaced with placeholder"
            )
            return None

        try:
            raw_bytes = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            images_dropped += 1
            warnings.append(
                f"warning: invalid base64 payload for image ({mime}); replaced with placeholder"
            )
            return None
        if not raw_bytes:
            images_dropped += 1
            warnings.append(
                f"warning: empty decoded image ({mime}); replaced with placeholder"
            )
            return None
        if len(raw_bytes) > max_image_bytes:
            images_dropped += 1
            warnings.append(
                f"warning: image ({mime}, {len(raw_bytes)} bytes) exceeds ingest.max_image_bytes "
                f"({max_image_bytes} bytes); replaced with placeholder"
            )
            return None

        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        existing_filename = assets_by_sha256.get(sha256_hex)
        if existing_filename is not None:
            seen_payload_to_sha256[payload] = sha256_hex
            return _escaped_rel_for_asset(existing_filename)

        if total_bytes + len(raw_bytes) > max_total_image_bytes:
            images_dropped += 1
            warnings.append(
                f"warning: document total image bytes ({total_bytes + len(raw_bytes)}) exceed "
                f"ingest.max_total_image_bytes ({max_total_image_bytes} bytes); replaced with placeholder"
            )
            return None

        ext = _IMAGE_MIME_EXT.get(mime)
        unknown_mime = ext is None
        if ext is None:
            ext = "bin"
        filename = f"{sha256_hex[:12]}.{ext}"
        if filename in assets_by_filename and assets_by_filename[filename] != raw_bytes:
            raise ValidateInputError(f"ingest_asset_conflict:raw/assets/{doc_slug}/{filename}")

        total_bytes += len(raw_bytes)
        assets_by_sha256[sha256_hex] = filename
        assets_by_filename[filename] = raw_bytes
        seen_payload_to_sha256[payload] = sha256_hex
        if unknown_mime:
            warnings.append(f"warning: unknown image MIME type {mime!r}; saved as {filename}")
        if ext in _UNSUPPORTED_IMAGE_EXTS:
            unsupported_files.add(filename)
            warnings.append(
                f"warning: unsupported image format {mime!r} ({ext.upper()}); saved as {filename}"
            )
        return _escaped_rel_for_asset(filename)

    def _rewrite_fragment_uris(fragment: str) -> str:
        if "data:image/" not in fragment.lower():
            return fragment
        frag_masked = mask_markdown_code(fragment)
        frag_repls: list[tuple[int, int, str]] = []
        for match in _DATA_BASE64_URI_RE.finditer(frag_masked):
            resolved_ref = _process_data_uri(fragment[match.start() : match.end()])
            frag_repls.append(
                (match.start(), match.end(), resolved_ref if resolved_ref is not None else "#image-unavailable")
            )
        if not frag_repls:
            return fragment
        frag_parts: list[str] = []
        frag_cursor = 0
        for s_idx, e_idx, repl in frag_repls:
            frag_parts.append(fragment[frag_cursor:s_idx])
            frag_parts.append(repl)
            frag_cursor = e_idx
        frag_parts.append(fragment[frag_cursor:])
        return "".join(frag_parts)

    for start, end, kind, obj in hits:
        if kind == "wrapped":
            images_dropped += 1
            warnings.append(
                "warning: line-wrapped base64 image destination is not supported; replaced with placeholder"
            )
            replacements.append((start, end, "#image-unavailable"))
        elif kind == "pipe":
            if not replacements or replacements[-1][1] <= start:
                replacements.append((start, end, r"\|"))
        elif kind == "image":
            img = obj
            cleaned_alt = _ALT_PIPE.sub(r"\1\\|", _rewrite_fragment_uris(img.alt))
            resolved_ref = _process_data_uri(img.target.strip())
            if resolved_ref is None:
                replacements.append((start, end, f"![{cleaned_alt}](#image-unavailable)"))
            else:
                cleaned_title = _rewrite_fragment_uris(img.title_part)
                replacements.append((start, end, f"![{cleaned_alt}]({resolved_ref}{cleaned_title})"))
        else:
            resolved_ref = _process_data_uri(obj)
            replacements.append(
                (start, end, resolved_ref if resolved_ref is not None else "#image-unavailable")
            )

    parts: list[str] = []
    cursor = 0
    for start, end, repl in replacements:
        parts.append(body[cursor:start])
        parts.append(repl)
        cursor = end
    parts.append(body[cursor:])
    rewritten = "".join(parts)

    masked_after = mask_markdown_code(rewritten)
    if _DATA_IMAGE_BASE64_INVARIANT_RE.search(masked_after) is not None:
        raise AssertionError("ingest_invariant_violated:data_base64_image_uri_remaining")

    return rewritten, assets_by_filename, images_dropped, len(unsupported_files), warnings


def _write_safe_asset_file(
    vault_root: Path,
    rel_parts: tuple[str, ...],
    payload: bytes,
    *,
    base_dir: str = "raw",
    created: list[tuple[Path, tuple[int, int] | None, str]] | None = None,
) -> Path:
    """Write ``payload`` exclusively inside ``vault_root / base_dir`` refusing links.

    Records ``(leaf_path, (st_dev, st_ino) | None, sha256_hex)`` into ``created`` immediately
    after the exclusive create succeeds (before any directory sync). Reuses an existing
    identical regular file without adding it to ``created``; refuses mismatched existing bytes.
    """
    leaf = require_safe_inplace_leaf(vault_root, *rel_parts, base_dir=base_dir)
    rel_label = "/".join((base_dir, *rel_parts))
    sha_hex = hashlib.sha256(payload).hexdigest()
    recorded = False

    def _record_created(dev_ino: tuple[int, int] | None) -> None:
        nonlocal recorded
        if not recorded and created is not None:
            created.append((leaf, dev_ino, sha_hex))
            recorded = True

    outcome = guarded_replace(
        leaf,
        None,
        payload,
        temp_prefix=".okb-",
        create_mode=0o666,
        on_created=_record_created,
    )
    if outcome.ok:
        if not recorded and created is not None and outcome.dev_ino is not None:
            created.append((leaf, outcome.dev_ino, sha_hex))
        return leaf
    if outcome.reason == "target_already_exists":
        leaf = require_safe_inplace_leaf(vault_root, *rel_parts, base_dir=base_dir)
        existing_bytes = _read_regular_file_nofollow(leaf, rel_label)
        if existing_bytes == payload:
            return leaf
        raise ValidateInputError(f"ingest_asset_conflict:{rel_label}")
    raise ValidateInputError(f"ingest_asset_conflict:{rel_label}:{outcome.reason}")


def _write_raw_page_with_result(
    body: str,
    metadata: dict[str, Any],
    dest_dir: Path,
    *,
    lang: str | None = None,
    tags: list[str] | None = None,
    vault: Path | None = None,
    max_image_bytes: int | None = None,
    max_total_image_bytes: int | None = None,
    original_bytes: bytes | None = None,
    original_ext: str | None = None,
) -> IngestResult:
    vault_root, rel_parts = _resolve_dest_parts(dest_dir, vault)
    if vault is not None and not vault_root.exists() and not vault_root.is_symlink():
        vault_root.mkdir(parents=True, exist_ok=True)

    with _vault_ingest_lock(vault_root):
        require_control_dir(vault_root, *rel_parts[1:], create=True, base_dir=rel_parts[0])

        slug_source = metadata.get("slug_source")
        explicit_title = metadata.get("title") or _extract_title(body)
        if isinstance(slug_source, str) and slug_source:
            full_slug = _raw_slugify(slug_source)
            title = explicit_title or cap_utf8_slug(full_slug, max_bytes=MAX_FILENAME_BYTES)
        elif explicit_title:
            title = explicit_title
            full_slug = _raw_slugify(explicit_title)
        else:
            full_slug = _raw_slug_from_url(metadata.get("source_url", "source"))
            title = cap_utf8_slug(full_slug, max_bytes=MAX_FILENAME_BYTES)

        path = _resolve_unique_path(
            vault_root.joinpath(*rel_parts), full_slug, vault=vault_root
        )
        final_stem = path.stem

        original_format = metadata.get("original_format")
        is_docx = isinstance(original_format, str) and original_format.lower() == "docx"

        rewritten_body = body
        assets_to_write: dict[str, bytes] = {}
        asset_count: int | None = None
        images_dropped: int | str | None = metadata.get("images_dropped")
        images_unsupported = 0
        raw_warnings = metadata.get("warnings")
        warnings: list[str] = (
            [str(w) for w in raw_warnings] if isinstance(raw_warnings, (list, tuple)) else []
        )

        if is_docx:
            per_image_limit = _validate_positive_limit(
                max_image_bytes, DEFAULT_MAX_IMAGE_BYTES, "max_image_bytes"
            )
            total_image_limit = _validate_positive_limit(
                max_total_image_bytes, DEFAULT_MAX_TOTAL_IMAGE_BYTES, "max_total_image_bytes"
            )
            (
                rewritten_body,
                assets_to_write,
                docx_dropped,
                images_unsupported,
                docx_warnings,
            ) = _extract_docx_images(
                body,
                vault_root=vault_root,
                page_path=path,
                doc_slug=final_stem,
                max_image_bytes=per_image_limit,
                max_total_image_bytes=total_image_limit,
            )
            warnings.extend(docx_warnings)
            asset_count = len(assets_to_write)
            images_dropped = docx_dropped
            if _DATA_IMAGE_BASE64_INVARIANT_RE.search(title) is not None:
                title = _extract_title(rewritten_body) or final_stem
        elif images_dropped == "unknown":
            fmt = original_format or "file"
            warnings.append(
                f"warning: image loss cannot be detected for .{fmt}; images may be missing (images_dropped: unknown)"
            )

        source_file = _safe_source_basename(metadata.get("source_file"))
        source_sha256 = metadata.get("source_sha256")
        resolved_lang = lang if lang is not None else detect_lang(rewritten_body)
        meta = PageMeta(
            title=title,
            page_type="raw_source",
            lang=resolved_lang,
            role="raw_source",
            layer="source",
            tags=tags or [],
            summary=_first_paragraph(rewritten_body),
            source_url=metadata.get("source_url"),
            source_file=source_file,
            source_sha256=source_sha256,
            original_format=original_format,
            ingest_method=metadata.get("ingest_method"),
            asset_count=asset_count,
            images_dropped=images_dropped,
            images_unsupported=images_unsupported if images_unsupported > 0 else None,
            fetched_at=metadata.get("fetched_at"),
            converted_at=metadata.get("converted_at"),
        )

        created: list[tuple[Path, tuple[int, int] | None, str]] = []
        created_dirs: list[Path] = []
        original_path: Path | None = None
        try:
            # Ordering & atomicity: write assets and optional original copy FIRST, then the raw page.
            if assets_to_write:
                assets_root = vault_root / "raw" / "assets"
                doc_assets_dir = assets_root / final_stem
                assets_root_existed = _lstat_exists(assets_root)
                doc_assets_existed = _lstat_exists(doc_assets_dir)
                require_control_dir(vault_root, "assets", final_stem, create=True, base_dir="raw")
                if not assets_root_existed:
                    created_dirs.append(assets_root)
                if not doc_assets_existed:
                    created_dirs.append(doc_assets_dir)

                for filename, payload in assets_to_write.items():
                    _write_safe_asset_file(
                        vault_root,
                        ("assets", final_stem, filename),
                        payload,
                        base_dir="raw",
                        created=created,
                    )

            if original_bytes is not None:
                clean_ext = (original_ext or "").lstrip(".").strip()
                if clean_ext and ("/" in clean_ext or "\\" in clean_ext or "\x00" in clean_ext):
                    raise ValidateInputError(
                        f"control_tree_unsafe:raw/originals/{final_stem}.{clean_ext}"
                    )
                orig_name = f"{final_stem}.{clean_ext}" if clean_ext else final_stem
                if has_overlong_path_component(orig_name):
                    raise ValidateInputError(f"path_component_too_long:raw/originals/{orig_name}")
                originals_root = vault_root / "raw" / "originals"
                originals_existed = _lstat_exists(originals_root)
                require_control_dir(vault_root, "originals", create=True, base_dir="raw")
                if not originals_existed:
                    created_dirs.append(originals_root)
                original_path = _write_safe_asset_file(
                    vault_root,
                    ("originals", orig_name),
                    original_bytes,
                    base_dir="raw",
                    created=created,
                )

            rendered_body = rewritten_body.rstrip()
            content = (
                f"{render_frontmatter(meta)}\n{rendered_body}\n"
                if rendered_body
                else f"{render_frontmatter(meta)}\n"
            )
            if is_docx:
                masked_final = mask_markdown_code(content)
                if _DATA_IMAGE_BASE64_INVARIANT_RE.search(masked_final) is not None:
                    raise AssertionError("ingest_invariant_violated:data_base64_image_uri_remaining")
            outcome = guarded_replace(
                path,
                None,
                content.encode("utf-8"),
                temp_prefix=".okb-",
                create_mode=0o666,
            )
        except BaseException:
            _cleanup_unpublished(path, created, created_dirs)
            raise
        if not outcome.ok:
            retained = _cleanup_unpublished(path, created, created_dirs)
            msg = f"ingest_destination_conflict:{path.name}:{outcome.reason}"
            if retained:
                msg += f" (ingest_retained:{','.join(str(p) for p in retained)})"
            raise ValidateInputError(msg)

    return IngestResult(
        path=path,
        source_file=source_file,
        source_sha256=source_sha256,
        original_format=original_format,
        asset_count=asset_count,
        images_dropped=images_dropped,
        images_unsupported=images_unsupported,
        warnings=warnings,
        original_path=original_path,
    )


def generate_raw_page(
    body: str,
    metadata: dict[str, Any],
    dest_dir: Path,
    *,
    lang: str | None = None,
    tags: list[str] | None = None,
    vault: Path | None = None,
    max_image_bytes: int | None = None,
    max_total_image_bytes: int | None = None,
) -> Path:
    return _write_raw_page_with_result(
        body,
        metadata,
        dest_dir,
        lang=lang,
        tags=tags,
        vault=vault,
        max_image_bytes=max_image_bytes,
        max_total_image_bytes=max_total_image_bytes,
    ).path


def ingest_file(
    file_path: str | Path,
    vault: str | Path,
    *,
    dest_dir: Path | None = None,
    lang: str | None = None,
    tags: list[str] | None = None,
    max_file_bytes: int | None = None,
    max_image_bytes: int | None = None,
    max_total_image_bytes: int | None = None,
    keep_original: bool = False,
) -> IngestResult:
    vault_path = Path(vault)
    source_path = Path(file_path)
    source_bytes = _read_source_bytes_once(source_path, max_file_bytes=max_file_bytes)
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    with _use_source_snapshot(str(source_path), source_bytes, source_sha256):
        body, metadata = convert_file_to_markdown(
            str(source_path),
            max_file_bytes=max_file_bytes,
        )
    meta_copy = dict(metadata)
    if not meta_copy.get("source_sha256"):
        meta_copy["source_sha256"] = source_sha256
    if not meta_copy.get("source_file"):
        meta_copy["source_file"] = source_path.name
    target_dir = dest_dir if dest_dir is not None else vault_path / "raw"
    orig_ext = source_path.suffix.lstrip(".").lower() or None
    original_payload = source_bytes if keep_original else None
    del source_bytes
    return _write_raw_page_with_result(
        body,
        meta_copy,
        target_dir,
        lang=lang,
        tags=tags,
        vault=vault_path,
        max_image_bytes=max_image_bytes,
        max_total_image_bytes=max_total_image_bytes,
        original_bytes=original_payload,
        original_ext=orig_ext if keep_original else None,
    )


def _extract_title(body: str) -> str | None:
    fence_char: str | None = None
    fence_len = 0
    for line in body.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker, rest = fence_match.group(1), fence_match.group(2)
            if fence_char is None:
                if marker[0] != "`" or "`" not in rest:
                    fence_char = marker[0]
                    fence_len = len(marker)
                    continue
            elif marker[0] == fence_char and len(marker) >= fence_len and not rest.strip():
                fence_char = None
                fence_len = 0
                continue
        if fence_char is not None:
            continue
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            if title:
                return title
    return None


def _raw_slug_from_url(url: str) -> str:
    parsed = urlparse(url)
    segments = []
    if parsed.hostname:
        segments.append(parsed.hostname)
    segments.extend(part for part in parsed.path.split("/") if part)
    raw = "-".join(segments) or "source"
    return _raw_slugify(raw)


def _slug_from_url(url: str) -> str:
    return cap_utf8_slug(_raw_slug_from_url(url), max_bytes=MAX_FILENAME_BYTES)


def _raw_slugify(title: str) -> str:
    chars: list[str] = []
    last_was_dash = False
    for char in title.strip().lower():
        if char.isalnum():
            chars.append(char)
            last_was_dash = False
            continue
        if not last_was_dash:
            chars.append("-")
            last_was_dash = True

    slug = "".join(chars).strip("-")
    return slug or "source"


def _slugify(title: str) -> str:
    return cap_utf8_slug(_raw_slugify(title), max_bytes=MAX_FILENAME_BYTES)


def _first_paragraph(body: str) -> str:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    paragraph: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if paragraph:
                break
            continue
        if stripped.startswith("#"):
            if paragraph:
                break
            continue
        paragraph.append(stripped)
    return " ".join(paragraph).strip()


def _now_iso() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def _is_real_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode)


def _is_real_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)


def _is_vault_marker_dir(candidate: Path) -> bool:
    if not _is_real_dir(candidate):
        return False
    return (
        _is_real_dir(candidate / MANAGED_DIR)
        or _is_real_dir(candidate / "wiki")
        or _is_real_file(candidate / ".octopus-kb.yml")
        or _is_real_file(candidate / ".octopus-kb.yaml")
    )


def _ingest_vault_required_error(raw_dest: Path) -> ValidateInputError:
    return ValidateInputError(
        f"ingest_vault_required:{raw_dest} "
        f"(pass an explicit vault root, e.g. "
        f"generate_raw_page(body, metadata, dest_dir, vault=vault_root))"
    )


def _resolve_dest_parts(dest_dir: Path, vault: Path | None) -> tuple[Path, tuple[str, ...]]:
    raw_dest = Path(dest_dir)
    if vault is not None:
        vault_path = Path(vault)
        vault_real = vault_path.resolve()
        candidates = [raw_dest]
        if not raw_dest.is_absolute():
            candidates.append(Path(os.getcwd()) / raw_dest)
        for cand in candidates:
            for base in (vault_path, vault_real):
                try:
                    rel = cand.relative_to(base)
                except ValueError:
                    continue
                parts = rel.parts
                if parts and not any(part in ("", ".", "..") for part in parts):
                    return vault_real, parts
        raise ValidateInputError(f"control_tree_unsafe:{raw_dest}")
    if not raw_dest.name or raw_dest.name in (".", "..") or ".." in raw_dest.parts:
        raise _ingest_vault_required_error(raw_dest)
    abs_dest = raw_dest if raw_dest.is_absolute() else Path(os.getcwd()) / raw_dest
    # Without vault=, accept ONLY a lexical <vault>/raw destination where <vault>,
    # <vault>/raw, and either <vault>/.octopus-kb/ or <vault>/wiki/ are real directories.
    if abs_dest.name != "raw":
        raise _ingest_vault_required_error(raw_dest)
    parent = abs_dest.parent
    if parent == abs_dest:
        raise _ingest_vault_required_error(raw_dest)
    for anc in parent.parents:
        try:
            rel_from_anc = abs_dest.relative_to(anc).parts
        except ValueError:
            continue
        if not rel_from_anc:
            continue
        if rel_from_anc[0].casefold() == "raw" or _is_vault_marker_dir(anc):
            raise _ingest_vault_required_error(raw_dest)
    if not _is_real_dir(parent) or not _is_real_dir(abs_dest):
        raise _ingest_vault_required_error(raw_dest)
    if not (_is_real_dir(parent / MANAGED_DIR) or _is_real_dir(parent / "wiki")):
        raise _ingest_vault_required_error(raw_dest)
    return parent.resolve(), ("raw",)


def _resolve_unique_path(dest_dir: Path, slug: str, *, vault: Path | None = None) -> Path:
    if vault is None:
        raw_dest = Path(dest_dir)
        abs_dest = raw_dest if raw_dest.is_absolute() else Path(os.getcwd()) / raw_dest
        if (
            abs_dest.name
            and abs_dest.name not in (".", "..")
            and ".." not in raw_dest.parts
            and abs_dest.parent != abs_dest
            and _is_real_dir(abs_dest)
            and _is_real_dir(abs_dest.parent)
        ):
            vault_root, rel_parts = abs_dest.parent.resolve(), (abs_dest.name,)
            require_control_dir(vault_root, create=False, base_dir=rel_parts[0])
        else:
            vault_root, rel_parts = _resolve_dest_parts(dest_dir, None)
            require_control_dir(vault_root, *rel_parts[1:], create=True, base_dir=rel_parts[0])
    else:
        vault_root, rel_parts = _resolve_dest_parts(dest_dir, vault)
        if not vault_root.exists() and not vault_root.is_symlink():
            vault_root.mkdir(parents=True, exist_ok=True)
        require_control_dir(vault_root, *rel_parts[1:], create=True, base_dir=rel_parts[0])

    def _capped_filename(suffix_text: str) -> str:
        full_name = f"{slug}{suffix_text}"
        if len(full_name.encode("utf-8")) <= MAX_FILENAME_BYTES:
            return full_name
        stem_budget = MAX_FILENAME_BYTES - len(suffix_text.encode("utf-8"))
        capped = cap_utf8_slug(slug, max_bytes=stem_budget)
        return f"{capped}{suffix_text}"

    candidate = require_safe_inplace_leaf(
        vault_root, *rel_parts[1:], _capped_filename(".md"), base_dir=rel_parts[0]
    )
    if not candidate.exists():
        return candidate

    index = 2
    while True:
        candidate = require_safe_inplace_leaf(
            vault_root,
            *rel_parts[1:],
            _capped_filename(f"-{index}.md"),
            base_dir=rel_parts[0],
        )
        if not candidate.exists():
            return candidate
        index += 1
