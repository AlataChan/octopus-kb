"""Step 2.2: C1 `graph resolve` CLI, JSON Schema mirror, filtering, expansion, limits, and budget."""

from __future__ import annotations

import importlib.resources as resources
import json
import shutil
from pathlib import Path

import jsonschema
import pytest

from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.domain_index import (
    DomainIndex,
    DomainIndexLimitError,
    DomainSchema,
    EntityTypeSpec,
    GovernanceChecks,
    RelationTypeSpec,
    TypedEdge,
    build_domain_index,
)
from octopus_kb_compound.graph_query import (
    GraphQueryError,
    MAX_DETAIL_ITEMS,
    MAX_INDEX_PARTICIPATING_PAGES,
    MAX_INDEX_RAW_RELATIONS,
    MAX_JSON_BYTES,
    MAX_QUERY_CANDIDATE_PAGES,
    MAX_QUERY_EXAMINED_EDGES,
    _apply_shared_budget,
    _compact_json_bytes,
    resolve_entity,
)
from octopus_kb_compound.models import PageRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"
EXAMPLE_V2 = REPO_ROOT / "examples" / "domain-schemas" / "pump-service-v2.yaml"


def _load_resolve_schema() -> dict:
    repo = (REPO_ROOT / "schemas" / "cli" / "graph-resolve.json").read_bytes()
    pkg = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "cli", "graph-resolve.json"
    ).read_bytes()
    assert pkg == repo
    return json.loads(repo.decode("utf-8"))


def _validate_resolve_payload(payload: dict) -> None:
    schema = _load_resolve_schema()
    errors = list(jsonschema.Draft202012Validator(schema).iter_errors(payload))
    assert not errors, [e.message for e in errors]


def _seed_v2_vault(dest: Path) -> Path:
    shutil.copytree(DOMAIN_VAULT, dest)
    shutil.copy2(EXAMPLE_V2, dest / ".octopus-kb" / "domain-schema.yaml")

    # Add synthetic pages for scope_invalid, universal scope, duplicate aliases, and multi-edge expansion.
    (dest / "wiki" / "fault-codes" / "fc-901-missing-scope.md").write_text(
        "---\n"
        'title: "Shared Alias Probe"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Fault code with missing required applies_to (scope_state=invalid)."\n'
        "tags: []\n"
        "aliases:\n"
        '  - "Shared Pump Alias"\n'
        "entity_type: fault_code\n"
        "entity_id: FC-901\n"
        "variant: standard\n"
        "---\n",
        encoding="utf-8",
    )
    (dest / "wiki" / "guides" / "rg-902-universal.md").write_text(
        "---\n"
        'title: "Universal Seal Checklist"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Universal-scope guide matching every model."\n'
        "tags: []\n"
        "aliases:\n"
        '  - "Shared Pump Alias"\n'
        "entity_type: repair_guide\n"
        "entity_id: RG-902\n"
        "component: seal\n"
        "fault_mode: check\n"
        "variant: Standard\n"
        "relations:\n"
        "  - type: references_spec\n"
        "    target: SP-901\n"
        '    condition: "cold start"\n'
        '    note: "note A"\n'
        "  - type: references_spec\n"
        "    target: SP-901\n"
        '    condition: "hot run"\n'
        '    note: "note B"\n'
        "  - type: references_spec\n"
        "    target: SP-301\n"
        '    via_cause: "torque drift"\n'
        "  - type: sub_guide\n"
        "    target: RG-201\n"
        "---\n",
        encoding="utf-8",
    )
    (dest / "wiki" / "guides" / "rg-903-px200-only.md").write_text(
        "---\n"
        'title: "PX-200 Alias Guide"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "PX-200 only guide sharing alias."\n'
        "tags: []\n"
        "aliases:\n"
        '  - "Shared Pump Alias"\n'
        "entity_type: repair_guide\n"
        "entity_id: RG-903\n"
        "component: seal\n"
        "fault_mode: check_200\n"
        "applies_to: [PX-200]\n"
        "variant: heavy\n"
        "---\n",
        encoding="utf-8",
    )
    (dest / "wiki" / "specs" / "sp-901-px200-spec.md").write_text(
        "---\n"
        'title: "PX-200 Spec Only"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Spec sheet scoped to PX-200 only."\n'
        "tags: []\n"
        "entity_type: spec_sheet\n"
        "entity_id: SP-901\n"
        "applies_to: [PX-200]\n"
        "---\n",
        encoding="utf-8",
    )
    return dest


