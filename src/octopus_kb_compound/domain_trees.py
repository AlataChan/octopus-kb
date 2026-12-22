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
from octopus_kb_compound.links import mask_markdown_code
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


def _indented_code_lines(raw_lines: list[str], masked_lines: list[str]) -> set[int]:
    """Identify line indices belonging to CommonMark 4-space/tab indented code blocks."""
    code_lines: set[int] = set()
    in_indented_code = False
    in_paragraph = False
    for idx, (raw_ln, m_ln) in enumerate(zip(raw_lines, masked_lines)):
        raw_stripped = raw_ln.strip()
        if not raw_stripped:
            in_paragraph = False
            continue
        if not m_ln.strip():
            in_indented_code = False
            in_paragraph = False
            continue
        width = _indent_width(raw_ln)
        if width >= 4:
            if in_indented_code or not in_paragraph:
                in_indented_code = True
                code_lines.add(idx)
            continue
        in_indented_code = False
        if raw_stripped.startswith(("#", ">", "<!--", "---", "***", "___")):
            in_paragraph = False
        else:
            in_paragraph = True
    return code_lines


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
    masked = mask_markdown_code(body)
    raw_lines = [ln.rstrip("\r") for ln in body.split("\n")]
    masked_lines = [ln.rstrip("\r") for ln in masked.split("\n")]
    indented_code = _indented_code_lines(raw_lines, masked_lines)

    marker_idx: int | None = None
    for idx, (raw_ln, m_ln) in enumerate(zip(raw_lines, masked_lines)):
        if idx in indented_code or _indent_width(raw_ln) >= 4:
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
            idx in indented_code
            or (idx + 1) in indented_code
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
        if row_line_idx in indented_code or _indent_width(raw_ln) >= 4:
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
