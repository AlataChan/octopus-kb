"""Step 2.3: C2 `graph traverse` CLI, JSON Schema mirror, BFS, cycle counting, limits, truncation."""

from __future__ import annotations

import importlib.resources as resources
import json
from pathlib import Path

import jsonschema
import pytest

from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.domain_index import (
    DomainIndex,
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
    MAX_QUERY_CANDIDATE_PAGES,
    MAX_QUERY_EXAMINED_EDGES,
    _count_dfs_back_edges,
    traverse_graph,
)
from octopus_kb_compound.models import PageRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"


def _load_traverse_schema() -> dict:
    repo = (REPO_ROOT / "schemas" / "cli" / "graph-traverse.json").read_bytes()
    pkg = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "cli", "graph-traverse.json"
    ).read_bytes()
    assert pkg == repo
    return json.loads(repo.decode("utf-8"))


def _validate_traverse_payload(payload: dict) -> None:
    schema = _load_traverse_schema()
    errors = list(jsonschema.Draft202012Validator(schema).iter_errors(payload))
    assert not errors, [e.message for e in errors]


def _make_graph_vault(root: Path, pages: dict[str, str]) -> Path:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    (root / ".octopus-kb").mkdir(parents=True, exist_ok=True)
    (root / ".octopus-kb" / "domain-schema.yaml").write_text(
        "version: 2\n"
        "domain: graph_test\n"
        "entity_types:\n"
        "  node: {}\n"
        "relation_types:\n"
        "  link: { from: [node], to: [node], dangling: error }\n"
        "  alt:  { from: [node], to: [node], dangling: error }\n",
        encoding="utf-8",
    )
    for rel, content in pages.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


def _node_doc(eid: str, title: str, relations: list[dict] | None = None) -> str:
    lines = [
        "---",
        f'title: "{title}"',
        "type: entity",
        "lang: en",
        "role: entity",
        "layer: wiki",
        'summary: "Graph node."',
        "tags: []",
        "entity_type: node",
        f"entity_id: {eid}",
    ]
    if relations:
        lines.append("relations:")
        for r in relations:
            lines.append(f"  - type: {r['type']}")
            lines.append(f"    target: {r['target']}")
            for k in ("condition", "via_cause", "note"):
                if k in r:
                    lines.append(f'    {k}: "{r[k]}"')
    lines.append("---")
    return "\n".join(lines) + "\n"


def test_graph_traverse_schema_mirror_matches():
    _load_traverse_schema()


def test_graph_traverse_3_hop_trace_and_relation_type_union(capsys):
    # 3-hop sub_guide chain in synthetic corpus: RG-201 -> RG-202 -> RG-203 -> RG-204
    rc3 = cli_main(
        [
            "graph",
            "traverse",
            "RG-201",
            "--vault",
            str(DOMAIN_VAULT),
            "--max-hops",
            "3",
            "--relation-type",
            "sub_guide",
            "--json",
        ]
    )
    io3 = capsys.readouterr()
    assert rc3 == 0
    p3 = json.loads(io3.out)
    _validate_traverse_payload(p3)
    assert p3["status"] == "ok"
    assert p3["cycles_detected"] == 0
    assert [(n["entity_id"], n["hop"]) for n in p3["nodes"]["items"]] == [
        ("RG-201", 0),
        ("RG-202", 1),
        ("RG-203", 2),
        ("RG-204", 3),
    ]
    assert [(e["source"], e["target"], e["hop"]) for e in p3["edges"]["items"]] == [
        ("wiki/guides/rg-201-seal-overhaul.md", "wiki/guides/rg-202-shaft-alignment.md", 1),
        ("wiki/guides/rg-202-shaft-alignment.md", "wiki/guides/rg-203-bearing-replacement.md", 2),
        ("wiki/guides/rg-203-bearing-replacement.md", "wiki/guides/rg-204-coupling-calibration.md", 3),
    ]

    # Repeated --relation-type forms a union: FC-101 --maps_to--> RG-201 --sub_guide--> RG-202
    rc_u = cli_main(
        [
            "graph",
            "traverse",
            "FC-101",
            "--vault",
            str(DOMAIN_VAULT),
            "--max-hops",
            "2",
            "--relation-type",
            "sub_guide",
            "--relation-type",
            "maps_to",
            "--json",
        ]
    )
    io_u = capsys.readouterr()
    assert rc_u == 0
    pu = json.loads(io_u.out)
    _validate_traverse_payload(pu)
    assert pu["relation_types"] == ["maps_to", "sub_guide"]
    assert [(n["entity_id"], n["hop"]) for n in pu["nodes"]["items"]] == [
        ("FC-101", 0),
        ("RG-201", 1),
        ("RG-202", 2),
    ]

    # Text mode runs cleanly
    rc_txt = cli_main(
        [
            "graph",
            "traverse",
            "RG-201",
            "--vault",
            str(DOMAIN_VAULT),
            "--max-hops",
            "3",
            "--relation-type",
            "sub_guide",
        ]
    )
    io_txt = capsys.readouterr()
    assert rc_txt == 0
    assert "cycles_detected\t0" in io_txt.out
    assert "node\t3\twiki/guides/rg-204-coupling-calibration.md\tRG-204" in io_txt.out