def test_graph_resolve_schema_mirror_matches():
    _load_resolve_schema()


def test_graph_resolve_no_schema_exits_2_and_v1_schema_runs_without_expansion(
    tmp_path: Path, capsys
):
    # No schema -> exit 2, empty stdout, 1-line stderr
    no_schema = tmp_path / "no_schema"
    (no_schema / "wiki").mkdir(parents=True)
    rc = cli_main(["graph", "resolve", "FC-101", "--vault", str(no_schema), "--json"])
    io = capsys.readouterr()
    assert rc == 2
    assert io.out == ""
    assert io.err.strip() and "\n" not in io.err.strip()

    # v1 schema -> works, empty alias/group maps, NO expansion even though FC-101 has maps_to
    rc_v1 = cli_main(["graph", "resolve", "FC-101", "--vault", str(DOMAIN_VAULT), "--json"])
    io_v1 = capsys.readouterr()
    assert rc_v1 == 0
    payload = json.loads(io_v1.out)
    _validate_resolve_payload(payload)
    assert payload["status"] == "matched"
    assert payload["matched"]["entity_id"] == "FC-101"
    assert payload["matched"]["expanded"] == {"items": [], "total": 0, "truncated": False}


def test_graph_resolve_scope_alias_filtering_expansion_dedup_and_precedence(
    tmp_path: Path, capsys
):
    vault = _seed_v2_vault(tmp_path / "v2")

    # 1. Without --scope: "shared pump alias" (NFKC+casefold) matches 3 pages -> ambiguous (exit 1)
    #    Notice FC-901 has invalid scope, and without --scope invalid scope does NOT exclude!
    rc_amb = cli_main(["graph", "resolve", "  SHARED PUMP ALIAS".strip(), "--vault", str(vault), "--json"])
    io_amb = capsys.readouterr()
    assert rc_amb == 1
    p_amb = json.loads(io_amb.out)
    _validate_resolve_payload(p_amb)
    assert p_amb["status"] == "ambiguous"
    assert p_amb["ambiguous_reason"] == "multiple_matches"
    assert [i["path"] for i in p_amb["ambiguous"]["items"]] == [
        "wiki/fault-codes/fc-901-missing-scope.md",
        "wiki/guides/rg-902-universal.md",
        "wiki/guides/rg-903-px200-only.md",
    ]
    assert p_amb["excluded_by_scope"]["total"] == 0

    # 2. With --scope PX100 (via scope_aliases -> px-100) and --variant "  standard ":
    #    - FC-901 excluded as scope_invalid (beats variant check even if variant differed)
    #    - RG-903 excluded as scope_mismatch (beats variant_mismatch!)
    #    - RG-902 (universal scope + variant Standard) survives uniquely -> exit 0!
    #    - Expansion follows expand=true (references_spec) only, NOT sub_guide (expand=false).
    #    - SP-901 has TWO annotated edges from RG-902 and fails PX-100 scope -> counted ONCE in excluded_by_scope!
    #    - SP-301 (universal scope, no variant) -> wait: with --variant standard, SP-301 has no variant -> variant_mismatch!
    rc_var = cli_main(
        [
            "graph",
            "resolve",
            "Shared Pump Alias",
            "--vault",
            str(vault),
            "--scope",
            "ＰＸ１００",
            "--variant",
            "  standard ",
            "--json",
        ]
    )
    io_var = capsys.readouterr()
    assert rc_var == 0
    p_var = json.loads(io_var.out)
    _validate_resolve_payload(p_var)
    assert p_var["status"] == "matched"
    assert p_var["canonical_scope"] == "px-100"
    assert p_var["matched"]["entity_id"] == "RG-902"
    assert p_var["matched"]["expanded"]["total"] == 0
    assert p_var["excluded_by_scope"]["items"] == [
        {"path": "wiki/fault-codes/fc-901-missing-scope.md", "reason": "scope_invalid"},
        {"path": "wiki/guides/rg-903-px200-only.md", "reason": "scope_mismatch"},
        {"path": "wiki/specs/sp-301-flange-torque.md", "reason": "variant_mismatch"},
        {"path": "wiki/specs/sp-901-px200-spec.md", "reason": "scope_mismatch"},
    ]
    assert p_var["excluded_counts"] == {
        "scope_invalid": 1,
        "scope_mismatch": 2,
        "variant_mismatch": 1,
    }

    # 3. With --scope PX100 and NO --variant:
    #    - RG-902 survives uniquely; SP-301 (universal) is expanded with via_cause;
    #    - SP-901 (2 annotated edges) excluded ONCE as scope_mismatch;
    #    - RG-201 (sub_guide, expand=false) is NOT expanded and NOT in excluded_by_scope!
    rc_sc = cli_main(
        [
            "graph",
            "resolve",
            "Shared Pump Alias",
            "--vault",
            str(vault),
            "--scope",
            "PX100",
            "--json",
        ]
    )
    io_sc = capsys.readouterr()
    assert rc_sc == 0
    p_sc = json.loads(io_sc.out)
    _validate_resolve_payload(p_sc)
    assert p_sc["matched"]["expanded"]["items"] == [
        {
            "relation_type": "references_spec",
            "path": "wiki/specs/sp-301-flange-torque.md",
            "entity_id": "SP-301",
            "via_cause": "torque drift",
        }
    ]
    assert p_sc["excluded_by_scope"]["items"] == [
        {"path": "wiki/fault-codes/fc-901-missing-scope.md", "reason": "scope_invalid"},
        {"path": "wiki/guides/rg-903-px200-only.md", "reason": "scope_mismatch"},
        {"path": "wiki/specs/sp-901-px200-spec.md", "reason": "scope_mismatch"},
    ]

    # 4. Annotated parallel edges passing filter (no scope/variant on RG-902) preserve dedupe_key order & annotations.
    rc_exp = cli_main(["graph", "resolve", "RG-902", "--vault", str(vault), "--json"])
    io_exp = capsys.readouterr()
    assert rc_exp == 0
    p_exp = json.loads(io_exp.out)
    _validate_resolve_payload(p_exp)
    assert p_exp["matched"]["expanded"]["items"] == [
        {
            "relation_type": "references_spec",
            "path": "wiki/specs/sp-301-flange-torque.md",
            "entity_id": "SP-301",
            "via_cause": "torque drift",
        },
        {
            "relation_type": "references_spec",
            "path": "wiki/specs/sp-901-px200-spec.md",
            "entity_id": "SP-901",
            "condition": "cold start",
            "note": "note A",
        },
        {
            "relation_type": "references_spec",
            "path": "wiki/specs/sp-901-px200-spec.md",
            "entity_id": "SP-901",
            "condition": "hot run",
            "note": "note B",
        },
    ]

    # 5. Duplicate entity_id (SP-307) -> ambiguous with duplicate_entity_id, no expansion, exit 1 (even with --scope)
    rc_dup = cli_main(
        ["graph", "resolve", "SP-307", "--vault", str(vault), "--scope", "PX-100", "--json"]
    )
    io_dup = capsys.readouterr()
    assert rc_dup == 1
    p_dup = json.loads(io_dup.out)
    _validate_resolve_payload(p_dup)
    assert p_dup["status"] == "ambiguous"
    assert p_dup["ambiguous_reason"] == "duplicate_entity_id"
    assert p_dup["matched"] is None
    assert [i["path"] for i in p_dup["ambiguous"]["items"]] == [
        "wiki/specs/sp-307-gasket-kit-a.md",
        "wiki/specs/sp-308-gasket-kit-b.md",
    ]

    # 6. Text mode runs cleanly and escapes control characters
    rc_txt = cli_main(
        ["graph", "resolve", "Shared Pump Alias", "--vault", str(vault), "--scope", "PX100"]
    )
    io_txt = capsys.readouterr()
    assert rc_txt == 0
    assert "matched\twiki/guides/rg-902-universal.md\tRG-902" in io_txt.out
    assert "expanded\treferences_spec\twiki/specs/sp-301-flange-torque.md\tSP-301" in io_txt.out
    assert "excluded_counts\tscope_invalid=1\tscope_mismatch=2\tvariant_mismatch=0" in io_txt.out


