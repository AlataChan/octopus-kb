"""Deterministic domain-graph queries built live from the vault via ``domain_index``."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any
import unicodedata

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.domain_index import (
    DomainIndex,
    DomainIndexLimitError,
    DomainPageEntry,
    DomainSchema,
    TypedEdge,
    _has_control_chars,
    _is_utf8_encodable,
    _norm_text,
    build_domain_index,
    canonical_scope,
    load_domain_schema,
)
from octopus_kb_compound.profile import load_vault_profile
from octopus_kb_compound.resolver import resolve_vault

MAX_INDEX_PARTICIPATING_PAGES = 20_000
MAX_INDEX_RAW_RELATIONS = 200_000
MAX_QUERY_CANDIDATE_PAGES = 5_000
MAX_QUERY_EXAMINED_EDGES = 20_000
MAX_TREE_ROWS_EXAMINED = 2_000
MAX_DETAIL_ITEMS = 200
MAX_JSON_BYTES = 256 * 1024
MAX_QUERY_ERROR_CHARS = 240
MIN_TRAVERSE_HOPS = 1
MAX_TRAVERSE_HOPS = 5
VALID_TRAVERSE_DIRECTIONS = frozenset({"out", "in", "both"})

_EXCLUSION_REASONS = ("scope_invalid", "scope_mismatch", "variant_mismatch")
_UNENCODABLE_PLACEHOLDER = "<unencodable>"


class GraphQueryError(ValueError):
    """Raised on invalid query input, missing schema, index/execution limits, or budget failure."""


@dataclass(frozen=True, slots=True)
class GraphQueryResult:
    exit_code: int
    payload: dict[str, Any]


def _query_error(code: str, detail: str) -> GraphQueryError:
    cleaned = "".join(
        ch
        if not (ch in ("\n", "\r", "\t") or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"))
        else " "
        for ch in f"graph_query_{code}: {detail}"
    )
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > MAX_QUERY_ERROR_CHARS:
        collapsed = collapsed[: MAX_QUERY_ERROR_CHARS - 3].rstrip() + "..."
    return GraphQueryError(collapsed)


def _safe_utf8_text(value: str) -> str:
    return value if _is_utf8_encodable(value) else _UNENCODABLE_PLACEHOLDER


def _safe_utf8_title(title: str, path: str) -> str:
    """Return ``title`` if UTF-8 encodable, else fall back to the page ``path`` (or placeholder)."""
    if _is_utf8_encodable(title):
        return title
    return _safe_utf8_text(path)


def _compact_json_bytes(obj: Any) -> int:
    try:
        return len(
            json.dumps(
                obj,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
    except UnicodeEncodeError as exc:
        raise _query_error(
            "encoding_error",
            "query output contains characters that cannot be encoded as UTF-8",
        ) from exc


def _apply_shared_budget(
    payload: dict[str, Any],
    collections: list[tuple[dict[str, Any], list[Any]]],
    *,
    max_items: int = MAX_DETAIL_ITEMS,
    max_bytes: int = MAX_JSON_BYTES,
) -> dict[str, Any]:
    """Populate detail collections under one shared item and UTF-8 JSON byte budget."""
    for target, full_items in collections:
        target["items"] = []
        target["total"] = len(full_items)
        target["truncated"] = len(full_items) > 0

    current_bytes = _compact_json_bytes(payload)
    if current_bytes > max_bytes:
        raise _query_error(
            "output_budget_exceeded",
            f"mandatory response aggregates exceed {max_bytes} byte limit",
        )

    items_used = 0
    budget_hit = False
    for target, full_items in collections:
        if budget_hit:
            break
        total = len(full_items)
        if total == 0:
            target["truncated"] = False
            continue
        for idx, item in enumerate(full_items):
            if items_used >= max_items:
                budget_hit = True
                break
            item_bytes = _compact_json_bytes(item)
            comma_bytes = 1 if idx > 0 else 0
            is_last = idx + 1 == total
            # Flipping "truncated":true (4 bytes) -> "truncated":false (5 bytes) adds 1 byte.
            flip_bytes = 1 if is_last else 0
            projected = current_bytes + item_bytes + comma_bytes + flip_bytes
            if projected > max_bytes:
                budget_hit = True
                break
            target["items"].append(item)
            items_used += 1
            current_bytes = projected
            if is_last:
                target["truncated"] = False

    # Defensive exact check on the serialized payload.
    while _compact_json_bytes(payload) > max_bytes:
        popped = False
        for target, _ in reversed(collections):
            if target["items"]:
                target["items"].pop()
                target["truncated"] = True
                popped = True
                break
        if not popped:
            raise _query_error(
                "output_budget_exceeded",
                f"mandatory response aggregates exceed {max_bytes} byte limit",
            )
    return payload


def load_query_index(
    vault: str | Path,
    *,
    max_participating_pages: int = MAX_INDEX_PARTICIPATING_PAGES,
    max_raw_relations: int = MAX_INDEX_RAW_RELATIONS,
) -> DomainIndex:
    """Load the vault's domain schema and build a live, bounded ``DomainIndex``."""
    root = resolve_vault(vault)
    schema = load_domain_schema(root)
    if schema is None:
        raise _query_error(
            "schema_missing",
            "graph queries require .octopus-kb/domain-schema.yaml",
        )
    store = ObsidianStore(root, load_vault_profile(root))
    pages = store.list_page_records()
    try:
        return build_domain_index(
            pages,
            schema,
            max_participating_pages=max_participating_pages,
            max_raw_relations=max_raw_relations,
        )
    except DomainIndexLimitError as exc:
        raise _query_error("index_limit_exceeded", str(exc)) from exc