def test_graph_traverse_diamond_self_loop_reciprocal_parallel_and_both_direction(
    tmp_path: Path, capsys
):
    # 1. Diamond: A -> B, A -> C, B -> D, C -> D -> cycles_detected == 0
    diamond_vault = _make_graph_vault(
        tmp_path / "diamond",
        {
            "wiki/a.md": _node_doc("A", "Node A", [{"type": "link", "target": "B"}, {"type": "link", "target": "C"}]),
            "wiki/b.md": _node_doc("B", "Node B", [{"type": "link", "target": "D"}]),
            "wiki/c.md": _node_doc("C", "Node C", [{"type": "link", "target": "D"}]),
            "wiki/d.md": _node_doc("D", "Node D"),
        },
    )
    rc = cli_main(["graph", "traverse", "A", "--vault", str(diamond_vault), "--max-hops", "2", "--json"])
    p_dia = json.loads(capsys.readouterr().out)
    assert rc == 0
    _validate_traverse_payload(p_dia)
    assert p_dia["cycles_detected"] == 0
    assert [(n["entity_id"], n["hop"]) for n in p_dia["nodes"]["items"]] == [
        ("A", 0),
        ("B", 1),
        ("C", 1),
        ("D", 2),
    ]
    assert p_dia["edges"]["total"] == 4

    # 2. Self-loop + annotated parallel edges
    self_vault = _make_graph_vault(
        tmp_path / "self_loop",
        {
            "wiki/a.md": _node_doc(
                "A",
                "Node A",
                [
                    {"type": "link", "target": "A", "note": "loop1"},
                    {"type": "link", "target": "B", "condition": "cold", "note": "p1"},
                    {"type": "link", "target": "B", "condition": "hot", "note": "p2"},
                ],
            ),
            "wiki/b.md": _node_doc("B", "Node B"),
        },
    )
    rc_sl = cli_main(["graph", "traverse", "A", "--vault", str(self_vault), "--max-hops", "2", "--json"])
    p_sl = json.loads(capsys.readouterr().out)
    assert rc_sl == 0
    _validate_traverse_payload(p_sl)
    assert p_sl["cycles_detected"] == 1
    assert len(p_sl["edges"]["items"]) == 3
    assert [(e["source"], e["target"], e.get("note")) for e in p_sl["edges"]["items"]] == [
        ("wiki/a.md", "wiki/a.md", "loop1"),
        ("wiki/a.md", "wiki/b.md", "p1"),
        ("wiki/a.md", "wiki/b.md", "p2"),
    ]

    # 3. Single edge A -> B under --direction both (reverse inspection does NOT count as cycle; original orientation preserved)
    one_way_vault = _make_graph_vault(
        tmp_path / "one_way",
        {
            "wiki/a.md": _node_doc("A", "Node A", [{"type": "link", "target": "B", "note": "forward"}]),
            "wiki/b.md": _node_doc("B", "Node B"),
        },
    )
    rc_both = cli_main(
        [
            "graph",
            "traverse",
            "A",
            "--vault",
            str(one_way_vault),
            "--max-hops",
            "3",
            "--direction",
            "both",
            "--json",
        ]
    )
    p_both = json.loads(capsys.readouterr().out)
    assert rc_both == 0
    _validate_traverse_payload(p_both)
    assert p_both["cycles_detected"] == 0
    assert p_both["edges"]["items"] == [
        {
            "source": "wiki/a.md",
            "target": "wiki/b.md",
            "relation_type": "link",
            "hop": 1,
            "note": "forward",
        }
    ]

    # Also starting at B with --direction in discovers A and keeps original A -> B orientation
    rc_in = cli_main(
        [
            "graph",
            "traverse",
            "B",
            "--vault",
            str(one_way_vault),
            "--max-hops",
            "2",
            "--direction",
            "in",
            "--json",
        ]
    )
    p_in = json.loads(capsys.readouterr().out)
    assert rc_in == 0
    _validate_traverse_payload(p_in)
    assert p_in["cycles_detected"] == 0
    assert [(n["entity_id"], n["hop"]) for n in p_in["nodes"]["items"]] == [("B", 0), ("A", 1)]
    assert p_in["edges"]["items"][0]["source"] == "wiki/a.md"
    assert p_in["edges"]["items"][0]["target"] == "wiki/b.md"

    # 4. Reciprocal edges A -> B and B -> A -> cycles_detected == 1 under out, in, and both
    recip_vault = _make_graph_vault(
        tmp_path / "reciprocal",
        {
            "wiki/a.md": _node_doc("A", "Node A", [{"type": "link", "target": "B"}]),
            "wiki/b.md": _node_doc("B", "Node B", [{"type": "link", "target": "A"}]),
        },
    )
    for direction in ("out", "in", "both"):
        rc_r = cli_main(
            [
                "graph",
                "traverse",
                "A",
                "--vault",
                str(recip_vault),
                "--max-hops",
                "2",
                "--direction",
                direction,
                "--json",
            ]
        )
        p_r = json.loads(capsys.readouterr().out)
        assert rc_r == 0
        _validate_traverse_payload(p_r)
        assert p_r["cycles_detected"] == 1
        assert p_r["edges"]["total"] == 2