def test_graph_resolve_v2_without_scope_aliases_still_expands(tmp_path: Path, capsys):
    vault = tmp_path / "v2_no_aliases"
    shutil.copytree(DOMAIN_VAULT, vault)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(
        "version: 2\n"
        "domain: pump_service\n"
        "entity_types:\n"
        "  fault_code: { required_fields: [applies_to] }\n"
        "  repair_guide: { required_fields: [component, fault_mode] }\n"
        "  spec_sheet: {}\n"
        "relation_types:\n"
        "  maps_to: { from: [fault_code], to: [repair_guide], dangling: error, expand: true }\n"
        "  sub_guide: { from: [repair_guide], to: [repair_guide], dangling: error }\n"
        "  references_spec: { from: [repair_guide], to: [spec_sheet], dangling: warning }\n"
        "mutually_exclusive_scopes:\n"
        "  - [PX-100, PX-200]\n",
        encoding="utf-8",
    )
    rc = cli_main(["graph", "resolve", "FC-101", "--vault", str(vault), "--json"])
    io = capsys.readouterr()
    assert rc == 0
    payload = json.loads(io.out)
    _validate_resolve_payload(payload)
    assert payload["matched"]["entity_id"] == "FC-101"
    assert [i["entity_id"] for i in payload["matched"]["expanded"]["items"]] == ["RG-201"]


