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


def _indent_width(line: str) -> int:
    """Compute CommonMark leading indentation width (tabs expand to 4-column stops)."""
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4 - (width % 4)
        else:
            break
    return width


def _consume_whitespace_cols(
    line: str,
    pos: int,
    col: int,
    rem: int,
    limit: int | None = None,
) -> tuple[int, int, int, int]:
    """Consume up to ``limit`` visual columns of spaces/tabs (4-column tab stops)."""
    consumed = 0
    length = len(line)
    while limit is None or consumed < limit:
        if rem > 0:
            take = rem if limit is None else min(rem, limit - consumed)
            rem -= take
            col += take
            consumed += take
            continue
        if pos >= length:
            break
        ch = line[pos]
        if ch == " ":
            pos += 1
            col += 1
            consumed += 1
        elif ch == "\t":
            tab_w = 4 - (col % 4)
            pos += 1
            if limit is None or consumed + tab_w <= limit:
                col += tab_w
                consumed += tab_w
            else:
                take = limit - consumed
                col += take
                consumed += take
                rem = tab_w - take
        else:
            break
    return consumed, pos, col, rem


def _is_thematic_break(text: str) -> bool:
    stripped = text.strip(" \t")
    if len(stripped) < 3 or stripped[0] not in ("-", "*", "_"):
        return False
    marker = stripped[0]
    count = 0
    for ch in stripped:
        if ch == marker:
            count += 1
        elif ch not in (" ", "\t"):
            return False
    return count >= 3


def _parse_list_marker(
    line: str,
    pos: int,
    col: int,
    lead: int,
    *,
    in_paragraph: bool,
) -> tuple[int, int, int, int] | None:
    """Parse a CommonMark bullet or ordered list marker at ``line[pos:]``.

    Returns ``(required_indent, next_pos, next_col, next_rem)`` or ``None``.
    """
    length = len(line)
    if pos >= length:
        return None
    ch = line[pos]
    ordered_num: int | None = None
    if ch in ("-", "*", "+"):
        marker_width = 1
        after_pos = pos + 1
    elif ch.isascii() and ch.isdigit():
        d_end = pos
        while d_end < length and line[d_end].isascii() and line[d_end].isdigit():
            d_end += 1
        digits_len = d_end - pos
        if not (1 <= digits_len <= 9) or d_end >= length or line[d_end] not in (".", ")"):
            return None
        ordered_num = int(line[pos:d_end])
        marker_width = digits_len + 1
        after_pos = d_end + 1
    else:
        return None

    if after_pos < length and line[after_pos] not in (" ", "\t"):
        return None

    after_col = col + marker_width
    after_spaces, content_pos, content_col, content_rem = _consume_whitespace_cols(
        line, after_pos, after_col, 0
    )
    if content_pos >= length:
        if in_paragraph:
            return None
        return lead + marker_width + 1, content_pos, content_col, content_rem

    if ordered_num is not None and in_paragraph and ordered_num != 1:
        return None

    if after_spaces >= 5:
        _, next_pos, next_col, next_rem = _consume_whitespace_cols(
            line, after_pos, after_col, 0, limit=1
        )
        return lead + marker_width + 1, next_pos, next_col, next_rem

    return lead + marker_width + after_spaces, content_pos, content_col, content_rem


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


def _is_non_paragraph_block_start(text: str) -> bool:
    if text.startswith("<!--") or _is_thematic_break(text):
        return True
    if text.startswith("#"):
        hashes = 0
        while hashes < len(text) and text[hashes] == "#":
            hashes += 1
        if 1 <= hashes <= 6 and (hashes == len(text) or text[hashes] in (" ", "\t")):
            return True
    return False