def test_graph_traverse_rejects_invalid_max_hops_undeclared_type_no_schema_and_ambiguous_start(
    tmp_path: Path, capsys
):
    # max_hops 6 and 0 rejected with exit 2
    for bad_hops in ("0", "6"):
        rc = cli_main(
            ["graph", "traverse", "RG-201", "--vault", str(DOMAIN_VAULT), "--max-hops", bad_hops, "--json"]
        )
        io = capsys.readouterr()
        assert rc == 2
        assert io.out == ""
        assert io.err.strip()

    # Undeclared relation type -> exit 2
    rc_rel = cli_main(
        [
            "graph",
            "traverse",
            "RG-201",
            "--vault",
            str(DOMAIN_VAULT),
            "--relation-type",
            "not_a_real_rel",
            "--json",
        ]
    )
    io_rel = capsys.readouterr()
    assert rc_rel == 2
    assert io_rel.out == ""
    assert "undeclared_relation_type" in io_rel.err

    # No schema -> exit 2
    no_schema = tmp_path / "no_schema"
    (no_schema / "wiki").mkdir(parents=True)
    rc_ns = cli_main(["graph", "traverse", "RG-201", "--vault", str(no_schema), "--json"])
    io_ns = capsys.readouterr()
    assert rc_ns == 2
    assert io_ns.out == ""

    # Duplicate entity_id start (SP-307) -> exit 1 with ambiguous list
    rc_amb = cli_main(["graph", "traverse", "SP-307", "--vault", str(DOMAIN_VAULT), "--json"])
    io_amb = capsys.readouterr()
    assert rc_amb == 1
    p_amb = json.loads(io_amb.out)
    _validate_traverse_payload(p_amb)
    assert p_amb["status"] == "ambiguous"
    assert p_amb["ambiguous_reason"] == "duplicate_entity_id"
    assert p_amb["ambiguous"]["total"] == 2

    # Missing start -> exit 1
    rc_nf = cli_main(["graph", "traverse", "DOES-NOT-EXIST", "--vault", str(DOMAIN_VAULT), "--json"])
    io_nf = capsys.readouterr()
    assert rc_nf == 1
    p_nf = json.loads(io_nf.out)
    _validate_traverse_payload(p_nf)
    assert p_nf["status"] == "not_found"