def test_graph_resolve_text_mode_escapes_control_chars(tmp_path: Path, capsys):
    vault = tmp_path / "ctrl_escape"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(
        "version: 2\ndomain: demo\nentity_types:\n  item: {}\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "p1.md").write_text(
        "---\n"
        'title: "Pump\\tTitle\\nInjected"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Ctrl test."\n'
        "tags: []\n"
        "entity_type: item\n"
        "entity_id: IT-1\n"
        "---\n",
        encoding="utf-8",
    )
    rc = cli_main(["graph", "resolve", "IT-1", "--vault", str(vault)])
    io = capsys.readouterr()
    assert rc == 0
    lines = io.out.splitlines()
    assert len(lines) == 1
    assert "\\u0009" in lines[0] and "\\u000a" in lines[0]


def _minimal_v2_schema(*, expand: bool = True) -> DomainSchema:
    return DomainSchema(
        version=2,
        domain="bench",
        sha256="0" * 64,
        entity_types={"node": EntityTypeSpec(name="node", required_fields=(), field_types={})},
        relation_types={
            "rel": RelationTypeSpec(
                name="rel", from_types=("node",), to_types=("node",), expand=expand
            )
        },
        governance_checks=GovernanceChecks(),
    )


def test_index_limits_at_exact_max_and_max_plus_one():
    schema = _minimal_v2_schema()

    # 1. Participating pages: 20,000 OK, 20,001 raises DomainIndexLimitError
    pages_max = [
        PageRecord(
            path=f"wiki/p{i:05d}.md",
            title=f"Page {i}",
            body="",
            frontmatter={"entity_type": "node", "entity_id": f"N-{i}"},
        )
        for i in range(MAX_INDEX_PARTICIPATING_PAGES)
    ]
    idx_ok = build_domain_index(
        pages_max,
        schema,
        max_participating_pages=MAX_INDEX_PARTICIPATING_PAGES,
        max_raw_relations=MAX_INDEX_RAW_RELATIONS,
    )
    assert len(idx_ok.entries) == MAX_INDEX_PARTICIPATING_PAGES

    pages_over = pages_max + [
        PageRecord(
            path="wiki/p_extra.md",
            title="Extra",
            body="",
            frontmatter={"entity_type": "node", "entity_id": "N-EXTRA"},
        )
    ]
    with pytest.raises(DomainIndexLimitError):
        build_domain_index(
            pages_over,
            schema,
            max_participating_pages=MAX_INDEX_PARTICIPATING_PAGES,
            max_raw_relations=MAX_INDEX_RAW_RELATIONS,
        )

    # 2. Raw relation entries (counted before validation and dedup, keeping 200-per-page rule):
    #    1,000 pages x 200 raw relations = 200,000 OK; +1 = 200,001 raises BEFORE resolving!
    raw_rels_200 = [{"type": "rel", "target": "MISSING_DUP"}] * 200
    rel_pages_max = [
        PageRecord(
            path=f"wiki/r{i:04d}.md",
            title=f"Rel {i}",
            body="",
            frontmatter={"entity_type": "node", "entity_id": f"R-{i}", "relations": raw_rels_200},
        )
        for i in range(1000)
    ]
    idx_rel_ok = build_domain_index(
        rel_pages_max,
        schema,
        max_participating_pages=MAX_INDEX_PARTICIPATING_PAGES,
        max_raw_relations=MAX_INDEX_RAW_RELATIONS,
    )
    assert len(idx_rel_ok.entries) == 1000

    rel_pages_over = rel_pages_max + [
        PageRecord(
            path="wiki/r_extra.md",
            title="Rel Extra",
            body="",
            frontmatter={
                "entity_type": "node",
                "entity_id": "R-EXTRA",
                "relations": [{"type": "rel", "target": "MISSING_DUP"}],
            },
        )
    ]
    with pytest.raises(DomainIndexLimitError):
        build_domain_index(
            rel_pages_over,
            schema,
            max_participating_pages=MAX_INDEX_PARTICIPATING_PAGES,
            max_raw_relations=MAX_INDEX_RAW_RELATIONS,
        )


