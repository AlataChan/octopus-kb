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


@dataclass(frozen=True, slots=True)
class MarkdownImage:
    alt: str
    target: str
    title_part: str = ""
    is_angle_bracketed: bool = False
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
            if _is_escaped(masked_pass1, pos):
                pos += 1
                continue
            tick_end = pos
            while tick_end < length and masked_pass1[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - pos
            para_break = masked_pass1.find("\n\n", tick_end)
            search = tick_end
            close_end = -1
            while search < length:
                idx = masked_pass1.find("`", search)
                if idx == -1 or (para_break != -1 and idx > para_break):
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


def _is_escaped(text: str, index: int) -> bool:
    backslashes = 0
    pos = index - 1
    while pos >= 0 and text[pos] == "\\":
        backslashes += 1
        pos -= 1
    return (backslashes % 2) == 1


def _match_brackets_on_line(masked: str, line_start: int, line_end: int) -> dict[int, int]:
    """Return ``{open_bracket_idx: close_bracket_idx}`` in a single O(L) stack pass."""
    matches: dict[int, int] = {}
    stack: list[int] = []
    pos = line_start
    while pos < line_end:
        ch = masked[pos]
        if ch == "\\" and pos + 1 < line_end:
            pos += 2
            continue
        if ch == "[":
            stack.append(pos)
        elif ch == "]":
            if stack:
                matches[stack.pop()] = pos
        pos += 1
    return matches


def _match_parens_on_line(masked: str, line_start: int, line_end: int) -> list[int]:
    """Return ``close_from[idx - line_start]``: matching ``')'`` index for a scan starting at
    ``idx`` in state ``in_quote=None`` (or ``-1`` if unmatched), in O(L) time.

    Uses a right-to-left dynamic program over the three quote states (``None``, ``"``, ``'``)
    respecting backslash escapes, ``\\r`` barriers, nested ``(...)``, and quotes opened by
    ``"`` or ``'`` when preceded by a space or tab.
    """
    n = line_end - line_start
    starts: list[int] = []
    pos = line_start
    while pos < line_end:
        starts.append(pos)
        if masked[pos] == "\\" and pos + 1 < line_end:
            pos += 2
        else:
            pos += 1
    starts.append(line_end)

    f_none = [-1] * (n + 1)
    f_dquote = [-1] * (n + 1)
    f_squote = [-1] * (n + 1)

    for k in range(len(starts) - 2, -1, -1):
        idx = starts[k]
        nxt = starts[k + 1]
        off = idx - line_start
        nxt_off = nxt - line_start
        if nxt - idx == 2:
            f_none[off] = f_none[nxt_off]
            f_dquote[off] = f_dquote[nxt_off]
            f_squote[off] = f_squote[nxt_off]
            continue

        ch = masked[idx]
        if ch == "\r":
            continue
        if ch == ")":
            f_none[off] = idx
            f_dquote[off] = f_dquote[nxt_off]
            f_squote[off] = f_squote[nxt_off]
        elif ch == "(":
            inner_close = f_none[nxt_off]
            if inner_close != -1:
                f_none[off] = f_none[inner_close + 1 - line_start]
            f_dquote[off] = f_dquote[nxt_off]
            f_squote[off] = f_squote[nxt_off]
        elif ch == '"':
            if idx > line_start and masked[idx - 1] in (" ", "\t"):
                f_none[off] = f_dquote[nxt_off]
            else:
                f_none[off] = f_none[nxt_off]
            f_dquote[off] = f_none[nxt_off]
            f_squote[off] = f_squote[nxt_off]
        elif ch == "'":
            if idx > line_start and masked[idx - 1] in (" ", "\t"):
                f_none[off] = f_squote[nxt_off]
            else:
                f_none[off] = f_none[nxt_off]
            f_dquote[off] = f_dquote[nxt_off]
            f_squote[off] = f_none[nxt_off]
        else:
            f_none[off] = f_none[nxt_off]
            f_dquote[off] = f_dquote[nxt_off]
            f_squote[off] = f_squote[nxt_off]

    return f_none


def _parse_image_destination(
    text: str,
    masked: str,
    open_paren: int,
    line_start: int,
    line_end: int,
    *,
    paren_close: list[int],
    last_close_paren: int,
    last_close_angle: int,
) -> tuple[str, str, bool, int] | None:
    """Parse ``(dest [title])`` starting at ``open_paren`` within ``[open_paren, line_end)``.

    Returns ``(target, title_part, is_angle_bracketed, close_paren_index)`` or ``None``.
    """
    if last_close_paren <= open_paren:
        return None
    pos = open_paren + 1
    while pos < line_end and masked[pos] in (" ", "\t"):
        pos += 1
    if pos >= line_end:
        return None

    if masked[pos] == "<":
        if last_close_angle <= pos:
            return None
        dest_start = pos + 1
        cur = dest_start
        while cur < line_end:
            ch = masked[cur]
            if ch == "\\" and cur + 1 < line_end:
                cur += 2
                continue
            if ch in ("\n", "\r", "<"):
                return None
            if ch == ">":
                break
            cur += 1
        if cur >= line_end or masked[cur] != ">":
            return None
        dest_end = cur
        after = cur + 1
        title_start = after
        while after < line_end and masked[after] in (" ", "\t"):
            after += 1
        if after < line_end and masked[after] == ")":
            return text[dest_start:dest_end], "", True, after
        if after > title_start and after < line_end and masked[after] in ('"', "'"):
            quote = masked[after]
            qpos = after + 1
            while qpos < line_end:
                qch = masked[qpos]
                if qch == "\\" and qpos + 1 < line_end:
                    qpos += 2
                    continue
                if qch == "\n":
                    return None
                if qch == quote:
                    break
                qpos += 1
            if qpos >= line_end or masked[qpos] != quote:
                return None
            tail = qpos + 1
            while tail < line_end and masked[tail] in (" ", "\t"):
                tail += 1
            if tail < line_end and masked[tail] == ")":
                return text[dest_start:dest_end], text[title_start : qpos + 1], True, tail
        return None

    # Unbracketed destination: O(1) lookup via precomputed quote-aware paren table.
    # A quote immediately at the destination start (cur == pos) does not open a title quote.
    lookup_idx = pos + 1 if masked[pos] in ('"', "'") else pos
    matched_close = paren_close[lookup_idx - line_start]
    if matched_close == -1:
        return None
    cur = matched_close

    raw_inner = text[pos:cur]
    stripped_right = raw_inner.rstrip(" \t")
    if not stripped_right:
        return "", "", False, cur

    # Detect optional trailing quoted title: ``<dest><spaces>"title"`` or ``'title'``
    title_part = ""
    target_text = stripped_right
    if len(stripped_right) >= 2 and stripped_right[-1] in ('"', "'"):
        quote = stripped_right[-1]
        # Walk backwards to find the unescaped opening quote preceded by whitespace
        qidx = len(stripped_right) - 2
        while qidx >= 0:
            if stripped_right[qidx] == quote and not _is_escaped(stripped_right, qidx):
                break
            qidx -= 1
        if qidx > 0 and stripped_right[qidx - 1] in (" ", "\t"):
            ws_start = qidx
            while ws_start > 0 and stripped_right[ws_start - 1] in (" ", "\t"):
                ws_start -= 1
            candidate_dest = stripped_right[:ws_start]
            if candidate_dest:
                target_text = candidate_dest
                title_part = stripped_right[ws_start:]
    return target_text, title_part, False, cur


def parse_markdown_images(text: str) -> list[MarkdownImage]:
    """Parse inline Markdown images ``![alt](target [title])`` outside code blocks/spans."""
    masked = mask_markdown_code(text)
    images: list[MarkdownImage] = []
    length = len(masked)
    line_start = 0
    while line_start < length:
        nl = masked.find("\n", line_start)
        line_end = length if nl == -1 else nl
        if line_end - line_start >= 4 and "![" in masked[line_start:line_end]:
            bracket_match = _match_brackets_on_line(masked, line_start, line_end)
            if bracket_match:
                last_close_paren = masked.rfind(")", line_start, line_end)
                if last_close_paren != -1:
                    last_close_angle = masked.rfind(">", line_start, line_end)
                    paren_close = _match_parens_on_line(masked, line_start, line_end)
                    pos = line_start
                    while pos < line_end - 1:
                        bang = masked.find("![", pos, line_end)
                        if bang == -1:
                            break
                        if _is_escaped(masked, bang):
                            pos = bang + 2
                            continue
                        close_bracket = bracket_match.get(bang + 1)
                        if close_bracket is None:
                            pos = bang + 2
                            continue
                        open_paren = close_bracket + 1
                        if open_paren >= line_end or masked[open_paren] != "(":
                            pos = close_bracket + 1
                            continue
                        parsed = _parse_image_destination(
                            text,
                            masked,
                            open_paren,
                            line_start,
                            line_end,
                            paren_close=paren_close,
                            last_close_paren=last_close_paren,
                            last_close_angle=last_close_angle,
                        )
                        if parsed is None:
                            pos = open_paren + 1
                            continue
                        target, title_part, is_angle, close_paren = parsed
                        images.append(
                            MarkdownImage(
                                alt=text[bang + 2 : close_bracket],
                                target=target,
                                title_part=title_part,
                                is_angle_bracketed=is_angle,
                                span=(bang, close_paren + 1),
                            )
                        )
                        pos = close_paren + 1
        if nl == -1:
            break
        line_start = nl + 1
    return images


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
    #    Because candidates are sorted by non-increasing length, any previously accepted
    #    interval has length >= (end - start) and therefore cannot lie strictly inside
    #    (start, end) without covering either ``start`` or ``end - 1``. Thus overlap check
    #    is O(1) via a character occupancy map, and total occupancy marks are <= len(searchable).
    candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2], item[3]))
    occupied = bytearray(len(searchable))
    surviving: list[tuple[int, PageRecord, str]] = []
    for start, end, _page_idx, _alias_idx, page, alias, suppressed in candidates:
        if start >= end or occupied[start] or occupied[end - 1]:
            continue
        occupied[start:end] = b"\x01" * (end - start)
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