def test_graph_traverse_truncation_and_limits_at_max_and_max_plus_one(tmp_path: Path):
    schema = DomainSchema(
        version=2,
        domain="bench",
        sha256="0" * 64,
        entity_types={"node": EntityTypeSpec(name="node", required_fields=(), field_types={})},
        relation_types={
            "link": RelationTypeSpec(name="link", from_types=("node",), to_types=("node",)),
            "alt": RelationTypeSpec(name="alt", from_types=("node",), to_types=("node",)),
        },
        governance_checks=GovernanceChecks(),
    )

    # 1. Truncation: 150 nodes (1 root + 149 leaves) and 149 edges -> shared 200-item budget:
    #    150 nodes fit (truncated=False), 50 edges fit (total=149, truncated=True).
    pages_trunc = [
        PageRecord(
            path="wiki/n0000.md",
            title="Root",
            body="",
            frontmatter={
                "entity_type": "node",
                "entity_id": "N-0",
                "relations": [{"type": "link", "target": f"N-{i}"} for i in range(1, 150)],
            },
        )
    ] + [
        PageRecord(
            path=f"wiki/n{i:04d}.md",
            title=f"Leaf {i}",
            body="",
            frontmatter={"entity_type": "node", "entity_id": f"N-{i}"},
        )
        for i in range(1, 150)
    ]
    idx_trunc = build_domain_index(pages_trunc, schema)
    res_trunc = traverse_graph(tmp_path, "N-0", max_hops=1, index=idx_trunc)
    assert res_trunc.exit_code == 0
    _validate_traverse_payload(res_trunc.payload)
    assert res_trunc.payload["nodes"]["total"] == 150
    assert len(res_trunc.payload["nodes"]["items"]) == 150
    assert res_trunc.payload["nodes"]["truncated"] is False
    assert res_trunc.payload["edges"]["total"] == 149
    assert len(res_trunc.payload["edges"]["items"]) == MAX_DETAIL_ITEMS - 150
    assert res_trunc.payload["edges"]["truncated"] is True

    # 2. Visited pages limit at exact 5,000 vs 5,001
    #    1 root + 49 hubs (hop 1) + 4,950 leaves (hop 2) = 5,000 visited pages!
    def _build_star_tree(total_nodes: int) -> DomainIndex:
        pages = [
            PageRecord(
                path=f"wiki/v{i:04d}.md",
                title=f"V{i}",
                body="",
                frontmatter={"entity_type": "node", "entity_id": f"V-{i}"},
            )
            for i in range(total_nodes)
        ]
        base = build_domain_index(pages, schema)
        edges: list[TypedEdge] = []
        num_hubs = 49
        for h in range(1, num_hubs + 1):
            edges.append(
                TypedEdge(source_path="wiki/v0000.md", target_path=f"wiki/v{h:04d}.md", relation_type="link")
            )
        for leaf in range(num_hubs + 1, total_nodes):
            hub = ((leaf - (num_hubs + 1)) % num_hubs) + 1
            edges.append(
                TypedEdge(source_path=f"wiki/v{hub:04d}.md", target_path=f"wiki/v{leaf:04d}.md", relation_type="link")
            )
        edges.sort(key=lambda e: e.dedupe_key())
        return DomainIndex(
            schema=base.schema,
            visible_pages=base.visible_pages,
            id_table=base.id_table,
            identity_valid=base.identity_valid,
            entries=base.entries,
            typed_edges=tuple(edges),
        )

    idx_v_ok = _build_star_tree(MAX_QUERY_CANDIDATE_PAGES)
    res_v_ok = traverse_graph(tmp_path, "V-0", max_hops=2, index=idx_v_ok)
    assert res_v_ok.exit_code == 0
    assert res_v_ok.payload["nodes"]["total"] == MAX_QUERY_CANDIDATE_PAGES
    assert res_v_ok.payload["nodes"]["truncated"] is True

    idx_v_over = _build_star_tree(MAX_QUERY_CANDIDATE_PAGES + 1)
    with pytest.raises(GraphQueryError, match="visited_limit_exceeded"):
        traverse_graph(tmp_path, "V-0", max_hops=2, index=idx_v_over)

    # 3. Examined candidate edges (BEFORE relation_type filtering) at exact 20,000 vs 20,001
    pair_pages = [
        PageRecord(path="wiki/s.md", title="S", body="", frontmatter={"entity_type": "node", "entity_id": "S"}),
        PageRecord(path="wiki/t.md", title="T", body="", frontmatter={"entity_type": "node", "entity_id": "T"}),
    ]
    base_pair = build_domain_index(pair_pages, schema)
    edges_20k = tuple(
        TypedEdge(source_path="wiki/s.md", target_path="wiki/t.md", relation_type="link", note=f"e{i:05d}")
        for i in range(MAX_QUERY_EXAMINED_EDGES)
    )
    idx_e_ok = DomainIndex(
        schema=base_pair.schema,
        visible_pages=base_pair.visible_pages,
        id_table=base_pair.id_table,
        identity_valid=base_pair.identity_valid,
        entries=base_pair.entries,
        typed_edges=edges_20k,
    )
    # Filtering by 'alt' yields 0 matching edges, yet all 20,000 candidate edges are examined before filtering!
    res_e_ok = traverse_graph(tmp_path, "S", max_hops=1, relation_types=["alt"], index=idx_e_ok)
    assert res_e_ok.exit_code == 0
    assert res_e_ok.payload["edges"]["total"] == 0

    idx_e_over = DomainIndex(
        schema=base_pair.schema,
        visible_pages=base_pair.visible_pages,
        id_table=base_pair.id_table,
        identity_valid=base_pair.identity_valid,
        entries=base_pair.entries,
        typed_edges=edges_20k
        + (TypedEdge(source_path="wiki/s.md", target_path="wiki/t.md", relation_type="link", note="extra"),),
    )
    with pytest.raises(GraphQueryError, match="edge_limit_exceeded"):
        traverse_graph(tmp_path, "S", max_hops=1, relation_types=["alt"], index=idx_e_over)

    # 4. Iterative DFS handles a 2,500-node directed cycle without RecursionError
    deep_nodes = [f"wiki/d{i:04d}.md" for i in range(2500)]
    deep_edges = [
        TypedEdge(
            source_path=deep_nodes[i],
            target_path=deep_nodes[(i + 1) % 2500],
            relation_type="link",
        )
        for i in range(2500)
    ]
    assert _count_dfs_back_edges(deep_nodes, deep_edges) == 1