def test_execution_limits_candidates_and_edges_at_max_and_max_plus_one(tmp_path: Path):
    schema = _minimal_v2_schema()

    # 1. Distinct candidate pages: 5,000 OK (ambiguous, truncated to 200), 5,001 raises GraphQueryError
    cand_pages = [
        PageRecord(
            path=f"wiki/c{i:04d}.md",
            title="Shared Title",
            body="",
            frontmatter={"entity_type": "node", "entity_id": f"C-{i}"},
        )
        for i in range(MAX_QUERY_CANDIDATE_PAGES)
    ]
    idx_cand_ok = build_domain_index(cand_pages, schema)
    res_ok = resolve_entity(tmp_path, "Shared Title", index=idx_cand_ok)
    assert res_ok.exit_code == 1
    assert res_ok.payload["ambiguous"]["total"] == MAX_QUERY_CANDIDATE_PAGES
    assert len(res_ok.payload["ambiguous"]["items"]) == MAX_DETAIL_ITEMS
    assert res_ok.payload["ambiguous"]["truncated"] is True
    _validate_resolve_payload(res_ok.payload)

    cand_pages_over = cand_pages + [
        PageRecord(
            path="wiki/c_extra.md",
            title="Shared Title",
            body="",
            frontmatter={"entity_type": "node", "entity_id": "C-EXTRA"},
        )
    ]
    idx_cand_over = build_domain_index(cand_pages_over, schema)
    with pytest.raises(GraphQueryError, match="candidate_limit_exceeded"):
        resolve_entity(tmp_path, "Shared Title", index=idx_cand_over)

    # 2. Examined candidate edges (before filtering): 20,000 OK, 20,001 raises GraphQueryError
    src_page = PageRecord(
        path="wiki/src.md",
        title="Source",
        body="",
        frontmatter={"entity_type": "node", "entity_id": "SRC"},
    )
    dst_page = PageRecord(
        path="wiki/dst.md",
        title="Dest",
        body="",
        frontmatter={"entity_type": "node", "entity_id": "DST"},
    )
    base_idx = build_domain_index([src_page, dst_page], _minimal_v2_schema(expand=False))
    edges_20k = tuple(
        TypedEdge(source_path="wiki/src.md", target_path="wiki/dst.md", relation_type="rel", note=f"n{i:05d}")
        for i in range(MAX_QUERY_EXAMINED_EDGES)
    )
    idx_edges_ok = DomainIndex(
        schema=base_idx.schema,
        visible_pages=base_idx.visible_pages,
        id_table=base_idx.id_table,
        identity_valid=base_idx.identity_valid,
        entries=base_idx.entries,
        typed_edges=edges_20k,
    )
    res_edges_ok = resolve_entity(tmp_path, "SRC", index=idx_edges_ok)
    assert res_edges_ok.exit_code == 0

    edges_over = edges_20k + (
        TypedEdge(source_path="wiki/src.md", target_path="wiki/dst.md", relation_type="rel", note="extra"),
    )
    idx_edges_over = DomainIndex(
        schema=base_idx.schema,
        visible_pages=base_idx.visible_pages,
        id_table=base_idx.id_table,
        identity_valid=base_idx.identity_valid,
        entries=base_idx.entries,
        typed_edges=edges_over,
    )
    with pytest.raises(GraphQueryError, match="edge_limit_exceeded"):
        resolve_entity(tmp_path, "SRC", index=idx_edges_over)


