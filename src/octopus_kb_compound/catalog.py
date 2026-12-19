"""Redacted, byte-capped catalog of eligible wiki pages for `propose`."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import yaml

from octopus_kb_compound.links import _is_ascii_word
from octopus_kb_compound.profile import load_vault_profile


SUMMARY_MAX_CHARS = 160
_FRONTMATTER_CHUNK_BYTES = 8192
_BASE_YAML_LOADER = getattr(yaml, "CBaseLoader", yaml.BaseLoader)


class _StrictCatalogLoader(_BASE_YAML_LOADER):
    """Fast BaseLoader enforcing the same duplicate/unhashable key rejection as FrontmatterLoader."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                already = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unacceptable key (unhashable)",
                    key_node.start_mark,
                ) from exc
            if already:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


@dataclass(frozen=True, slots=True)
class CatalogResult:
    allowed: bool
    disposition: str
    text: str
    eligible_count: int
    included_count: int
    omitted_count: int
    stderr_warning: str | None = None


@dataclass(frozen=True, slots=True)
class _RawPageEntry:
    path: str
    title: str
    role: str
    aliases: tuple[str, ...]
    summary: str


def build_wiki_catalog(
    vault_root: Path,
    *,
    raw_body: str,
    policy,
    endpoint: str,
    model: str,
    max_catalog_bytes: int,
) -> CatalogResult:
    """Build a redacted, ordered, UTF-8 byte-capped catalog of eligible wiki pages.

    Must be called inside an active ``secret_scope`` so active credentials are
    masked before summary clipping and serialization.
    """
    if max_catalog_bytes <= 0:
        return CatalogResult(
            allowed=True,
            disposition="allowed",
            text="",
            eligible_count=0,
            included_count=0,
            omitted_count=0,
        )

    profile = load_vault_profile(vault_root)
    entries = _collect_eligible_wiki_pages(vault_root, profile.exclude_globs)

    # Flatten all complete field values into a single batch for policy.apply.
    flat_texts: list[str] = []
    alias_counts: list[int] = []
    for entry in entries:
        flat_texts.append(entry.path)
        flat_texts.append(entry.title)
        flat_texts.append(entry.role)
        flat_texts.append(entry.summary)
        alias_counts.append(len(entry.aliases))
        flat_texts.extend(entry.aliases)

    decision = policy.apply(endpoint=endpoint, model=model, texts=flat_texts)
    if not decision.allowed:
        return CatalogResult(
            allowed=False,
            disposition=decision.disposition,
            text="",
            eligible_count=len(entries),
            included_count=0,
            omitted_count=0,
        )

    redacted_entries: list[_RawPageEntry] = []
    cursor = 0
    redacted_texts = decision.texts
    for alias_count in alias_counts:
        r_path = redacted_texts[cursor]
        r_title = _one_line(redacted_texts[cursor + 1])
        r_role = _one_line(redacted_texts[cursor + 2])
        r_summary = _one_line(redacted_texts[cursor + 3])[:SUMMARY_MAX_CHARS]
        cursor += 4
        r_aliases = tuple(
            cleaned
            for cleaned in (_one_line(redacted_texts[cursor + i]) for i in range(alias_count))
            if cleaned
        )
        cursor += alias_count
        redacted_entries.append(
            _RawPageEntry(
                path=r_path,
                title=r_title,
                role=r_role,
                aliases=r_aliases,
                summary=r_summary,
            )
        )

    if not redacted_entries:
        return CatalogResult(
            allowed=True,
            disposition="allowed",
            text="",
            eligible_count=0,
            included_count=0,
            omitted_count=0,
        )

    # Order: pages whose title or alias occurs in raw_body first, then the rest; ties by path.
    haystack = raw_body.casefold()
    matched: list[_RawPageEntry] = []
    unmatched: list[_RawPageEntry] = []
    for entry in redacted_entries:
        if _entry_matches_raw(entry, haystack):
            matched.append(entry)
        else:
            unmatched.append(entry)
    ordered = matched + unmatched

    row_strs = [_serialize_row(entry) for entry in ordered]
    packed, included_count, omitted_count, warning = _pack_rows(row_strs, max_catalog_bytes)

    # Verify the serialized output itself stays within cap after a second policy pass.
    if packed:
        verify = policy.apply(endpoint=endpoint, model=model, texts=[packed])
        if not verify.allowed:
            return CatalogResult(
                allowed=False,
                disposition=verify.disposition,
                text="",
                eligible_count=len(ordered),
                included_count=0,
                omitted_count=0,
            )
        if len(verify.texts[0].encode("utf-8")) > max_catalog_bytes:
            row_verify = policy.apply(endpoint=endpoint, model=model, texts=row_strs)
            if not row_verify.allowed:
                return CatalogResult(
                    allowed=False,
                    disposition=row_verify.disposition,
                    text="",
                    eligible_count=len(ordered),
                    included_count=0,
                    omitted_count=0,
                )
            packed, included_count, omitted_count, warning = _pack_rows(
                list(row_verify.texts), max_catalog_bytes
            )

    return CatalogResult(
        allowed=True,
        disposition="allowed",
        text=packed,
        eligible_count=len(ordered),
        included_count=included_count,
        omitted_count=omitted_count,
        stderr_warning=warning,
    )


