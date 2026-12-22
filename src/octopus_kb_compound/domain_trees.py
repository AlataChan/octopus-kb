"""Fault-tree Markdown table parser and domain tree lint rules (Phase 2 B1)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re

from octopus_kb_compound.domain_index import (
    DomainIndex,
    DomainSchema,
    _has_control_chars,
    _norm_text,
    canonical_scope,
)
from octopus_kb_compound.models import LintFinding, PageRecord

TREE_MARKER = "<!-- octopus:tree -->"
MAX_TREE_ROWS = 2_000
MAX_TREE_COLUMNS = 30
MAX_TREE_CELL_CHARS = 2_000
MAX_TREE_CONFLICT_FINDINGS_PER_TREE = 50

_SEP_CELL_RE = re.compile(r"^:?-+:?$")


@dataclass(frozen=True, slots=True)
class TreeRow:
    row_id: str
    causes: tuple[str, ...]
    norm_causes: tuple[str, ...]
    standard: str
    condition: str
    norm_condition: str
    scope: str
    canonical_scope: str | None


@dataclass(frozen=True, slots=True)
class ParsedDomainTree:
    path: str
    entity_type: str
    columns: tuple[str, ...]
    rows: tuple[TreeRow, ...]


@dataclass(frozen=True, slots=True)
class TreeParseResult:
    has_marker: bool
    tree: ParsedDomainTree | None
    error: str | None


def _is_escaped(text: str, pos: int) -> bool:
    backslashes = 0
    idx = pos - 1
    while idx >= 0 and text[idx] == "\\":
        backslashes += 1
        idx -= 1
    return (backslashes % 2) == 1


def _split_table_row(raw_line: str, masked_line: str) -> list[str] | None:
    """Split a Markdown pipe-table row on unescaped pipes outside code spans.

    Trims each cell and unescapes ``\\|`` while otherwise keeping cell content unchanged.
    Returns ``None`` if the line contains no unescaped pipe outside code spans.
    """
    stripped = raw_line.strip()
    if not stripped:
        return None
    lead = len(raw_line) - len(raw_line.lstrip())
    tail_len = len(raw_line) - len(raw_line.rstrip())
    end = len(raw_line) - tail_len
    raw_slice = raw_line[lead:end]
    masked_slice = masked_line[lead:end]

    splits: list[int] = []
    for idx, ch in enumerate(masked_slice):
        if ch == "|" and not _is_escaped(raw_slice, idx):
            splits.append(idx)
    if not splits:
        return None

    seg_start = 0
    seg_end = len(raw_slice)
    if splits[0] == 0:
        seg_start = 1
        splits = splits[1:]
    if splits and splits[-1] == len(raw_slice) - 1:
        seg_end = len(raw_slice) - 1
        splits = splits[:-1]

    if seg_start > seg_end:
        return None

    cells: list[str] = []
    cur = seg_start
    for pos in splits:
        cell = raw_slice[cur:pos].strip().replace(r"\|", "|")
        cells.append(cell)
        cur = pos + 1
    cells.append(raw_slice[cur:seg_end].strip().replace(r"\|", "|"))
    return cells


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(bool(_SEP_CELL_RE.fullmatch(cell)) for cell in cells)


_HTML_TYPE1_OPEN_RE = re.compile(
    r"^<(?:pre|script|style|textarea)(?:[ \t>]|$)",
    re.IGNORECASE,
)
_HTML_TYPE1_CLOSE_RE = re.compile(
    r"</(?:pre|script|style|textarea)>",
    re.IGNORECASE,
)


def _leading_spaces_0_to_3(line: str) -> str | None:
    """Strip 0-3 leading ASCII spaces; return ``None`` if indented >=4 spaces or by a tab."""
    spaces = 0
    while spaces < len(line) and line[spaces] == " ":
        spaces += 1
        if spaces > 3:
            return None
    if spaces < len(line) and line[spaces] == "\t":
        return None
    return line[spaces:]


def _strip_quote_prefix(line: str) -> str:
    """Strip leading spaces/tabs and any run of blockquote ``>`` markers."""
    pos = 0
    length = len(line)
    while pos < length:
        while pos < length and line[pos] in (" ", "\t"):
            pos += 1
        if pos < length and line[pos] == ">":
            pos += 1
            continue
        break
    return line[pos:]


def _strip_nested_prefixes(line: str) -> str:
    """Strip leading whitespace and any run of ``>`` and list markers (``-``/``+``/``*``/``1.``/``1)``)."""
    pos = 0
    length = len(line)
    while pos < length:
        while pos < length and line[pos] in (" ", "\t"):
            pos += 1
        if pos >= length:
            break
        ch = line[pos]
        if ch == ">":
            pos += 1
            continue
        if ch in ("-", "+", "*") and pos + 1 < length and line[pos + 1] in (" ", "\t"):
            pos += 2
            continue
        if ch.isascii() and ch.isdigit():
            d_end = pos
            while d_end < length and line[d_end].isascii() and line[d_end].isdigit():
                d_end += 1
            if (
                1 <= (d_end - pos) <= 9
                and d_end + 1 < length
                and line[d_end] in (".", ")")
                and line[d_end + 1] in (" ", "\t")
            ):
                pos = d_end + 2
                continue
        break
    return line[pos:]


def _is_col0_non_quote(line: str) -> bool:
    """Return True if ``line`` is non-blank, starts at column 0, and does not begin with ``>``."""
    return bool(line) and line[0] not in (" ", "\t", ">")


def _parse_opening_fence(text: str) -> tuple[str, int] | None:
    if not text or text[0] not in ("`", "~"):
        return None
    ch = text[0]
    run = 0
    while run < len(text) and text[run] == ch:
        run += 1
    if run < 3:
        return None
    rest = text[run:]
    if ch == "`" and "`" in rest:
        return None
    return ch, run


def _is_closing_fence(text: str, fence_char: str, fence_len: int) -> bool:
    if not text.startswith(fence_char * fence_len):
        return False
    run = 0
    while run < len(text) and text[run] == fence_char:
        run += 1
    return text[run:].strip(" \t") == ""


def _html_block_start(text: str) -> tuple[str, bool] | None:
    """Detect CommonMark HTML block types 1-5.

    Returns ``(end_kind, closed_on_same_line)`` or ``None``.
    """
    if _HTML_TYPE1_OPEN_RE.match(text):
        return "type1", bool(_HTML_TYPE1_CLOSE_RE.search(text))
    if text.startswith("<!--"):
        return "-->", "-->" in text
    if text.startswith("<?"):
        return "?>", "?>" in text
    if len(text) >= 3 and text.startswith("<!") and text[2].isascii() and text[2].isalpha():
        return ">", ">" in text
    if text.startswith("<![CDATA["):
        return "]]>", "]]>" in text
    return None


def _html_block_ends(text: str, end_kind: str) -> bool:
    if end_kind == "type1":
        return bool(_HTML_TYPE1_CLOSE_RE.search(text))
    return end_kind in text


def _top_level_excluded_lines(raw_lines: list[str]) -> set[int]:
    """Identify lines inside fenced code blocks or HTML blocks (CommonMark types 1-5).

    Tracks two block kinds without container, indented-code, setext, reference-definition,
    lazy-continuation, or paragraph-interruption state:
    1. Top-level fence / HTML block (types 1-5): opened with 0-3 leading spaces and no prefix;
       closed by a matching 0-3 space closing fence (or HTML end condition) or end of body.
       Column-0 lines inside a top-level block are excluded.
    2. Nested fence / HTML block (types 1-5): opened after stripping leading whitespace and any
       run of ``>`` and list markers (``-``, ``+``, ``*``, ``1.``, ``1)``), when not a top-level
       opener (e.g. ``- ~~~``, ``2. ~~~markdown``, ``> ```py``, or 4+ space indented fences).
       Closed by a matching closer after stripping leading whitespace and ``>`` markers, or by
       the first non-blank column-0 line not starting with ``>`` (which is NOT excluded and is
       processed normally).

    Known accepted limitations:
    - A fence line indented 1-3 spaces without a prefix that CommonMark would assign to a list
      item is treated as a top-level fence.
    - List/quote nested fences and HTML blocks end at the first column-0 line not starting with
      ``>``.
    """
    excluded: set[int] = set()
    fence: tuple[str, int, bool] | None = None  # (char, length, is_top_level)
    html_block: tuple[str, bool] | None = None  # (end_kind, is_top_level)

    for idx, line in enumerate(raw_lines):
        if fence is not None:
            f_char, f_len, is_top = fence
            if is_top:
                excluded.add(idx)
                top_rest = _leading_spaces_0_to_3(line)
                if top_rest is not None and _is_closing_fence(top_rest, f_char, f_len):
                    fence = None
                continue
            if _is_col0_non_quote(line):
                fence = None
            else:
                excluded.add(idx)
                if _is_closing_fence(_strip_quote_prefix(line), f_char, f_len):
                    fence = None
                continue

        if html_block is not None:
            end_kind, is_top = html_block
            if is_top:
                excluded.add(idx)
                if _html_block_ends(line, end_kind):
                    html_block = None
                continue
            if _is_col0_non_quote(line):
                html_block = None
            else:
                excluded.add(idx)
                if _html_block_ends(line, end_kind):
                    html_block = None
                continue

        if line.rstrip(" \t") == TREE_MARKER:
            continue

        top_rest = _leading_spaces_0_to_3(line)
        if top_rest is not None:
            opened_top = _parse_opening_fence(top_rest)
            if opened_top is not None:
                fence = (opened_top[0], opened_top[1], True)
                excluded.add(idx)
                continue

        nested_rest = _strip_nested_prefixes(line)
        opened_nested = _parse_opening_fence(nested_rest)
        if opened_nested is not None:
            fence = (opened_nested[0], opened_nested[1], False)
            excluded.add(idx)
            continue

        if top_rest is not None:
            html_top = _html_block_start(top_rest)
            if html_top is not None:
                end_kind, closed_same_line = html_top
                excluded.add(idx)
                if not closed_same_line:
                    html_block = (end_kind, True)
                continue

        html_nested = _html_block_start(nested_rest)
        if html_nested is not None:
            end_kind, closed_same_line = html_nested
            excluded.add(idx)
            if not closed_same_line:
                html_block = (end_kind, False)
            continue

    return excluded


def _mask_inline_code_line(line: str) -> str:
    """Mask CommonMark inline backtick code spans within a single line."""
    if "`" not in line:
        return line
    chars = list(line)
    length = len(chars)
    pos = 0
    while pos < length:
        if chars[pos] != "`":
            pos += 1
            continue
        if _is_escaped(line, pos):
            pos += 1
            continue
        run_end = pos
        while run_end < length and chars[run_end] == "`":
            run_end += 1
        tick_len = run_end - pos
        search = run_end
        close_start = -1
        while search < length:
            if chars[search] != "`":
                search += 1
                continue
            c_end = search
            while c_end < length and chars[c_end] == "`":
                c_end += 1
            if c_end - search == tick_len:
                close_start = search
                break
            search = c_end
        if close_start == -1:
            pos = run_end
            continue
        for i in range(pos, close_start + tick_len):
            chars[i] = " "
        pos = close_start + tick_len
    return "".join(chars)


def parse_domain_tree(
    page: PageRecord,
    schema: DomainSchema,
    entity_type: str,
) -> TreeParseResult:
    """Parse a page's top-level fault-tree table once into bounded ``TreeRow`` records."""
    tree_cfg = schema.trees.get(entity_type)
    if tree_cfg is None:
        return TreeParseResult(has_marker=False, tree=None, error=None)

    raw_lines = page.body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    excluded_lines = _top_level_excluded_lines(raw_lines)

    # 1. Marker: exact `<!-- octopus:tree -->` at column 0 (trailing spaces/tabs allowed),
    #    first body line or directly preceded by a blank line, outside top-level fences / HTML 1-5.
    marker_idx: int | None = None
    for idx, raw_ln in enumerate(raw_lines):
        if idx in excluded_lines:
            continue
        if raw_ln.rstrip(" \t") != TREE_MARKER:
            continue
        if idx == 0 or raw_lines[idx - 1].strip(" \t") == "":
            marker_idx = idx
            break
    if marker_idx is None:
        return TreeParseResult(has_marker=False, tree=None, error=None)

    # 2. Table: zero or more blank lines after marker, then consecutive header, separator, and
    #    data rows, every line starting with `|` at column 0.
    cur = marker_idx + 1
    while cur < len(raw_lines) and raw_lines[cur].strip(" \t") == "":
        cur += 1
    if cur >= len(raw_lines) or not raw_lines[cur].startswith("|"):
        return TreeParseResult(
            has_marker=True,
            tree=None,
            error="tree table must directly follow the marker",
        )

    header_idx = cur
    header_ln = raw_lines[header_idx]
    header_cells = _split_table_row(header_ln, _mask_inline_code_line(header_ln))
    if not header_cells:
        return TreeParseResult(
            has_marker=True,
            tree=None,
            error="tree table must directly follow the marker",
        )

    if header_idx + 1 >= len(raw_lines) or not raw_lines[header_idx + 1].startswith("|"):
        return TreeParseResult(
            has_marker=True,
            tree=None,
            error="tree table separator row must directly follow the header at column 0",
        )
    sep_ln = raw_lines[header_idx + 1]
    sep_cells = _split_table_row(sep_ln, _mask_inline_code_line(sep_ln))
    if not sep_cells or not _is_separator_row(sep_cells) or len(sep_cells) != len(header_cells):
        return TreeParseResult(
            has_marker=True,
            tree=None,
            error="tree table has invalid separator row",
        )

    num_cols = len(header_cells)
    if num_cols > MAX_TREE_COLUMNS:
        return TreeParseResult(
            has_marker=True,
            tree=None,
            error=f"tree table exceeds maximum of {MAX_TREE_COLUMNS} columns",
        )
    for cell in header_cells:
        if len(cell) > MAX_TREE_CELL_CHARS:
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree header cell exceeds {MAX_TREE_CELL_CHARS} characters",
            )
    for cell in sep_cells:
        if len(cell) > MAX_TREE_CELL_CHARS:
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree separator cell exceeds {MAX_TREE_CELL_CHARS} characters",
            )

    norm_headers = [_norm_text(h) for h in header_cells]
    col_cfg = tree_cfg.columns

    def _find_unique_col(declared_name: str, role_label: str) -> tuple[int | None, str | None]:
        target = _norm_text(declared_name)
        matches = [i for i, nh in enumerate(norm_headers) if nh == target]
        if len(matches) == 0:
            return None, f"tree table missing required {role_label} column"
        if len(matches) > 1:
            return None, f"tree table has duplicate {role_label} column"
        return matches[0], None

    id_idx, err = _find_unique_col(col_cfg.id, "id")
    if err is not None:
        return TreeParseResult(has_marker=True, tree=None, error=err)
    assert id_idx is not None

    level_indices: list[int] = []
    for lv_pos, lv_name in enumerate(col_cfg.levels):
        lv_idx, err = _find_unique_col(lv_name, f"level[{lv_pos}]")
        if err is not None:
            return TreeParseResult(has_marker=True, tree=None, error=err)
        assert lv_idx is not None
        level_indices.append(lv_idx)

    std_idx, err = _find_unique_col(col_cfg.standard, "standard")
    if err is not None:
        return TreeParseResult(has_marker=True, tree=None, error=err)
    assert std_idx is not None

    cond_idx, err = _find_unique_col(col_cfg.condition, "condition")
    if err is not None:
        return TreeParseResult(has_marker=True, tree=None, error=err)
    assert cond_idx is not None

    scope_idx, err = _find_unique_col(col_cfg.scope, "scope")
    if err is not None:
        return TreeParseResult(has_marker=True, tree=None, error=err)
    assert scope_idx is not None

    # 3. Data rows: end at first blank line or EOF; any non-blank line not starting with `|` at
    #    column 0 fails loud with DOMAIN_TREE_PARSE_ERROR.
    rows: list[TreeRow] = []
    seen_ids: dict[str, int] = {}
    for row_line_idx in range(header_idx + 2, len(raw_lines)):
        raw_ln = raw_lines[row_line_idx]
        if raw_ln.strip(" \t") == "":
            break
        if not raw_ln.startswith("|"):
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree table row {len(rows) + 1} must begin with '|' at column 0",
            )
        m_ln = _mask_inline_code_line(raw_ln)
        cells = _split_table_row(raw_ln, m_ln)
        if cells is None:
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree table row {len(rows) + 1} is not a valid table row",
            )
        if len(rows) >= MAX_TREE_ROWS:
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree table exceeds maximum of {MAX_TREE_ROWS} data rows",
            )
        row_num = len(rows) + 1
        if len(cells) != num_cols:
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree row {row_num} has {len(cells)} columns (expected {num_cols})",
            )
        for cell in cells:
            if len(cell) > MAX_TREE_CELL_CHARS:
                return TreeParseResult(
                    has_marker=True,
                    tree=None,
                    error=f"tree row {row_num} cell exceeds {MAX_TREE_CELL_CHARS} characters",
                )

        row_id = cells[id_idx]
        if not row_id or _has_control_chars(row_id):
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree row {row_num} has blank or invalid row id",
            )
        if row_id in seen_ids:
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree row {row_num} duplicates row id from row {seen_ids[row_id]}",
            )
        seen_ids[row_id] = row_num

        level_vals = [cells[i] for i in level_indices]
        if not level_vals[0] or not _norm_text(level_vals[0]):
            return TreeParseResult(
                has_marker=True,
                tree=None,
                error=f"tree row {len(rows) + 1} has blank first cause level",
            )
        saw_empty = False
        causes_list: list[str] = []
        norm_causes_list: list[str] = []
        for lv_val in level_vals:
            if not lv_val:
                saw_empty = True
            else:
                if saw_empty:
                    return TreeParseResult(
                        has_marker=True,
                        tree=None,
                        error=f"tree row {len(rows) + 1} has interior gap in cause levels",
                    )
                norm_lv = _norm_text(lv_val)
                if not norm_lv:
                    return TreeParseResult(
                        has_marker=True,
                        tree=None,
                        error=f"tree row {len(rows) + 1} has invalid cause level",
                    )
                causes_list.append(lv_val)
                norm_causes_list.append(norm_lv)

        standard = cells[std_idx]
        condition = cells[cond_idx]
        norm_condition = _norm_text(condition)
        scope_raw = cells[scope_idx]
        if not scope_raw:
            canon_scope: str | None = None
        else:
            mapped = canonical_scope(scope_raw, schema)
            canon_scope = mapped if mapped else None

        rows.append(
            TreeRow(
                row_id=row_id,
                causes=tuple(causes_list),
                norm_causes=tuple(norm_causes_list),
                standard=standard,
                condition=condition,
                norm_condition=norm_condition,
                scope=scope_raw,
                canonical_scope=canon_scope,
            )
        )

    if not rows:
        return TreeParseResult(
            has_marker=True,
            tree=None,
            error="tree table must contain at least one data row",
        )

    return TreeParseResult(
        has_marker=True,
        tree=ParsedDomainTree(
            path=page.path,
            entity_type=entity_type,
            columns=tuple(header_cells),
            rows=tuple(rows),
        ),
        error=None,
    )