def test_shared_budget_200_items_256kib_multibyte_utf8_oversized_item_and_mandatory_overflow():
    # 1. Exact 200 items vs 201 items across two collections
    coll_a: dict = {}
    coll_b: dict = {}
    payload_200 = {"a": coll_a, "b": coll_b}
    _apply_shared_budget(
        payload_200,
        [(coll_a, [{"i": i} for i in range(150)]), (coll_b, [{"i": i} for i in range(50)])],
    )
    assert len(coll_a["items"]) == 150 and coll_a["truncated"] is False
    assert len(coll_b["items"]) == 50 and coll_b["truncated"] is False

    coll_a2: dict = {}
    coll_b2: dict = {}
    payload_201 = {"a": coll_a2, "b": coll_b2}
    _apply_shared_budget(
        payload_201,
        [(coll_a2, [{"i": i} for i in range(150)]), (coll_b2, [{"i": i} for i in range(51)])],
    )
    assert len(coll_a2["items"]) == 150 and coll_a2["truncated"] is False
    assert len(coll_b2["items"]) == 50 and coll_b2["total"] == 51 and coll_b2["truncated"] is True

    # 2. Exact 256 KiB UTF-8 byte boundary with multibyte UTF-8 characters (3 bytes per CJK char)
    cjk_chunk = "泵" * 400  # 1,200 UTF-8 bytes per item
    coll_mb: dict = {}
    payload_mb = {"d": coll_mb}
    # 250 items * ~1210 bytes > 256 KiB, but <= 200 items would still hit byte budget if items are larger
    big_cjk_items = [{"t": "泵" * 1000} for _ in range(100)]  # ~3,009 bytes each -> ~87 fit in 256 KiB
    _apply_shared_budget(payload_mb, [(coll_mb, big_cjk_items)])
    assert coll_mb["total"] == 100
    assert 0 < len(coll_mb["items"]) < 100
    assert coll_mb["truncated"] is True
    assert _compact_json_bytes(payload_mb) <= MAX_JSON_BYTES
    # Adding one more item MUST exceed 256 KiB!
    probe = json.loads(json.dumps(payload_mb))
    probe["d"]["items"].append(big_cjk_items[len(coll_mb["items"])])
    assert _compact_json_bytes(probe) > MAX_JSON_BYTES
    assert len(cjk_chunk.encode("utf-8")) == 1200

    # 3. Single oversized detail item (> 256 KiB): drops item, sets truncated=True, stays <= 256 KiB
    coll_huge: dict = {}
    payload_huge = {"d": coll_huge}
    _apply_shared_budget(payload_huge, [(coll_huge, [{"t": "修" * 100_000}])])
    assert coll_huge == {"items": [], "total": 1, "truncated": True}
    assert _compact_json_bytes(payload_huge) <= MAX_JSON_BYTES

    # 4. Mandatory aggregates alone at exact 256 KiB vs 256 KiB + 1 byte
    coll_fit: dict = {}
    base_template = {"mandatory": "", "d": coll_fit}
    _apply_shared_budget(base_template, [(coll_fit, [])])
    overhead = _compact_json_bytes(base_template)
    exact_pad = "a" * (MAX_JSON_BYTES - overhead)
    coll_exact: dict = {}
    payload_exact = {"mandatory": exact_pad, "d": coll_exact}
    _apply_shared_budget(payload_exact, [(coll_exact, [])])
    assert _compact_json_bytes(payload_exact) == MAX_JSON_BYTES

    coll_over: dict = {}
    payload_over = {"mandatory": exact_pad + "a", "d": coll_over}
    with pytest.raises(GraphQueryError, match="output_budget_exceeded"):
        _apply_shared_budget(payload_over, [(coll_over, [])])