def _one_line(value: str) -> str:
    if not value:
        return ""
    return " ".join(value.split())


def _serialize_row(entry: _RawPageEntry) -> str:
    return json.dumps(
        {
            "path": entry.path,
            "title": entry.title,
            "role": entry.role,
            "aliases": list(entry.aliases),
            "summary": entry.summary,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _footer_line(omitted: int) -> str:
    return f"{omitted} pages omitted"


def _pack_rows(row_strs: list[str], cap: int) -> tuple[str, int, int, str | None]:
    total = len(row_strs)
    if total == 0:
        return "", 0, 0, None
    row_lens = [len(s.encode("utf-8")) for s in row_strs]
    all_bytes = sum(row_lens) + (total - 1)
    if all_bytes <= cap:
        return "\n".join(row_strs), total, 0, None

    included: list[str] = []
    included_bytes = 0
    for r_str, r_len in zip(row_strs, row_lens, strict=True):
        cand_k = len(included) + 1
        max_omitted = total - cand_k
        if max_omitted <= 0:
            # Cannot fit all rows because all_bytes > cap.
            continue
        footer_bytes = len(_footer_line(max_omitted).encode("utf-8"))
        # Total bytes with cand_k rows + (cand_k - 1) row separators + 1 footer separator + footer.
        needed = included_bytes + r_len + cand_k + footer_bytes
        if needed <= cap:
            included.append(r_str)
            included_bytes += r_len

    omitted = total - len(included)
    footer = _footer_line(omitted)
    if included:
        return "\n".join(included) + "\n" + footer, len(included), omitted, None

    if len(footer.encode("utf-8")) <= cap:
        return footer, 0, omitted, None

    warning = (
        f"warning: wiki catalog omitted all {omitted} pages "
        f"(propose.max_catalog_bytes={cap} is smaller than the omission line)"
    )
    return "", 0, omitted, warning


def _entry_matches_raw(entry: _RawPageEntry, haystack_cf: str) -> bool:
    if _name_matches(entry.title, haystack_cf):
        return True
    for alias in entry.aliases:
        if _name_matches(alias, haystack_cf):
            return True
    return False


def _name_matches(name: str, haystack_cf: str) -> bool:
    candidate = name.strip()
    if len(candidate) < 2:
        return False
    needle = candidate.casefold()
    if len(needle) < 2 or needle not in haystack_cf:
        return False
    need_left = _is_ascii_word(needle[0])
    need_right = _is_ascii_word(needle[-1])
    if not need_left and not need_right:
        return True
    start = 0
    needle_len = len(needle)
    hay_len = len(haystack_cf)
    while True:
        pos = haystack_cf.find(needle, start)
        if pos == -1:
            return False
        end = pos + needle_len
        left_ok = (not need_left) or pos == 0 or (not _is_ascii_word(haystack_cf[pos - 1]))
        right_ok = (not need_right) or end == hay_len or (not _is_ascii_word(haystack_cf[end]))
        if left_ok and right_ok:
            return True
        start = pos + 1


def _collect_eligible_wiki_pages(root: Path, exclude_globs: list[str]) -> list[_RawPageEntry]:
    wiki_dir = root / "wiki"
    try:
        wiki_st = os.lstat(wiki_dir)
    except OSError:
        return []
    if stat.S_ISLNK(wiki_st.st_mode) or not stat.S_ISDIR(wiki_st.st_mode):
        return []

    found: list[_RawPageEntry] = []
    stack: list[tuple[Path, str]] = [(wiki_dir, "wiki")]
    while stack:
        current_dir, rel_dir = stack.pop()
        try:
            scanner = os.scandir(current_dir)
        except OSError:
            continue
        with scanner as it:
            for entry in it:
                name = entry.name
                if name.startswith("."):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                rel_posix = f"{rel_dir}/{name}"
                if stat.S_ISDIR(st.st_mode):
                    stack.append((Path(entry.path), rel_posix))
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if not name.endswith(".md"):
                    continue
                if st.st_nlink != 1:
                    continue
                if exclude_globs and any(fnmatch(rel_posix, pat) for pat in exclude_globs):
                    continue
                fm = _read_frontmatter_only(
                    Path(entry.path), expected_ident=(st.st_dev, st.st_ino)
                )
                if fm is None:
                    # File became ineligible (e.g. symlink/hardlink/non-regular) at open time.
                    continue
                raw_title = fm.get("title")
                title = raw_title if isinstance(raw_title, str) and raw_title.strip() else Path(name).stem
                raw_role = fm.get("role")
                role = raw_role if isinstance(raw_role, str) else ""
                raw_summary = fm.get("summary")
                summary = raw_summary if isinstance(raw_summary, str) else ""
                raw_aliases = fm.get("aliases")
                aliases: list[str] = []
                if isinstance(raw_aliases, list):
                    for item in raw_aliases:
                        if isinstance(item, str) and item.strip():
                            aliases.append(item)
                found.append(
                    _RawPageEntry(
                        path=rel_posix,
                        title=title,
                        role=role,
                        aliases=tuple(aliases),
                        summary=summary,
                    )
                )

    found.sort(key=lambda item: item.path)
    return found


def _scan_closing_delimiter(
    prev_tail: bytes,
    piece: bytes,
    total_before: int,
) -> tuple[int | None, bytes]:
    """Scan ONLY ``prev_tail + piece`` for a closing ``---`` line delimiter.

    Returns ``(close_offset_in_body_bytes, next_tail)`` where ``next_tail`` is at most
    4 bytes (enough to preserve ``\\n---`` / ``\\r---`` across chunk boundaries).
    """
    window = prev_tail + piece
    tail_len = len(prev_tail)
    win_len = len(window)
    search_pos = 0
    while True:
        idx = window.find(b"---", search_pos)
        if idx == -1:
            break
        if idx > 0 and window[idx - 1] in (10, 13):
            after = idx + 3
            if after < win_len:
                if window[after] in (10, 13):
                    return total_before + (idx - tail_len), window[-4:]
            else:
                # '---' sits right at the end of this chunk; keep 4-byte carry for next chunk or EOF.
                break
        search_pos = idx + 1
    return None, window[-4:]


def _read_frontmatter_only(
    path: Path,
    *,
    expected_ident: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """Read and parse only the YAML frontmatter block without loading page body text.

    Scans only new bytes per chunk with a 4-byte carry and decodes UTF-8 at most once
    when a closing delimiter is found. Returns ``None`` if the opened file is not a
    regular single-link file or does not match ``expected_ident``.
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        if expected_ident is not None and (st.st_dev, st.st_ino) != expected_ident:
            return None

        first = os.read(fd, _FRONTMATTER_CHUNK_BYTES)
        if not first:
            return {}
        while len(first) < 8:
            more_hdr = os.read(fd, _FRONTMATTER_CHUNK_BYTES)
            if not more_hdr:
                break
            first += more_hdr

        pos = 3 if first.startswith(b"\xef\xbb\xbf") else 0
        if first.startswith(b"---\r\n", pos):
            body_start = pos + 5
        elif first.startswith(b"---\n", pos) or first.startswith(b"---\r", pos):
            body_start = pos + 4
        else:
            return {}

        body_chunks: list[bytes] = []
        total_body = 0
        prev_tail = b"\n"
        close_offset: int | None = None

        piece = first[body_start:]
        while True:
            close_offset, prev_tail = _scan_closing_delimiter(prev_tail, piece, total_body)
            body_chunks.append(piece)
            total_body += len(piece)
            if close_offset is not None:
                break
            more = os.read(fd, _FRONTMATTER_CHUNK_BYTES)
            if not more:
                if prev_tail in (b"\n---", b"\r---"):
                    close_offset = total_body - 3
                break
            piece = more
    except OSError:
        return {}
    finally:
        os.close(fd)

    if close_offset is None or close_offset <= 0:
        return {}

    fm_bytes = b"".join(body_chunks)[:close_offset]
    fm_text = fm_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    if not fm_text.strip():
        return {}
    try:
        parsed = yaml.load(fm_text, Loader=_StrictCatalogLoader)
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