def _validate_non_blank_input(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or _has_control_chars(value)
        or not _is_utf8_encodable(value)
    ):
        raise _query_error(
            "invalid_input",
            f"{label} must be a non-blank UTF-8 string without control characters",
        )
    return value


def _fold_exact(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _string_aliases(entry: DomainPageEntry) -> list[str]:
    raw_aliases = entry.page.frontmatter.get("aliases")
    if not isinstance(raw_aliases, list):
        return []
    return [item for item in raw_aliases if isinstance(item, str)]


def _match_candidates(
    query: str,
    index: DomainIndex,
    *,
    max_candidates: int = MAX_QUERY_CANDIDATE_PAGES,
) -> tuple[str, list[DomainPageEntry]]:
    """Return ``(kind, ordered_entries)`` where ``kind`` is ``'duplicate_entity_id'`` or ``'ok'``."""
    dup_paths = index.id_table.get(query)
    if dup_paths is not None and len(dup_paths) > 1:
        if len(dup_paths) > max_candidates:
            raise _query_error(
                "candidate_limit_exceeded",
                f"distinct candidate pages exceed limit of {max_candidates}",
            )
        return "duplicate_entity_id", [index.entries[p] for p in sorted(dup_paths)]

    q_fold = _fold_exact(query)
    matched: dict[str, DomainPageEntry] = {}
    for path, entry in index.entries.items():
        if not entry.identity_valid:
            continue
        is_match = False
        if entry.entity_id == query:
            is_match = True
        elif _is_utf8_encodable(entry.page.title) and _fold_exact(entry.page.title) == q_fold:
            is_match = True
        else:
            for alias in _string_aliases(entry):
                if _is_utf8_encodable(alias) and _fold_exact(alias) == q_fold:
                    is_match = True
                    break
        if is_match:
            matched[path] = entry
            if len(matched) > max_candidates:
                raise _query_error(
                    "candidate_limit_exceeded",
                    f"distinct candidate pages exceed limit of {max_candidates}",
                )
    return "ok", [matched[p] for p in sorted(matched)]


def _filter_reason(
    entry: DomainPageEntry,
    schema: DomainSchema,
    q_canon_scope: str | None,
    q_norm_variant: str | None,
) -> str | None:
    """Return exclusion reason per precedence: scope_invalid > scope_mismatch > variant_mismatch."""
    if q_canon_scope is not None:
        if entry.scope_state == "invalid":
            return "scope_invalid"
        if entry.scope_state == "valid":
            page_scopes = {canonical_scope(sc, schema) for sc in entry.applies_to}
            if q_canon_scope not in page_scopes:
                return "scope_mismatch"
    if q_norm_variant is not None:
        if (
            entry.variant_invalid
            or entry.variant is None
            or _norm_text(entry.variant) != q_norm_variant
        ):
            return "variant_mismatch"
    return None


def _candidate_summary(entry: DomainPageEntry, *, fallback_entity_id: str | None = None) -> dict[str, Any]:
    raw_eid = entry.entity_id if entry.entity_id is not None else (fallback_entity_id or "")
    return {
        "path": _safe_utf8_text(entry.path),
        "entity_id": _safe_utf8_text(raw_eid),
        "entity_type": _safe_utf8_text(entry.entity_type) if entry.entity_type is not None else None,
        "title": _safe_utf8_title(entry.page.title, entry.path),
    }


def _outgoing_edges_for(source_path: str, index: DomainIndex) -> list[TypedEdge]:
    # index.typed_edges is already deduplicated and sorted by TypedEdge.dedupe_key().
    return [edge for edge in index.typed_edges if edge.source_path == source_path]


def resolve_entity(
    vault: str | Path,
    query: str,
    *,
    scope: str | None = None,
    variant: str | None = None,
    index: DomainIndex | None = None,
    max_candidate_pages: int = MAX_QUERY_CANDIDATE_PAGES,
    max_examined_edges: int = MAX_QUERY_EXAMINED_EDGES,
    max_detail_items: int = MAX_DETAIL_ITEMS,
    max_json_bytes: int = MAX_JSON_BYTES,
) -> GraphQueryResult:
    """C1 ``graph resolve``: resolve an entity with optional scope/variant filters and 1-hop expansion."""
    _validate_non_blank_input(query, "query")
    if scope is not None:
        _validate_non_blank_input(scope, "scope")
    if variant is not None:
        _validate_non_blank_input(variant, "variant")

    idx = index if index is not None else load_query_index(vault)
    schema = idx.schema

    q_canon_scope: str | None = None
    if scope is not None:
        q_canon_scope = canonical_scope(scope, schema)
        if not q_canon_scope:
            raise _query_error("invalid_input", "scope must not be blank after normalization")

    q_norm_variant: str | None = None
    if variant is not None:
        q_norm_variant = _norm_text(variant)
        if not q_norm_variant:
            raise _query_error("invalid_input", "variant must not be blank after normalization")

    match_kind, candidates = _match_candidates(
        query, idx, max_candidates=max_candidate_pages
    )

    excluded_map: dict[str, str] = {}
    ambiguous_full: list[dict[str, Any]] = []
    expanded_full: list[dict[str, Any]] = []
    matched_obj: dict[str, Any] | None = None
    ambiguous_reason: str | None = None
    status: str
    exit_code: int

    if match_kind == "duplicate_entity_id":
        status = "ambiguous"
        ambiguous_reason = "duplicate_entity_id"
        exit_code = 1
        ambiguous_full = [
            _candidate_summary(entry, fallback_entity_id=query) for entry in candidates
        ]
    else:
        seen_pages: set[str] = {entry.path for entry in candidates}
        survivors: list[DomainPageEntry] = []
        for entry in candidates:
            reason = _filter_reason(entry, schema, q_canon_scope, q_norm_variant)
            if reason is not None:
                excluded_map[entry.path] = reason
            else:
                survivors.append(entry)

        if len(survivors) == 0:
            status = "not_found"
            exit_code = 1
        elif len(survivors) > 1:
            status = "ambiguous"
            ambiguous_reason = "multiple_matches"
            exit_code = 1
            ambiguous_full = [_candidate_summary(entry) for entry in survivors]
        else:
            winner = survivors[0]
            assert winner.entity_id is not None and winner.entity_type is not None
            status = "matched"
            exit_code = 0

            examined_edges = 0
            for edge in _outgoing_edges_for(winner.path, idx):
                examined_edges += 1
                if examined_edges > max_examined_edges:
                    raise _query_error(
                        "edge_limit_exceeded",
                        f"examined candidate edges exceed limit of {max_examined_edges}",
                    )
                rel_spec = schema.relation_types.get(edge.relation_type)
                if rel_spec is None or not rel_spec.expand:
                    continue
                target_entry = idx.entries.get(edge.target_path)
                if target_entry is None or not target_entry.identity_valid:
                    continue
                seen_pages.add(target_entry.path)
                if len(seen_pages) > max_candidate_pages:
                    raise _query_error(
                        "candidate_limit_exceeded",
                        f"distinct candidate pages exceed limit of {max_candidate_pages}",
                    )
                reason = _filter_reason(target_entry, schema, q_canon_scope, q_norm_variant)
                if reason is not None:
                    # Excluded page is counted once by path even when several annotated edges point to it.
                    excluded_map.setdefault(target_entry.path, reason)
                    continue
                assert target_entry.entity_id is not None
                exp_item: dict[str, Any] = {
                    "relation_type": _safe_utf8_text(edge.relation_type),
                    "path": _safe_utf8_text(target_entry.path),
                    "entity_id": _safe_utf8_text(target_entry.entity_id),
                }
                if edge.condition:
                    exp_item["condition"] = _safe_utf8_text(edge.condition)
                if edge.via_cause:
                    exp_item["via_cause"] = _safe_utf8_text(edge.via_cause)
                if edge.note:
                    exp_item["note"] = _safe_utf8_text(edge.note)
                expanded_full.append(exp_item)

            matched_obj = {
                "path": _safe_utf8_text(winner.path),
                "entity_id": _safe_utf8_text(winner.entity_id),
                "entity_type": _safe_utf8_text(winner.entity_type),
                "title": _safe_utf8_title(winner.page.title, winner.path),
                "expanded": {"items": [], "total": 0, "truncated": False},
            }

    excluded_counts = {reason: 0 for reason in _EXCLUSION_REASONS}
    excluded_full: list[dict[str, str]] = []
    for path in sorted(excluded_map):
        reason = excluded_map[path]
        excluded_counts[reason] += 1
        excluded_full.append({"path": _safe_utf8_text(path), "reason": reason})

    ambiguous_coll: dict[str, Any] = {"items": [], "total": 0, "truncated": False}
    excluded_coll: dict[str, Any] = {"items": [], "total": 0, "truncated": False}

    payload: dict[str, Any] = {
        "query": query,
        "scope": scope,
        "canonical_scope": q_canon_scope,
        "variant": variant,
        "status": status,
        "ambiguous_reason": ambiguous_reason,
        "matched": matched_obj,
        "ambiguous": ambiguous_coll,
        "excluded_by_scope": excluded_coll,
        "excluded_counts": excluded_counts,
    }

    budget_order: list[tuple[dict[str, Any], list[Any]]] = []
    if matched_obj is not None:
        budget_order.append((matched_obj["expanded"], expanded_full))
    budget_order.append((ambiguous_coll, ambiguous_full))
    budget_order.append((excluded_coll, excluded_full))

    _apply_shared_budget(
        payload,
        budget_order,
        max_items=max_detail_items,
        max_bytes=max_json_bytes,
    )
    return GraphQueryResult(exit_code=exit_code, payload=payload)


def _count_dfs_back_edges(
    ordered_nodes: list[str],
    discovered_edges: list[TypedEdge],
) -> int:
    """Count DFS back edges in the discovered directed subgraph (iterative, deterministic)."""
    sub_adj: dict[str, list[TypedEdge]] = defaultdict(list)
    for edge in discovered_edges:
        sub_adj[edge.source_path].append(edge)
    for adj in sub_adj.values():
        adj.sort(key=lambda e: e.dedupe_key())

    color: dict[str, int] = {node: 0 for node in ordered_nodes}
    back_edges = 0
    for root in ordered_nodes:
        if color[root] != 0:
            continue
        color[root] = 1
        stack: list[tuple[str, list[TypedEdge], int]] = [(root, sub_adj.get(root, []), 0)]
        while stack:
            u, adj, idx = stack[-1]
            if idx >= len(adj):
                color[u] = 2
                stack.pop()
                continue
            stack[-1] = (u, adj, idx + 1)
            v = adj[idx].target_path
            v_color = color.get(v, 0)
            if v_color == 1:
                back_edges += 1
            elif v_color == 0:
                color[v] = 1
                stack.append((v, sub_adj.get(v, []), 0))
    return back_edges


def traverse_graph(
    vault: str | Path,
    start: str,
    *,
    max_hops: int = 2,
    relation_types: list[str] | None = None,
    direction: str = "out",
    index: DomainIndex | None = None,
    max_visited_pages: int = MAX_QUERY_CANDIDATE_PAGES,
    max_examined_edges: int = MAX_QUERY_EXAMINED_EDGES,
    max_detail_items: int = MAX_DETAIL_ITEMS,
    max_json_bytes: int = MAX_JSON_BYTES,
) -> GraphQueryResult:
    """C2 ``graph traverse``: bounded BFS over deduplicated typed edges with DFS cycle count."""
    _validate_non_blank_input(start, "start")
    if isinstance(max_hops, bool) or not isinstance(max_hops, int):
        raise _query_error("invalid_max_hops", "max_hops must be an integer between 1 and 5")
    if max_hops < MIN_TRAVERSE_HOPS or max_hops > MAX_TRAVERSE_HOPS:
        raise _query_error(
            "invalid_max_hops",
            f"max_hops must be between {MIN_TRAVERSE_HOPS} and {MAX_TRAVERSE_HOPS}",
        )
    if not isinstance(direction, str) or direction not in VALID_TRAVERSE_DIRECTIONS:
        raise _query_error("invalid_direction", "direction must be 'out', 'in', or 'both'")

    idx = index if index is not None else load_query_index(vault)
    schema = idx.schema

    allowed_types: set[str] | None = None
    normalized_rel_types: list[str] = []
    if relation_types:
        seen_rel: set[str] = set()
        for rel_t in relation_types:
            if not isinstance(rel_t, str) or rel_t not in schema.relation_types:
                raise _query_error(
                    "undeclared_relation_type",
                    "relation_type must be declared in the domain schema",
                )
            seen_rel.add(rel_t)
        allowed_types = seen_rel
        normalized_rel_types = sorted(seen_rel)

    match_kind, candidates = _match_candidates(
        start, idx, max_candidates=max_visited_pages
    )

    start_node: dict[str, Any] | None = None
    ambiguous_reason: str | None = None
    ambiguous_full: list[dict[str, Any]] = []
    nodes_full: list[dict[str, Any]] = []
    edges_full: list[dict[str, Any]] = []
    cycles_detected = 0

    if match_kind == "duplicate_entity_id":
        status = "ambiguous"
        ambiguous_reason = "duplicate_entity_id"
        exit_code = 1
        ambiguous_full = [
            _candidate_summary(entry, fallback_entity_id=start) for entry in candidates
        ]
    elif len(candidates) == 0:
        status = "not_found"
        exit_code = 1
    elif len(candidates) > 1:
        status = "ambiguous"
        ambiguous_reason = "multiple_matches"
        exit_code = 1
        ambiguous_full = [_candidate_summary(entry) for entry in candidates]
    else:
        root_entry = candidates[0]
        assert root_entry.entity_id is not None and root_entry.entity_type is not None
        status = "ok"
        exit_code = 0
        start_node = _candidate_summary(root_entry)

        # Build adjacency lists (linear pass over index.typed_edges; already sorted by dedupe_key).
        outgoing: dict[str, list[TypedEdge]] = defaultdict(list)
        incoming: dict[str, list[TypedEdge]] = defaultdict(list)
        for edge in idx.typed_edges:
            outgoing[edge.source_path].append(edge)
            incoming[edge.target_path].append(edge)

        visited_hop: dict[str, int] = {root_entry.path: 0}
        discovered_edges: dict[tuple[str, str, str, str, str, str], tuple[int, TypedEdge]] = {}
        frontier: set[str] = {root_entry.path}
        examined_edges = 0

        for hop in range(max_hops):
            if not frontier:
                break
            next_frontier: set[str] = set()
            for u in sorted(frontier):
                if direction == "out":
                    cand_edges = outgoing.get(u, ())
                elif direction == "in":
                    cand_edges = incoming.get(u, ())
                else:
                    cand_edges = list(outgoing.get(u, ())) + [
                        e for e in incoming.get(u, ()) if e.source_path != u
                    ]
                for edge in cand_edges:
                    examined_edges += 1
                    if examined_edges > max_examined_edges:
                        raise _query_error(
                            "edge_limit_exceeded",
                            f"examined candidate edges exceed limit of {max_examined_edges}",
                        )
                    if allowed_types is not None and edge.relation_type not in allowed_types:
                        continue
                    key = edge.dedupe_key()
                    if key not in discovered_edges:
                        discovered_edges[key] = (hop + 1, edge)
                    neighbor = edge.target_path if edge.source_path == u else edge.source_path
                    if neighbor not in visited_hop:
                        visited_hop[neighbor] = hop + 1
                        if len(visited_hop) > max_visited_pages:
                            raise _query_error(
                                "visited_limit_exceeded",
                                f"distinct visited pages exceed limit of {max_visited_pages}",
                            )
                        next_frontier.add(neighbor)
            frontier = next_frontier

        ordered_node_paths = sorted(visited_hop, key=lambda p: (visited_hop[p], p))
        ordered_edge_pairs = sorted(
            discovered_edges.values(),
            key=lambda pair: (pair[0], pair[1].dedupe_key()),
        )

        cycles_detected = _count_dfs_back_edges(
            ordered_node_paths, [edge for _, edge in ordered_edge_pairs]
        )

        for path in ordered_node_paths:
            entry = idx.entries[path]
            assert entry.entity_id is not None and entry.entity_type is not None
            nodes_full.append(
                {
                    "path": _safe_utf8_text(entry.path),
                    "entity_id": _safe_utf8_text(entry.entity_id),
                    "entity_type": _safe_utf8_text(entry.entity_type),
                    "title": _safe_utf8_title(entry.page.title, entry.path),
                    "hop": visited_hop[path],
                }
            )

        for discovery_hop, edge in ordered_edge_pairs:
            edge_obj: dict[str, Any] = {
                "source": _safe_utf8_text(edge.source_path),
                "target": _safe_utf8_text(edge.target_path),
                "relation_type": _safe_utf8_text(edge.relation_type),
                "hop": discovery_hop,
            }
            if edge.condition:
                edge_obj["condition"] = _safe_utf8_text(edge.condition)
            if edge.via_cause:
                edge_obj["via_cause"] = _safe_utf8_text(edge.via_cause)
            if edge.note:
                edge_obj["note"] = _safe_utf8_text(edge.note)
            edges_full.append(edge_obj)

    ambiguous_coll: dict[str, Any] = {"items": [], "total": 0, "truncated": False}
    nodes_coll: dict[str, Any] = {"items": [], "total": 0, "truncated": False}
    edges_coll: dict[str, Any] = {"items": [], "total": 0, "truncated": False}

    payload: dict[str, Any] = {
        "start": start,
        "max_hops": max_hops,
        "direction": direction,
        "relation_types": normalized_rel_types,
        "status": status,
        "ambiguous_reason": ambiguous_reason,
        "start_node": start_node,
        "cycles_detected": cycles_detected,
        "ambiguous": ambiguous_coll,
        "nodes": nodes_coll,
        "edges": edges_coll,
    }

    _apply_shared_budget(
        payload,
        [
            (ambiguous_coll, ambiguous_full),
            (nodes_coll, nodes_full),
            (edges_coll, edges_full),
        ],
        max_items=max_detail_items,
        max_bytes=max_json_bytes,
    )
    return GraphQueryResult(exit_code=exit_code, payload=payload)