def test_graph_traverse_non_utf8_surrogate_titles_never_crash_json_or_text(
    tmp_path: Path, capsys
):
    """Review B2 regression: lone-surrogate start/neighbor node titles fall back to page path."""
    vault = _make_graph_vault(
        tmp_path / "surr_trav",
        {
            "wiki/a.md": (
                '---\ntitle: "Start \\ud800"\nentity_type: node\nentity_id: A\n'
                "relations:\n  - type: link\n    target: B\n---\n"
            ),
            "wiki/b.md": '---\ntitle: "Neighbor \\ud801"\nentity_type: node\nentity_id: B\n---\n',
        },
    )

    rc_j = cli_main(["graph", "traverse", "A", "--vault", str(vault), "--json"])
    io_j = capsys.readouterr()
    assert rc_j == 0
    assert io_j.err == ""
    pj = json.loads(io_j.out)
    _validate_traverse_payload(pj)
    assert pj["start_node"]["title"] == "wiki/a.md"
    assert [(n["path"], n["title"]) for n in pj["nodes"]["items"]] == [
        ("wiki/a.md", "wiki/a.md"),
        ("wiki/b.md", "wiki/b.md"),
    ]

    rc_t = cli_main(["graph", "traverse", "A", "--vault", str(vault)])
    io_t = capsys.readouterr()
    assert rc_t == 0
    io_t.out.encode("utf-8")
    assert "wiki/a.md" in io_t.out and "wiki/b.md" in io_t.out