def _group_has_standard_conflict(group_rows: list[TreeRow]) -> bool:
    """Linear check for overlapping canonical scopes with differing trimmed standards."""
    if len(group_rows) < 2:
        return False
    universal_stds: set[str] = set()
    all_stds: set[str] = set()
    by_scope: dict[str, set[str]] = defaultdict(set)
    for row in group_rows:
        all_stds.add(row.standard)
        if row.canonical_scope is None:
            universal_stds.add(row.standard)
        else:
            by_scope[row.canonical_scope].add(row.standard)
    if universal_stds and len(all_stds) >= 2:
        return True
    return any(len(stds) >= 2 for stds in by_scope.values())


def lint_domain_trees(index: DomainIndex) -> list[LintFinding]:
    """Emit B1 tree lint findings across all configured tree pages in ``index``."""
    if not index.schema.trees:
        return []

    findings: list[LintFinding] = []
    for path in sorted(index.entries):
        entry = index.entries[path]
        if entry.entity_type is None or entry.entity_type not in index.schema.trees:
            continue
        parsed = parse_domain_tree(entry.page, index.schema, entry.entity_type)
        if not parsed.has_marker:
            continue
        if parsed.error is not None or parsed.tree is None:
            findings.append(
                LintFinding(
                    code="DOMAIN_TREE_PARSE_ERROR",
                    path=path,
                    message=parsed.error or "malformed fault-tree table",
                    severity="error",
                )
            )
            continue

        tree = parsed.tree
        tree_cfg = index.schema.trees[entry.entity_type]

        # 1. DOMAIN_TREE_EMPTY_STANDARD (warning, once per tree when ratio strictly exceeded; exact integer ratio).
        empty_count = sum(1 for row in tree.rows if not row.standard)
        total_rows = len(tree.rows)
        ratio_num, ratio_den = tree_cfg.max_empty_standard_ratio.as_integer_ratio()
        if empty_count * ratio_den > ratio_num * total_rows:
            findings.append(
                LintFinding(
                    code="DOMAIN_TREE_EMPTY_STANDARD",
                    path=path,
                    message=(
                        f"empty standard ratio {empty_count}/{total_rows} exceeds "
                        f"configured limit {tree_cfg.max_empty_standard_ratio}"
                    ),
                    severity="warning",
                )
            )

        # 2. DOMAIN_TREE_STANDARD_CONFLICT (warning, grouped linearly, capped at 50 per tree).
        groups: dict[tuple[tuple[str, ...], str], list[TreeRow]] = defaultdict(list)
        for row in tree.rows:
            groups[(row.norm_causes, row.norm_condition)].append(row)

        conflicting_keys = [
            key
            for key in sorted(groups)
            if _group_has_standard_conflict(groups[key])
        ]
        total_conflicts = len(conflicting_keys)
        if total_conflicts > 0:
            reported = conflicting_keys[:MAX_TREE_CONFLICT_FINDINGS_PER_TREE]
            omitted = total_conflicts - len(reported)
            suffix = f" ({omitted} more omitted)" if omitted > 0 else ""
            for norm_causes, norm_cond in reported:
                grp = groups[(norm_causes, norm_cond)]
                cause_label = " > ".join(grp[0].causes)
                cond_part = f" condition='{norm_cond}'" if norm_cond else ""
                findings.append(
                    LintFinding(
                        code="DOMAIN_TREE_STANDARD_CONFLICT",
                        path=path,
                        message=(
                            f"conflicting standards for cause='{cause_label}'{cond_part} "
                            f"across overlapping scopes{suffix}"
                        ),
                        severity="warning",
                    )
                )

    return findings