def _excluded_code_lines(raw_lines: list[str]) -> set[int]:
    """Identify line indices inside CommonMark fenced (container-aware) or indented code blocks.

    Tracks nested blockquote and bullet/ordered list containers so fenced code blocks
    opened on list-item lines (e.g. ``- ~~~markdown``, ``1. ~~~markdown``, ``- `````)
    or inside list continuations are excluded without altering Phase 1's ``links.py``.
    """
    code_lines: set[int] = set()
    containers: list[tuple[str, int]] = []
    fence: tuple[str, int, int] | None = None  # (char, length, container_depth)
    in_indented_code = False
    in_paragraph = False

    for idx, line in enumerate(raw_lines):
        pos = 0
        col = 0
        rem = 0
        matched_depth = 0

        # Step 1: match active containers from outermost to innermost.
        for kind, req_indent in containers:
            if kind == "quote":
                lead, p1, c1, _ = _consume_whitespace_cols(line, pos, col, rem)
                if lead <= 3 and p1 < len(line) and line[p1] == ">":
                    pos = p1 + 1
                    col = c1 + 1
                    rem = 0
                    _, pos, col, rem = _consume_whitespace_cols(line, pos, col, rem, limit=1)
                    matched_depth += 1
                    continue
                break

            # kind == "list"
            if line[pos:].strip(" \t") == "":
                # Blank lines do not terminate a list item.
                matched_depth += 1
                continue
            consumed, p1, c1, r1 = _consume_whitespace_cols(
                line, pos, col, rem, limit=req_indent
            )
            if consumed >= req_indent:
                pos, col, rem = p1, c1, r1
                matched_depth += 1
                continue
            break

        is_blank = line[pos:].strip(" \t") == ""

        # Step 2: if inside a fenced code block, check whether its container survived.
        if fence is not None:
            f_char, f_len, f_depth = fence
            if matched_depth >= f_depth:
                code_lines.add(idx)
                if not is_blank:
                    lead, p1, _, _ = _consume_whitespace_cols(line, pos, col, rem)
                    if lead <= 3 and _is_closing_fence(line[p1:], f_char, f_len):
                        fence = None
                continue
            # An enclosing container closed, terminating the fenced block.
            containers = containers[:matched_depth]
            fence = None
            in_paragraph = False
            in_indented_code = False

        if is_blank:
            if matched_depth < len(containers):
                containers = containers[:matched_depth]
                in_indented_code = False
            in_paragraph = False
            continue

        if matched_depth < len(containers):
            containers = containers[:matched_depth]
            in_paragraph = False
            in_indented_code = False

        # Step 3: open any new blockquote or list-item containers on this line.
        while True:
            lead, p1, c1, r1 = _consume_whitespace_cols(line, pos, col, rem)
            if p1 >= len(line):
                pos, col, rem = p1, c1, r1
                break
            if lead >= 4:
                break
            if line[p1] == ">":
                containers.append(("quote", 0))
                in_paragraph = False
                in_indented_code = False
                pos = p1 + 1
                col = c1 + 1
                rem = 0
                _, pos, col, rem = _consume_whitespace_cols(line, pos, col, rem, limit=1)
                continue
            if _is_thematic_break(line[p1:]):
                break
            list_match = _parse_list_marker(line, p1, c1, lead, in_paragraph=in_paragraph)
            if list_match is not None:
                req_indent, pos, col, rem = list_match
                containers.append(("list", req_indent))
                in_paragraph = False
                in_indented_code = False
                continue
            break

        # Step 4: classify leaf block content inside the active container.
        lead, p1, _, _ = _consume_whitespace_cols(line, pos, col, rem)
        if p1 >= len(line):
            in_paragraph = False
            in_indented_code = False
            continue
        if lead >= 4:
            if in_indented_code or not in_paragraph:
                in_indented_code = True
                code_lines.add(idx)
            continue

        opened = _parse_opening_fence(line[p1:])
        if opened is not None:
            f_char, f_len = opened
            fence = (f_char, f_len, len(containers))
            code_lines.add(idx)
            in_indented_code = False
            in_paragraph = False
            continue

        in_indented_code = False
        in_paragraph = not _is_non_paragraph_block_start(line[p1:])

    return code_lines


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
    """Parse a page's configured fault-tree table once into bounded ``TreeRow`` records."""
    tree_cfg = schema.trees.get(entity_type)
    if tree_cfg is None:
        return TreeParseResult(has_marker=False, tree=None, error=None)

    body = page.body
    raw_lines = [ln.rstrip("\r") for ln in body.split("\n")]
    code_lines = _excluded_code_lines(raw_lines)
    masked_lines = [
        "" if idx in code_lines else _mask_inline_code_line(ln)
        for idx, ln in enumerate(raw_lines)
    ]

    marker_idx: int | None = None
    for idx, (raw_ln, m_ln) in enumerate(zip(raw_lines, masked_lines)):
        if idx in code_lines or _indent_width(raw_ln) >= 4:
            continue
        if m_ln.strip() == TREE_MARKER and raw_ln.strip() == TREE_MARKER:
            marker_idx = idx
            break
    if marker_idx is None:
        return TreeParseResult(has_marker=False, tree=None, error=None)

    # Locate the first header + separator pipe table outside fenced/indented/inline code after the marker.
    header_idx: int | None = None
    header_cells: list[str] = []
    sep_cells: list[str] = []
    for idx in range(marker_idx + 1, len(raw_lines) - 1):
        if (
            idx in code_lines
            or (idx + 1) in code_lines
            or _indent_width(raw_lines[idx]) >= 4
            or _indent_width(raw_lines[idx + 1]) >= 4
        ):
            continue
        if not masked_lines[idx].strip() or not masked_lines[idx + 1].strip():
            continue
        cand_header = _split_table_row(raw_lines[idx], masked_lines[idx])
        if not cand_header:
            continue
        cand_sep = _split_table_row(raw_lines[idx + 1], masked_lines[idx + 1])
        if cand_sep and _is_separator_row(cand_sep) and len(cand_sep) == len(cand_header):
            header_idx = idx
            header_cells = cand_header
            sep_cells = cand_sep
            break

    if header_idx is None:
        return TreeParseResult(
            has_marker=True,
            tree=None,
            error="no valid markdown table found after <!-- octopus:tree --> marker",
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

    rows: list[TreeRow] = []
    seen_ids: dict[str, int] = {}
    for row_line_idx in range(header_idx + 2, len(raw_lines)):
        raw_ln = raw_lines[row_line_idx]
        m_ln = masked_lines[row_line_idx]
        if row_line_idx in code_lines or _indent_width(raw_ln) >= 4:
            break
        if not raw_ln.strip() or not m_ln.strip():
            break
        cells = _split_table_row(raw_ln, m_ln)
        if cells is None:
            break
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