def test_graph_resolve_non_utf8_surrogate_titles_never_crash_json_or_text(
    tmp_path: Path, capsys
):
    """Review B2 regression: lone-surrogate page titles fall back to page path in matched & ambiguous outputs."""
    vault = tmp_path / "surrogate_vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(
        "version: 2\ndomain: demo\nentity_types:\n  item: {}\n",
        encoding="utf-8",
    )
    # Valid UTF-8 YAML file containing escaped lone surrogate \ud800 in double-quoted title
    (vault / "wiki" / "s1.md").write_text(
        '---\ntitle: "Bad \\ud800 Title"\nentity_type: item\nentity_id: S1\naliases: ["SharedSurr"]\n---\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "s2.md").write_text(
        '---\ntitle: "Also \\ud801 Bad"\nentity_type: item\nentity_id: S2\naliases: ["SharedSurr"]\n---\n',
        encoding="utf-8",
    )

    # 1. Matched: JSON & text mode succeed (exit 0) and replace surrogate title with page path
    rc_m = cli_main(["graph", "resolve", "S1", "--vault", str(vault), "--json"])
    io_m = capsys.readouterr()
    assert rc_m == 0
    assert io_m.err == ""
    pm = json.loads(io_m.out)
    _validate_resolve_payload(pm)
    assert pm["matched"]["title"] == "wiki/s1.md"

    rc_mt = cli_main(["graph", "resolve", "S1", "--vault", str(vault)])
    io_mt = capsys.readouterr()
    assert rc_mt == 0
    io_mt.out.encode("utf-8")
    assert "wiki/s1.md" in io_mt.out

    # 2. Ambiguous: JSON & text mode succeed (exit 1) and replace surrogate titles with page paths
    rc_a = cli_main(["graph", "resolve", "SharedSurr", "--vault", str(vault), "--json"])
    io_a = capsys.readouterr()
    assert rc_a == 1
    assert io_a.err == ""
    pa = json.loads(io_a.out)
    _validate_resolve_payload(pa)
    assert [(i["path"], i["title"]) for i in pa["ambiguous"]["items"]] == [
        ("wiki/s1.md", "wiki/s1.md"),
        ("wiki/s2.md", "wiki/s2.md"),
    ]

    rc_at = cli_main(["graph", "resolve", "SharedSurr", "--vault", str(vault)])
    io_at = capsys.readouterr()
    assert rc_at == 1
    io_at.out.encode("utf-8")

    # 3. Non-UTF-8 caller input returns clean GraphQueryError (exit 2), never UnicodeEncodeError
    with pytest.raises(GraphQueryError, match="invalid_input"):
        resolve_entity(vault, "bad\ud800query")
