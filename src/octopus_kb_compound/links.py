from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from octopus_kb_compound.models import LinkSuggestion, PageRecord

_WIKILINK_RE = re.compile(r"(!)?\[\[([^\[\]\r\n]+)\]\]")
_MD_HASH_RE = re.compile(r"\.md#", re.ASCII | re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class WikiLink:
    target: str
    heading: str | None = None
    block: str | None = None
    alias: str | None = None
    is_embed: bool = False
    span: tuple[int, int] = (0, 0)


def _strip_blockquote_prefix(line: str) -> tuple[int, str]:
    """Strip leading CommonMark blockquote markers (``^ {0,3}> ?``), returning ``(depth, rest)``."""
    depth = 0
    pos = 0
    n = len(line)
    while pos < n:
        spaces = 0
        while pos + spaces < n and line[pos + spaces] == " " and spaces < 3:
            spaces += 1
        if pos + spaces < n and line[pos + spaces] == ">":
            depth += 1
            pos += spaces + 1
            if pos < n and line[pos] == " ":
                pos += 1
            continue
        break
    return depth, line[pos:]


def mask_markdown_code(text: str) -> str:
    """Replace fenced code blocks (``` / ~~~, including in blockquotes) and inline code spans with spaces.

    Preserves string length and line breaks so parsed spans index directly into ``text``.
    """
    chars = list(text)
    length = len(chars)
    fence_char: str | None = None
    fence_len = 0
    fence_depth = 0

    line_start = 0
    while line_start < length:
        nl = text.find("\n", line_start)
        line_end = length if nl == -1 else nl
        line = text[line_start:line_end]
        quote_depth, content = _strip_blockquote_prefix(line)
        stripped_leading = content.lstrip(" ")
        leading_spaces = len(content) - len(stripped_leading)

        if fence_char is not None and quote_depth < fence_depth:
            fence_char = None
            fence_len = 0
            fence_depth = 0

        if fence_char is None:
            if leading_spaces <= 3 and stripped_leading:
                ch = stripped_leading[0]
                if ch in ("`", "~"):
                    run = 0
                    while run < len(stripped_leading) and stripped_leading[run] == ch:
                        run += 1
                    rest = stripped_leading[run:]
                    if run >= 3 and (ch == "~" or "`" not in rest):
                        fence_char = ch
                        fence_len = run
                        fence_depth = quote_depth
                        for idx in range(line_start, line_end):
                            if chars[idx] != "\r":
                                chars[idx] = " "
        else:
            for idx in range(line_start, line_end):
                if chars[idx] != "\r":
                    chars[idx] = " "
            if (
                quote_depth == fence_depth
                and leading_spaces <= 3
                and stripped_leading.startswith(fence_char * fence_len)
            ):
                run = 0
                while run < len(stripped_leading) and stripped_leading[run] == fence_char:
                    run += 1
                if stripped_leading[run:].strip(" \t\r") == "":
                    fence_char = None
                    fence_len = 0
                    fence_depth = 0

        if nl == -1:
            break
        line_start = nl + 1

    masked_pass1 = "".join(chars)
    pos = 0
    while pos < length:
        if masked_pass1[pos] == "`":
            tick_end = pos
            while tick_end < length and masked_pass1[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - pos
            search = tick_end
            close_end = -1
            while search < length:
                idx = masked_pass1.find("`", search)
                if idx == -1 or "\n\n" in masked_pass1[tick_end:idx]:
                    break
                run_end = idx
                while run_end < length and masked_pass1[run_end] == "`":
                    run_end += 1
                if run_end - idx == tick_len:
                    close_end = run_end
                    break
                search = run_end
            if close_end != -1:
                for i in range(pos, close_end):
                    if chars[i] not in ("\n", "\r"):
                        chars[i] = " "
                pos = close_end
                continue
            pos = tick_end
            continue
        pos += 1

    return "".join(chars)


def _split_target_fragment(raw_target: str) -> tuple[str, str | None, str | None]:
    raw = raw_target.strip()
    if not raw:
        return "", None, None

    if raw.startswith("#"):
        target = ""
        frag = raw[1:]
    else:
        md_hash_match = _MD_HASH_RE.search(raw)
        if md_hash_match is not None:
            target = raw[: md_hash_match.start() + 3]
            frag = raw[md_hash_match.end() :]
        elif raw.casefold().endswith(".md"):
            target = raw
            frag = ""
        elif "##" in raw:
            idx = raw.index("##")
            target = raw[: idx + 1]
            frag = raw[idx + 2 :]
        elif "#" in raw:
            idx = raw.index("#")
            if idx == len(raw) - 1:
                # Trailing '#' belongs to the page name (e.g., C#, F#, wiki/C#)
                target = raw
                frag = ""
            else:
                target = raw[:idx]
                frag = raw[idx + 1 :]
        else:
            target = raw
            frag = ""

    target = target.strip()
    frag = frag.strip()
    if not frag:
        return target, None, None
    if frag.startswith("^"):
        return target, None, frag[1:].strip() or None
    if "#^" in frag:
        heading_part, block_part = frag.split("#^", 1)
        return target, heading_part.strip() or None, block_part.strip() or None
    return target, frag, None


def parse_wikilinks(text: str) -> list[WikiLink]:
    """Parse wikilinks and embeds from Markdown, stripping fenced and inline code."""
    masked = mask_markdown_code(text)
    links: list[WikiLink] = []
    for match in _WIKILINK_RE.finditer(masked):
        is_embed = bool(match.group(1))
        inner = match.group(2)
        if "|" in inner:
            raw_target, raw_alias = inner.split("|", 1)
            alias = raw_alias.strip() or None
        else:
            raw_target = inner
            alias = None
        target, heading, block = _split_target_fragment(raw_target)
        links.append(
            WikiLink(
                target=target,
                heading=heading,
                block=block,
                alias=alias,
                is_embed=is_embed,
                span=(match.start(), match.end()),
            )
        )
    return links


def is_asset_embed(link: WikiLink) -> bool:
    """Return True if ``link`` is an embed whose target has a non-.md file extension."""
    if not link.is_embed or not link.target:
        return False
    suffix = PurePosixPath(link.target.replace("\\", "/")).suffix.casefold()
    return bool(suffix) and suffix != ".md"


def extract_wikilinks(text: str) -> list[str]:
    """Return page targets of wikilinks in ``text`` (compatibility wrapper over parse_wikilinks)."""
    return [
        link.target
        for link in parse_wikilinks(text)
        if link.target and not is_asset_embed(link)
    ]


def normalize_page_name(name: str) -> str:
    normalized = name.strip().casefold()
    normalized = re.sub(r"[^\w+#]+|_", "", normalized, flags=re.UNICODE)
    if not any(ch.isalnum() for ch in normalized):
        return ""
    return normalized


def _strip_one_leading_path_prefix(raw_target: str) -> str:
    raw = raw_target.strip().replace("\\", "/")
    if raw.startswith("./"):
        return raw[2:]
    if raw.startswith("/"):
        return raw[1:]
    return raw


def _is_revision_part_page(page: PageRecord) -> bool:
    """Return True iff ``page`` is an active delivery-envelope revision part page.

    Exact rule: vault-relative POSIX path matches
    ``.octopus-kb/revisions/<revision_id>/<part_file>.md``.
    """
    parts = PurePosixPath(page.path).parts
    return (
        len(parts) == 4
        and parts[0] == ".octopus-kb"
        and parts[1] == "revisions"
        and bool(parts[2])
        and parts[3].endswith(".md")
    )


def is_explicit_path_target(raw_target: str) -> bool:
    """Classify ``raw_target`` BEFORE stripping any leading ``./`` or ``/``.

    A target containing ``/``, starting with ``./`` or ``/``, or ending in ``.md``
    names an explicit vault-relative path.
    """
    raw = raw_target.strip().replace("\\", "/")
    if not raw:
        return False
    return (
        "/" in raw
        or raw.startswith("./")
        or raw.startswith("/")
        or raw.casefold().endswith(".md")
    )


class PageLinkIndex:
    """Path-first wikilink and alias resolver backed by vault-relative PageRecord paths."""

    def __init__(self, pages: list[PageRecord]):
        self.pages = list(pages)
        self.by_path: dict[str, PageRecord] = {}
        self._exact_rel: dict[str, PageRecord] = {}
        self._revision_part_by_title: dict[str, list[PageRecord]] = {}
        self.alias_pages: dict[str, list[PageRecord]] = collect_alias_pages(pages)

        for page in pages:
            rel = PurePosixPath(page.path).as_posix()
            self.by_path[page.path] = page
            self._exact_rel[rel] = page
            if _is_revision_part_page(page):
                title_key = page.title.strip()
                if title_key:
                    bucket = self._revision_part_by_title.setdefault(title_key, [])
                    if all(existing.path != page.path for existing in bucket):
                        bucket.append(page)

    def resolve_explicit_matches(self, raw_target: str) -> list[PageRecord]:
        """Resolve an explicit path target strictly by exact case-sensitive vault-relative path.

        Strips at most one leading ``./`` or ``/``, then matches ``self._exact_rel``
        verbatim as given and then with ``.md`` appended (no title, alias, or case-fold
        fallback). Narrow exception: when no exact path matches and the unstripped
        target does not start with ``./`` or ``/`` and does not end in ``.md``, matches
        verbatim ``page.title`` strictly on active ``.octopus-kb/revisions/<rev>/<part>.md``
        revision part pages.
        """
        raw_stripped = raw_target.strip()
        if not raw_stripped:
            return []
        candidate = _strip_one_leading_path_prefix(raw_stripped)
        if candidate:
            direct = self._exact_rel.get(candidate)
            if direct is not None:
                return [direct]
            with_ext = self._exact_rel.get(f"{candidate}.md")
            if with_ext is not None:
                return [with_ext]
        raw_posix = raw_stripped.replace("\\", "/")
        if (
            not raw_posix.startswith("./")
            and not raw_posix.startswith("/")
            and not raw_posix.casefold().endswith(".md")
        ):
            return list(self._revision_part_by_title.get(raw_stripped, []))
        return []

    def resolve_explicit_path(self, raw_target: str) -> PageRecord | None:
        matches = self.resolve_explicit_matches(raw_target)
        if len(matches) == 1:
            return matches[0]
        return None

    def resolve_target(self, raw_target: str) -> PageRecord | None:
        if not raw_target or not raw_target.strip():
            return None

        # 1. Classify BEFORE stripping anything: explicit vault-relative paths
        #    resolve only via exact case-sensitive path lookup (+ narrow revision part IDs).
        if is_explicit_path_target(raw_target):
            return self.resolve_explicit_path(raw_target)

        # 2. Bare title or alias applies only when unambiguous across vault paths.
        key = normalize_page_name(raw_target)
        if not key:
            return None
        matched = self.alias_pages.get(key, [])
        if len(matched) == 1:
            return matched[0]
        return None

    def resolve_link(
        self,
        link: WikiLink,
        *,
        source_page: PageRecord | None = None,
    ) -> PageRecord | None:
        if is_asset_embed(link):
            return None
        if not link.target:
            return source_page
        return self.resolve_target(link.target)


def build_page_link_index(pages: list[PageRecord]) -> PageLinkIndex:
    return PageLinkIndex(pages)


def collect_alias_pages(pages: list[PageRecord]) -> dict[str, list[PageRecord]]:
    """Map normalized alias keys to the distinct PageRecords (by path) that claim them."""
    alias_pages: dict[str, list[PageRecord]] = {}
    for page in pages:
        for alias in _page_aliases(page):
            key = normalize_page_name(alias)
            if not key:
                continue
            bucket = alias_pages.setdefault(key, [])
            if all(existing.path != page.path for existing in bucket):
                bucket.append(page)
    return alias_pages


def build_alias_index(pages: list[PageRecord]) -> dict[str, str]:
    alias_pages = collect_alias_pages(pages)
    return {
        alias: matched[0].title
        for alias, matched in alias_pages.items()
        if len(matched) == 1
    }


def frontmatter_aliases(page: PageRecord) -> list[str]:
    raw_aliases = page.frontmatter.get("aliases", [])
    if not isinstance(raw_aliases, list):
        return []
    return [str(item) for item in raw_aliases]


def find_alias_collisions(pages: list[PageRecord]) -> dict[str, list[str]]:
    alias_pages = collect_alias_pages(pages)
    return {
        alias: [page.title for page in matched]
        for alias, matched in alias_pages.items()
        if len(matched) > 1
    }


def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _mask_wikilink_spans(masked_text: str, links: list[WikiLink]) -> str:
    if not links:
        return masked_text
    chars = list(masked_text)
    for link in links:
        start, end = link.span
        for idx in range(start, min(end, len(chars))):
            if chars[idx] not in ("\n", "\r"):
                chars[idx] = " "
    return "".join(chars)


def suggest_links(
    body: str,
    pages: list[PageRecord],
    max_suggestions: int = 10,
    current_title: str | None = None,
    *,
    current_path: str | None = None,
) -> list[LinkSuggestion]:
    page_index = build_page_link_index(pages)
    parsed_links = parse_wikilinks(body)
    existing_paths: set[str] = set()
    existing_keys: set[str] = set()
    for link in parsed_links:
        if not link.target or is_asset_embed(link):
            continue
        existing_keys.add(normalize_page_name(link.target))
        resolved = page_index.resolve_link(link)
        if resolved is not None:
            existing_paths.add(resolved.path)

    current_key = normalize_page_name(current_title or "")
    searchable = _mask_wikilink_spans(mask_markdown_code(body), parsed_links).casefold()
    candidates: list[tuple[int, int, int, int, PageRecord, str, bool]] = []

    for page_idx, page in enumerate(pages):
        is_self = (
            (current_path is not None and page.path == current_path)
            or (
                current_path is None
                and bool(current_key)
                and normalize_page_name(page.title) == current_key
            )
        )
        is_existing = page.path in existing_paths
        for alias_idx, alias in enumerate(_page_aliases(page)):
            alias_cf = alias.casefold()
            if not alias_cf:
                continue
            key = normalize_page_name(alias)
            if not key:
                continue
            resolved = page_index.resolve_target(alias)
            if resolved is None or resolved.path != page.path:
                continue
            prefix = r"(?<![A-Za-z0-9_])" if _is_ascii_word(alias_cf[0]) else ""
            suffix = r"(?![A-Za-z0-9_])" if _is_ascii_word(alias_cf[-1]) else ""
            pattern = f"{prefix}{re.escape(alias_cf)}{suffix}"
            suppressed = is_self or is_existing or (key in existing_keys)
            for match in re.finditer(pattern, searchable):
                candidates.append(
                    (match.start(), match.end(), page_idx, alias_idx, page, alias, suppressed)
                )

    # 1. Suppress ALL overlapping occurrences longest-first before deduplicating pages.
    candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2], item[3]))
    occupied: list[tuple[int, int]] = []
    surviving: list[tuple[int, PageRecord, str]] = []
    for start, end, _page_idx, _alias_idx, page, alias, suppressed in candidates:
        if any(start < occ_end and end > occ_start for occ_start, occ_end in occupied):
            continue
        occupied.append((start, end))
        if not suppressed:
            surviving.append((start, page, alias))

    # 2. Deduplicate pages in document order.
    surviving.sort(key=lambda item: item[0])
    seen_paths: set[str] = set()
    hits: list[LinkSuggestion] = []
    for _start, page, alias in surviving:
        if page.path in seen_paths:
            continue
        seen_paths.add(page.path)
        hits.append(
            LinkSuggestion(
                target_title=page.title,
                anchor_text=alias,
                reason=f"Matched canonical title or alias: {alias}",
            )
        )
        if len(hits) >= max_suggestions:
            break
    return hits


def _page_aliases(page: PageRecord) -> list[str]:
    aliases = [page.title]
    aliases.extend(frontmatter_aliases(page))
    aliases.extend(_path_aliases(page.path))
    return _dedupe_preserve_order(aliases)


def _path_aliases(path: str) -> list[str]:
    pure_path = PurePosixPath(path)
    aliases = [pure_path.name, pure_path.stem]
    if len(pure_path.parts) > 1:
        aliases.append(str(pure_path.with_suffix("")))
        aliases.append(str(pure_path))
    return aliases


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        key = normalize_page_name(item)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result
