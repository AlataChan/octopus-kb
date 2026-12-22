"""Step 1.3 tests: export-graph typed edges & node projection, neighbors relation rows,
CLI/MCP parity, conditional neighbors schema, rollback at all 4 positions, and §3.1.3 error handling."""

from __future__ import annotations

import hashlib
import importlib
import importlib.resources as resources
import json
import sys
import types
from pathlib import Path

import jsonschema
import pytest

import octopus_kb_compound.export as export_mod
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.domain_index import DomainSchemaError
from octopus_kb_compound.export import export_graph_artifacts
from octopus_kb_compound.neighbors import compute_neighbors

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO_ROOT / "mcp"
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from octopus_kb_mcp import cli as mcp_cli  # noqa: E402
from octopus_kb_mcp import tools as mcp_tools  # noqa: E402

SCHEMA_YAML = """\
version: 1
domain: pump_service

entity_types:
  fault_code:
    required_fields: [applies_to]
  repair_guide:
    required_fields: [component, fault_mode]
    field_types: { fault_mode: str, has_diagram: bool, torque_nm: float }
  spec_sheet: {}

relation_types:
  maps_to:         { from: [fault_code],   to: [repair_guide], dangling: error }
  sub_guide:       { from: [repair_guide], to: [repair_guide], dangling: error }
  references_spec: { from: [repair_guide], to: [spec_sheet],   dangling: warning }

governance_checks:
  distinct_variant: { entity_types: [repair_guide], key_field: fault_mode }
  min_title_chars: 4
"""


def _seed_dirty_vault(vault: Path) -> None:
    """Vault containing valid relations, same-key different notes, exact duplicates,
    all invalid relation outcomes, malformed optional fields, identity-invalid pages,
    and an internal symlink alias carrying an entity_id."""
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(SCHEMA_YAML, encoding="utf-8")

    (vault / "wiki" / "INDEX.md").write_text(
        '---\ntitle: "INDEX"\ntype: meta\nlang: en\nrole: index\nlayer: wiki\nsummary: "Index."\ntags: []\n---\n'
        "- [[Fault Code 101]]\n- [[Seal Guide]]\n- [[Bearing Guide]]\n- [[Torque Spec]]\n- [[Untyped Note]]\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "fc101.md").write_text(
        "---\n"
        'title: "Fault Code 101"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Fault 101."\n'
        "tags: []\n"
        "aliases:\n"
        '  - "FC101"\n'
        "entity_type: fault_code\n"
        "entity_id: FC-101\n"
        "applies_to: '  PX-100  '\n"
        "negative_constraints:\n"
        '  - "Do not run pump dry"\n'
        "relations:\n"
        "  - type: maps_to\n"
        "    target: RG-SEAL\n"
        '    condition: "leak rate > 5 ml/min"\n'
        '    via_cause: worn_face\n'
        '    note: "primary check"\n'
        "  - type: maps_to\n"
        "    target: RG-SEAL\n"
        '    condition: "leak rate > 5 ml/min"\n'
        '    via_cause: worn_face\n'
        '    note: "primary check"\n'
        "  - type: maps_to\n"
        "    target: RG-SEAL\n"
        '    note: "secondary note"\n'
        "  - type: maps_to\n"
        "    target: page:wiki/untyped.md\n"
        "  - type: maps_to\n"
        "    target: SP-SYM\n"
        "  - type: maps_to\n"
        "    target: SP-TORQUE\n"
        "  - type: maps_to\n"
        "    target: RG-MISSING\n"
        "  - type: bogus_rel\n"
        "    target: RG-MISSING\n"
        "---\n"
        "See [[Seal Guide]].\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "rg_seal.md").write_text(
        "---\n"
        'title: "Seal Guide"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Seal repair."\n'
        "tags: []\n"
        "related_entities:\n"
        '  - "Bearing Guide"\n'
        "entity_type: repair_guide\n"
        "entity_id: RG-SEAL\n"
        "component: mechanical_seal\n"
        "variant: standard\n"
        "applies_to:\n"
        "  - PX-100\n"
        "  - PX-200\n"
        "fault_mode: seal_leak\n"
        "negative_constraints: 'bad_scalar_not_projected'\n"
        "relations:\n"
        "  - type: sub_guide\n"
        "    target: RG-BEARING\n"
        '    note: "check shaft"\n'
        "  - type: references_spec\n"
        "    target: page:wiki/sp_torque.md\n"
        "---\n"
        "Check [[Bearing Guide]].\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "rg_bearing.md").write_text(
        "---\n"
        'title: "Bearing Guide"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Bearing repair."\n'
        "tags: []\n"
        "entity_type: repair_guide\n"
        "entity_id: RG-BEARING\n"
        "component: bearing\n"
        "fault_mode: bearing_noise\n"
        "applies_to: ''\n"  # invalid applies_to -> must NOT be projected!
        "---\n"
        "Bearing body.\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "sp_torque.md").write_text(
        "---\n"
        'title: "Torque Spec"\n'
        "type: entity\n"
        "lang: en\n"
        "role: entity\n"
        "layer: wiki\n"
        'summary: "Torque spec."\n'
        "tags: []\n"
        "entity_type: spec_sheet\n"
        "entity_id: SP-TORQUE\n"
        "---\n"
        "Torque table.\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "untyped.md").write_text(
        '---\ntitle: "Untyped Note"\ntype: note\nlang: en\nrole: note\nlayer: wiki\nsummary: "Untyped."\ntags: []\n---\n',
        encoding="utf-8",
    )
    # Identity-invalid page (unknown entity_type) -> must NOT project fields or emit relations
    (vault / "wiki" / "invalid_src.md").write_text(
        "---\n"
        'title: "Invalid Src"\n'
        "type: entity\n"
        "lang: en\n"
        "role: entity\n"
        "layer: wiki\n"
        'summary: "Invalid src."\n'
        "tags: []\n"
        "entity_type: unknown_kind\n"
        "entity_id: INV-SRC\n"
        "component: seal\n"
        "relations:\n"
        "  - type: maps_to\n"
        "    target: RG-SEAL\n"
        "---\n",
        encoding="utf-8",
    )
    # Vault-internal symlink alias carrying entity_id -> duplicate ID across both literal paths
    sym_orig = vault / "wiki" / "sp_sym_orig.md"
    sym_orig.write_text(
        "---\n"
        'title: "Sym Spec"\n'
        "type: entity\n"
        "lang: en\n"
        "role: entity\n"
        "layer: wiki\n"
        'summary: "Sym spec."\n'
        "tags: []\n"
        "entity_type: spec_sheet\n"
        "entity_id: SP-SYM\n"
        "relations:\n"
        "  - type: references_spec\n"
        "    target: SP-TORQUE\n"
        "---\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "sp_sym_alias.md").symlink_to(sym_orig)


def _validate_neighbors_json(payload: dict) -> None:
    repo_bytes = (REPO_ROOT / "schemas" / "cli" / "neighbors.json").read_bytes()
    pkg_bytes = resources.files("octopus_kb_compound").joinpath("_schemas", "cli", "neighbors.json").read_bytes()
    assert repo_bytes == pkg_bytes
    schema = json.loads(repo_bytes.decode("utf-8"))
    errors = list(jsonschema.Draft202012Validator(schema).iter_errors(payload))
    assert not errors, [e.message for e in errors]


def test_neighbors_schema_conditional_counterexamples_rejected():
    repo_bytes = (REPO_ROOT / "schemas" / "cli" / "neighbors.json").read_bytes()
    pkg_bytes = resources.files("octopus_kb_compound").joinpath("_schemas", "cli", "neighbors.json").read_bytes()
    assert repo_bytes == pkg_bytes
    schema = json.loads(repo_bytes.decode("utf-8"))
    validator = jsonschema.Draft202012Validator(schema)

    base = {
        "page": "wiki/a.md",
        "inbound": [],
        "outbound": [],
        "aliases": [],
        "canonical_identity": "a",
        "next": [],
    }
    assert not list(validator.iter_errors(base))

    # Valid relation + legacy items
    valid_both = dict(
        base,
        inbound=[
            {"path": "wiki/b.md", "via": "wikilink", "count": 1},
            {"path": "wiki/c.md", "via": "relation", "relation_type": "maps_to", "count": 2},
        ],
        outbound=[
            {"path": "wiki/d.md", "via": "related_entities"},
            {"path": "wiki/e.md", "via": "relation", "relation_type": "sub_guide"},
        ],
    )
    assert not list(validator.iter_errors(valid_both))

    # Counterexamples MUST be rejected:
    counterexamples = [
        # inbound relation missing relation_type
        dict(base, inbound=[{"path": "wiki/c.md", "via": "relation", "count": 1}]),
        # outbound relation missing relation_type
        dict(base, outbound=[{"path": "wiki/e.md", "via": "relation"}]),
        # legacy inbound wikilink carrying relation_type
        dict(base, inbound=[{"path": "wiki/b.md", "via": "wikilink", "count": 1, "relation_type": "maps_to"}]),
        # legacy outbound related_entities carrying relation_type
        dict(base, outbound=[{"path": "wiki/d.md", "via": "related_entities", "relation_type": "sub_guide"}]),
        # inbound relation missing count
        dict(base, inbound=[{"path": "wiki/c.md", "via": "relation", "relation_type": "maps_to"}]),
    ]
    for bad in counterexamples:
        assert list(validator.iter_errors(bad)), f"schema must reject counterexample: {bad}"


def test_export_graph_neighbors_lint_and_mcp_parity_with_schema(tmp_path: Path, capsys):
    vault = tmp_path / "vault"
    _seed_dirty_vault(vault)

    # 1. CLI export-graph
    out_dir = tmp_path / "graph_out"
    rc_eg = cli_main(["export-graph", str(vault), "--out", str(out_dir)])
    assert rc_eg == 0, capsys.readouterr()
    capsys.readouterr()

    cli_nodes = json.loads((out_dir / "nodes.json").read_text(encoding="utf-8"))
    cli_edges = json.loads((out_dir / "edges.json").read_text(encoding="utf-8"))
    cli_manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))

    # Manifest domain_schema metadata matches exact file SHA-256
    expected_sha = hashlib.sha256(
        (vault / ".octopus-kb" / "domain-schema.yaml").read_bytes()
    ).hexdigest()
    assert cli_manifest["domain_schema"] == {
        "version": 1,
        "domain": "pump_service",
        "sha256": expected_sha,
    }

    # Node projection checks
    nodes_by_id = {n["id"]: n for n in cli_nodes}
    fc_node = nodes_by_id["page:wiki/fc101.md"]
    assert fc_node["entity_id"] == "FC-101"
    assert fc_node["entity_type"] == "fault_code"
    assert fc_node["applies_to"] == ["PX-100"]  # normalized from '  PX-100  '
    assert fc_node["negative_constraints"] == ["Do not run pump dry"]

    seal_node = nodes_by_id["page:wiki/rg_seal.md"]
    assert seal_node["entity_id"] == "RG-SEAL"
    assert seal_node["component"] == "mechanical_seal"
    assert seal_node["variant"] == "standard"
    assert seal_node["applies_to"] == ["PX-100", "PX-200"]
    assert "negative_constraints" not in seal_node  # malformed -> NOT projected

    bearing_node = nodes_by_id["page:wiki/rg_bearing.md"]
    assert bearing_node["entity_id"] == "RG-BEARING"
    assert "applies_to" not in bearing_node  # invalid '' -> NOT projected

    # Identity-invalid pages (unknown type and symlink duplicate pair) NOT projected
    for invalid_id in (
        "page:wiki/invalid_src.md",
        "page:wiki/sp_sym_orig.md",
        "page:wiki/sp_sym_alias.md",
        "page:wiki/untyped.md",
        "alias:fc101",
    ):
        assert "entity_id" not in nodes_by_id[invalid_id], invalid_id
        assert "entity_type" not in nodes_by_id[invalid_id], invalid_id

    # Typed edges appended AFTER legacy wikilink/alias edges
    typed_edges = [e for e in cli_edges if e["relation_type"] not in ("wikilink", "alias")]
    assert cli_edges[-len(typed_edges) :] == typed_edges
    assert typed_edges == [
        {
            "source": "page:wiki/fc101.md",
            "target": "page:wiki/rg_seal.md",
            "relation_type": "maps_to",
            "note": "secondary note",
        },
        {
            "source": "page:wiki/fc101.md",
            "target": "page:wiki/rg_seal.md",
            "relation_type": "maps_to",
            "condition": "leak rate > 5 ml/min",
            "via_cause": "worn_face",
            "note": "primary check",
        },
        {
            "source": "page:wiki/rg_seal.md",
            "target": "page:wiki/rg_bearing.md",
            "relation_type": "sub_guide",
            "note": "check shaft",
        },
        {
            "source": "page:wiki/rg_seal.md",
            "target": "page:wiki/sp_torque.md",
            "relation_type": "references_spec",
        },
    ]

    # 2. MCP kb_export_graph parity with CLI export-graph
    mcp_graph = mcp_tools.export_graph(vault)
    assert mcp_graph["nodes"] == cli_nodes
    assert mcp_graph["edges"] == cli_edges
    assert mcp_graph["provenance"] == cli_manifest["provenance"]

    # 3. CLI neighbors (--json & text) and MCP kb_neighbors parity
    for target_page in ("wiki/fc101.md", "wiki/rg_seal.md", "wiki/sp_sym_orig.md"):
        rc_nb = cli_main(["neighbors", target_page, "--vault", str(vault), "--json"])
        assert rc_nb == 0
        cli_nb = json.loads(capsys.readouterr().out)
        _validate_neighbors_json(cli_nb)
        mcp_nb = mcp_tools.neighbors(vault, target_page)
        assert cli_nb == mcp_nb

        # Text mode does not error
        rc_txt = cli_main(["neighbors", target_page, "--vault", str(vault)])
        assert rc_txt == 0
        txt_out = capsys.readouterr().out
        if target_page == "wiki/rg_seal.md":
            # Inbound count == 2 (two distinct deduplicated maps_to edges from fc101)
            assert "inbound\twiki/fc101.md\trelation:maps_to\t2" in txt_out.splitlines()
            assert "outbound\twiki/rg_bearing.md\trelation:sub_guide" in txt_out.splitlines()
            assert "outbound\twiki/sp_torque.md\trelation:references_spec" in txt_out.splitlines()
        if target_page == "wiki/fc101.md":
            # Outbound has ONE row for (rg_seal, maps_to) despite 2 distinct notes!
            rel_out = [o for o in cli_nb["outbound"] if o["via"] == "relation"]
            assert rel_out == [
                {"path": "wiki/rg_seal.md", "via": "relation", "relation_type": "maps_to"}
            ]
        if target_page == "wiki/sp_sym_orig.md":
            # Symlink duplicate page is identity-invalid -> no relation rows
            assert [r for r in cli_nb["inbound"] if r["via"] == "relation"] == []
            assert [r for r in cli_nb["outbound"] if r["via"] == "relation"] == []

    # 4. Lint agrees on symlink duplicates and invalid relations
    rc_lint = cli_main(["lint", str(vault), "--domain-only", "--json"])
    assert rc_lint == 1
    lint_data = json.loads(capsys.readouterr().out)
    lint_pairs = {(f["path"], f["code"]) for f in lint_data["findings"]}
    assert ("wiki/sp_sym_orig.md", "DOMAIN_DUPLICATE_ENTITY_ID") in lint_pairs
    assert ("wiki/sp_sym_alias.md", "DOMAIN_DUPLICATE_ENTITY_ID") in lint_pairs
    assert ("wiki/fc101.md", "DOMAIN_INELIGIBLE_RELATION_TARGET") in lint_pairs
    assert ("wiki/fc101.md", "DOMAIN_AMBIGUOUS_RELATION") in lint_pairs
    assert ("wiki/fc101.md", "DOMAIN_RELATION_ENDPOINT_MISMATCH") in lint_pairs
    assert ("wiki/fc101.md", "DOMAIN_DANGLING_RELATION") in lint_pairs
    assert ("wiki/fc101.md", "DOMAIN_INVALID_RELATION") in lint_pairs


def test_neighbors_reuses_single_page_fetch_and_escapes_relation_text_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(SCHEMA_YAML, encoding="utf-8")

    tab_path = "wiki/tab\tguide.md"
    (vault / tab_path).write_text(
        "---\n"
        'title: "Tab Guide"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Tab."\n'
        "tags: []\n"
        "entity_type: repair_guide\n"
        "entity_id: RG-TAB\n"
        "component: seal\n"
        "fault_mode: tab_leak\n"
        "relations:\n"
        "  - type: references_spec\n"
        "    target: SP-TAB\n"
        "---\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "sp_tab.md").write_text(
        "---\n"
        'title: "Tab Spec"\n'
        "type: entity\n"
        "lang: en\n"
        "role: entity\n"
        "layer: wiki\n"
        'summary: "Spec."\n'
        "tags: []\n"
        "entity_type: spec_sheet\n"
        "entity_id: SP-TAB\n"
        "---\n",
        encoding="utf-8",
    )

    # Verify list_page_records is called exactly once inside compute_neighbors
    orig_list = ObsidianStore.list_page_records
    calls = 0

    def spy_list(self):
        nonlocal calls
        calls += 1
        return orig_list(self)

    monkeypatch.setattr(ObsidianStore, "list_page_records", spy_list)
    res = compute_neighbors("wiki/sp_tab.md", vault)
    assert calls == 1
    assert res.inbound == [
        {"path": tab_path, "via": "relation", "relation_type": "references_spec", "count": 1}
    ]

    # Text output escapes tab in relation path; JSON preserves raw path
    rc = cli_main(["neighbors", "wiki/sp_tab.md", "--vault", str(vault)])
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    rel_lines = [line for line in lines if "relation:references_spec" in line]
    assert len(rel_lines) == 1
    cols = rel_lines[0].split("\t")
    assert cols == ["inbound", "wiki/tab\\u0009guide.md", "relation:references_spec", "1"]


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4])
def test_export_graph_rollback_at_every_replace_position_with_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: int
):
    vault = tmp_path / "vault"
    _seed_dirty_vault(vault)
    out = tmp_path / "out"
    out.mkdir()
    (out / "nodes.json").write_text('"old_nodes"\n', encoding="utf-8")
    (out / "edges.json").write_text('"old_edges"\n', encoding="utf-8")
    (out / "manifest.json").write_text('"old_manifest"\n', encoding="utf-8")
    (out / "aliases.json").write_text('"old_aliases"\n', encoding="utf-8")

    real_commit = export_mod._commit_artifact
    calls = {"n": 0}

    def flaky_commit(src, dst):
        calls["n"] += 1
        if calls["n"] == fail_at:
            raise OSError(f"simulated failure at step {fail_at}")
        real_commit(src, dst)

    monkeypatch.setattr(export_mod, "_commit_artifact", flaky_commit)
    with pytest.raises(OSError, match=f"step {fail_at}"):
        export_graph_artifacts(vault, out)

    assert (out / "nodes.json").read_text(encoding="utf-8") == '"old_nodes"\n'
    assert (out / "edges.json").read_text(encoding="utf-8") == '"old_edges"\n'
    assert (out / "manifest.json").read_text(encoding="utf-8") == '"old_manifest"\n'
    assert (out / "aliases.json").read_text(encoding="utf-8") == '"old_aliases"\n'


def test_per_interface_error_behavior_cli_mcp_cli_and_mcp_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    """§3.1.3 & §4.5 item 2a: Core CLI exits 2; MCP CLI exits 1 with JSON stderr;
    MCP service returns bounded tool error without SystemExit and handles subsequent valid request."""
    bad_vault = tmp_path / "bad_vault"
    (bad_vault / "wiki").mkdir(parents=True)
    (bad_vault / ".octopus-kb").mkdir(parents=True)
    (bad_vault / ".octopus-kb" / "domain-schema.yaml").write_text(
        "version: 3\ndomain: SECRET_BAD_SCHEMA_VAL\nentity_types: {}\n",
        encoding="utf-8",
    )
    (bad_vault / "wiki" / "p.md").write_text(
        '---\ntitle: "Page"\ntype: note\nlang: en\nrole: note\nlayer: wiki\nsummary: "P."\ntags: []\n---\n',
        encoding="utf-8",
    )

    good_vault = tmp_path / "good_vault"
    _seed_dirty_vault(good_vault)

    # 1. Core CLI export-graph & neighbors -> exit 2, bounded 1-line stderr, empty stdout, no out_dir created
    never_created = tmp_path / "should_not_exist"
    rc_eg = cli_main(["export-graph", str(bad_vault), "--out", str(never_created)])
    io_eg = capsys.readouterr()
    assert rc_eg == 2
    assert io_eg.out == ""
    assert io_eg.err.strip() and "\n" not in io_eg.err.strip()
    assert "SECRET_BAD_SCHEMA_VAL" not in io_eg.err
    assert not never_created.exists()

    rc_nb = cli_main(["neighbors", "wiki/p.md", "--vault", str(bad_vault), "--json"])
    io_nb = capsys.readouterr()
    assert rc_nb == 2
    assert io_nb.out == ""
    assert io_nb.err.strip() and "\n" not in io_nb.err.strip()
    assert "SECRET_BAD_SCHEMA_VAL" not in io_nb.err

    # 2. MCP CLI wrapper -> exit 1, JSON error on stderr
    for argv in (
        ["export-graph", "--vault", str(bad_vault)],
        ["neighbors", "--vault", str(bad_vault), "--page", "wiki/p.md"],
    ):
        rc_m = mcp_cli.main(argv)
        io_m = capsys.readouterr()
        assert rc_m == 1
        assert io_m.out == ""
        err_obj = json.loads(io_m.err)
        assert err_obj["ok"] is False
        assert isinstance(err_obj["error"], str) and err_obj["error"]
        assert "\n" not in err_obj["error"]
        assert "SECRET_BAD_SCHEMA_VAL" not in err_obj["error"]

    # 3. MCP service (stubbed FastMCP dispatcher to test server.py even when mcp pkg is absent)
    class _FakeFastMCP:
        def __init__(self, name: str):
            self.name = name
            self.registered: dict[str, object] = {}

        def tool(self):
            def _dec(fn):
                self.registered[fn.__name__] = fn
                return fn

            return _dec

        def call_tool_safe(self, tool_name: str, **kwargs) -> dict:
            fn = self.registered[tool_name]
            try:
                return {"isError": False, "result": fn(**kwargs)}
            except Exception as exc:  # Must NOT be SystemExit
                return {"isError": True, "error": str(exc)}

    fake_fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
    fake_fastmcp_mod.FastMCP = _FakeFastMCP
    fake_server_pkg = types.ModuleType("mcp.server")
    fake_server_pkg.fastmcp = fake_fastmcp_mod
    fake_mcp_pkg = types.ModuleType("mcp")
    fake_mcp_pkg.server = fake_server_pkg

    monkeypatch.setitem(sys.modules, "mcp", fake_mcp_pkg)
    monkeypatch.setitem(sys.modules, "mcp.server", fake_server_pkg)
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fake_fastmcp_mod)
    sys.modules.pop("octopus_kb_mcp.server", None)

    server_mod = importlib.import_module("octopus_kb_mcp.server")
    try:
        # Bad schema -> bounded tool error (DomainSchemaError, NOT SystemExit)
        with pytest.raises(DomainSchemaError) as exc_g:
            server_mod.kb_export_graph(str(bad_vault))
        assert "SECRET_BAD_SCHEMA_VAL" not in str(exc_g.value)

        r1 = server_mod.mcp.call_tool_safe("kb_export_graph", vault=str(bad_vault))
        assert r1["isError"] is True
        assert "SECRET_BAD_SCHEMA_VAL" not in r1["error"]
        assert "\n" not in r1["error"]

        # Subsequent valid request succeeds on the same server instance!
        r2 = server_mod.mcp.call_tool_safe("kb_export_graph", vault=str(good_vault))
        assert r2["isError"] is False
        assert any(e["relation_type"] == "maps_to" for e in r2["result"]["edges"])

        r3 = server_mod.mcp.call_tool_safe("kb_neighbors", vault=str(bad_vault), page="wiki/p.md")
        assert r3["isError"] is True
        assert "SECRET_BAD_SCHEMA_VAL" not in r3["error"]

        r4 = server_mod.mcp.call_tool_safe(
            "kb_neighbors", vault=str(good_vault), page="wiki/rg_seal.md"
        )
        assert r4["isError"] is False
        assert any(i["via"] == "relation" for i in r4["result"]["inbound"])
    finally:
        sys.modules.pop("octopus_kb_mcp.server", None)


@pytest.mark.parametrize(
    "label,bad_schema,secret",
    [
        (
            "scanner_value_error",
            'version: 1\ndomain: "SECRET_SCAN_\\U00110000"\nentity_types: {}\n',
            "SECRET_SCAN_",
        ),
        (
            "escaped_surrogate",
            'version: 1\ndomain: "SECRET_SURR_\\uD800"\nentity_types: {}\n',
            "SECRET_SURR_",
        ),
    ],
)
def test_b1_cli_and_mcp_normalize_yaml_scanner_value_error_and_surrogates(
    tmp_path: Path, capsys, label: str, bad_schema: str, secret: str
):
    vault = tmp_path / label
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(bad_schema, encoding="utf-8")
    (vault / "wiki" / "p.md").write_text(
        '---\ntitle: "Page"\ntype: note\nlang: en\nrole: note\nlayer: wiki\nsummary: "P."\ntags: []\n---\n',
        encoding="utf-8",
    )

    # CLI lint -> exit 2, bounded 1-line stderr, no content echo
    rc_lint = cli_main(["lint", str(vault), "--json"])
    io_lint = capsys.readouterr()
    assert rc_lint == 2
    assert io_lint.out == ""
    assert io_lint.err.strip() and "\n" not in io_lint.err.strip()
    assert secret not in io_lint.err

    # CLI export-graph -> exit 2, bounded 1-line stderr, no out_dir created
    out_dir = tmp_path / f"out_{label}"
    rc_eg = cli_main(["export-graph", str(vault), "--out", str(out_dir)])
    io_eg = capsys.readouterr()
    assert rc_eg == 2
    assert io_eg.out == ""
    assert io_eg.err.strip() and "\n" not in io_eg.err.strip()
    assert secret not in io_eg.err
    assert not out_dir.exists()

    # CLI neighbors -> exit 2, domain_schema_ diagnostic (not raw Python message)
    rc_nb = cli_main(["neighbors", "wiki/p.md", "--vault", str(vault), "--json"])
    io_nb = capsys.readouterr()
    assert rc_nb == 2
    assert io_nb.out == ""
    assert "domain_schema_" in io_nb.err
    assert "\n" not in io_nb.err.strip()
    assert secret not in io_nb.err

    # MCP export_graph -> DomainSchemaError + MCP CLI exits 1 with JSON stderr
    with pytest.raises(DomainSchemaError) as exc_mcp:
        mcp_tools.export_graph(vault)
    assert secret not in str(exc_mcp.value)

    rc_m = mcp_cli.main(["export-graph", "--vault", str(vault)])
    io_m = capsys.readouterr()
    assert rc_m == 1
    assert io_m.out == ""
    err_obj = json.loads(io_m.err)
    assert err_obj["ok"] is False
    assert "domain_schema_" in err_obj["error"]
    assert secret not in err_obj["error"]


def test_b2_fstat_oserror_exits_2_across_lint_export_graph_and_neighbors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    import errno as _errno
    import os as _os

    vault = tmp_path / "fstat_cli"
    _seed_dirty_vault(vault)

    real_fstat = _os.fstat

    def fail_first_fstat(fd):
        raise OSError(_errno.EIO, "simulated fstat error")

    monkeypatch.setattr(_os, "fstat", fail_first_fstat)
    try:
        rc_lint = cli_main(["lint", str(vault)])
        io_lint = capsys.readouterr()
        assert rc_lint == 2
        assert f"errno={_errno.EIO}" in io_lint.err

        out_dir = tmp_path / "never_out"
        rc_eg = cli_main(["export-graph", str(vault), "--out", str(out_dir)])
        io_eg = capsys.readouterr()
        assert rc_eg == 2
        assert f"errno={_errno.EIO}" in io_eg.err
        assert not out_dir.exists()

        rc_nb = cli_main(["neighbors", "wiki/fc101.md", "--vault", str(vault)])
        io_nb = capsys.readouterr()
        assert rc_nb == 2
        assert f"errno={_errno.EIO}" in io_nb.err

        with pytest.raises(DomainSchemaError, match=f"errno={_errno.EIO}"):
            mcp_tools.export_graph(vault)
    finally:
        monkeypatch.setattr(_os, "fstat", real_fstat)


def test_b2_root_close_only_failure_exits_2_on_cli_and_1_on_mcp_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    """B2: injecting EIO ONLY on the first os.close (root_fd) must fail lint/export-graph/neighbors/MCP."""
    import errno as _errno
    import os as _os

    vault = tmp_path / "root_close_cli"
    _seed_dirty_vault(vault)

    real_close = _os.close

    def _run_with_root_close_eio(fn):
        calls = {"n": 0}

        def fail_first_close(fd):
            calls["n"] += 1
            real_close(fd)
            if calls["n"] == 1:
                raise OSError(_errno.EIO, "root close failed")

        monkeypatch.setattr(_os, "close", fail_first_close)
        try:
            return fn()
        finally:
            monkeypatch.setattr(_os, "close", real_close)

    rc_lint = _run_with_root_close_eio(lambda: cli_main(["lint", str(vault)]))
    io_lint = capsys.readouterr()
    assert rc_lint == 2
    assert f"errno={_errno.EIO}" in io_lint.err

    out_dir = tmp_path / "root_close_out"
    rc_eg = _run_with_root_close_eio(
        lambda: cli_main(["export-graph", str(vault), "--out", str(out_dir)])
    )
    io_eg = capsys.readouterr()
    assert rc_eg == 2
    assert f"errno={_errno.EIO}" in io_eg.err
    assert not out_dir.exists()

    rc_nb = _run_with_root_close_eio(
        lambda: cli_main(["neighbors", "wiki/fc101.md", "--vault", str(vault)])
    )
    io_nb = capsys.readouterr()
    assert rc_nb == 2
    assert f"errno={_errno.EIO}" in io_nb.err

    rc_mcp = _run_with_root_close_eio(
        lambda: mcp_cli.main(["export-graph", "--vault", str(vault)])
    )
    io_mcp = capsys.readouterr()
    assert rc_mcp == 1
    err_obj = json.loads(io_mcp.err)
    assert err_obj["ok"] is False
    assert f"errno={_errno.EIO}" in err_obj["error"]


@pytest.mark.parametrize(
    "case_name,override_lines,expected_code,omitted_node_key,expect_edge",
    [
        (
            "entity_id",
            ['entity_id: "RG-SURR\\uD800"', "component: seal", "fault_mode: leak"],
            "DOMAIN_INVALID_FIELD",
            "entity_id",
            False,
        ),
        (
            "entity_type",
            ['entity_type: "repair_guide\\uD800"', "entity_id: RG-OK", "component: seal", "fault_mode: leak"],
            "DOMAIN_INVALID_FIELD",
            "entity_type",
            False,
        ),
        (
            "component",
            ["entity_id: RG-OK", 'component: "seal\\uD800"', "fault_mode: leak"],
            "DOMAIN_INVALID_FIELD",
            "component",
            True,
        ),
        (
            "variant",
            ["entity_id: RG-OK", "component: seal", 'variant: "std\\uD800"', "fault_mode: leak"],
            "DOMAIN_INVALID_FIELD",
            "variant",
            True,
        ),
        (
            "applies_to_list",
            ["entity_id: RG-OK", "component: seal", "fault_mode: leak", 'applies_to: ["PX-100\\uD800"]'],
            "DOMAIN_INVALID_FIELD",
            "applies_to",
            True,
        ),
        (
            "applies_to_scalar",
            ["entity_id: RG-OK", "component: seal", "fault_mode: leak", 'applies_to: "PX-100\\uD800"'],
            "DOMAIN_INVALID_FIELD",
            "applies_to",
            True,
        ),
        (
            "negative_constraints",
            ["entity_id: RG-OK", "component: seal", "fault_mode: leak", 'negative_constraints: ["No dry\\uD800"]'],
            "DOMAIN_INVALID_FIELD",
            "negative_constraints",
            True,
        ),
        (
            "key_field_fault_mode",
            ["entity_id: RG-OK", "component: seal", 'fault_mode: "leak\\uD800"'],
            "DOMAIN_INVALID_FIELD",
            None,
            True,
        ),
        (
            "relation_note",
            [
                "entity_id: RG-OK",
                "component: seal",
                "fault_mode: leak",
                "relations:",
                "  - type: references_spec",
                "    target: SP-OK",
                '    note: "bad\\uD800note"',
            ],
            "DOMAIN_INVALID_RELATION",
            None,
            False,
        ),
        (
            "relation_condition",
            [
                "entity_id: RG-OK",
                "component: seal",
                "fault_mode: leak",
                "relations:",
                "  - type: references_spec",
                "    target: SP-OK",
                '    condition: "c\\uD800"',
            ],
            "DOMAIN_INVALID_RELATION",
            None,
            False,
        ),
        (
            "relation_via_cause",
            [
                "entity_id: RG-OK",
                "component: seal",
                "fault_mode: leak",
                "relations:",
                "  - type: references_spec",
                "    target: SP-OK",
                '    via_cause: "v\\uD800"',
            ],
            "DOMAIN_INVALID_RELATION",
            None,
            False,
        ),
        (
            "relation_target",
            [
                "entity_id: RG-OK",
                "component: seal",
                "fault_mode: leak",
                "relations:",
                "  - type: references_spec",
                '    target: "SP-OK\\uD800"',
            ],
            "DOMAIN_INVALID_RELATION",
            None,
            False,
        ),
        (
            "relation_type",
            [
                "entity_id: RG-OK",
                "component: seal",
                "fault_mode: leak",
                "relations:",
                '  - type: "references_spec\\uD800"',
                "    target: SP-OK",
            ],
            "DOMAIN_INVALID_RELATION",
            None,
            False,
        ),
    ],
)
def test_b5_unpaired_surrogates_in_page_frontmatter_never_break_export_lint_neighbors_or_mcp(
    tmp_path: Path,
    capsys,
    case_name: str,
    override_lines: list[str],
    expected_code: str,
    omitted_node_key: str | None,
    expect_edge: bool,
):
    """B5: parser-backed unpaired surrogates in any domain page field produce a clean finding
    without echoing surrogates, omit bad projections/edges, and never crash UTF-8 serialization."""
    vault = tmp_path / f"surr_{case_name}"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(SCHEMA_YAML, encoding="utf-8")

    (vault / "wiki" / "INDEX.md").write_text(
        '---\ntitle: "INDEX"\ntype: meta\nlang: en\nrole: index\nlayer: wiki\nsummary: "Index."\ntags: []\n---\n'
        "- [[Guide One]]\n- [[Spec One]]\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "sp.md").write_text(
        "---\n"
        'title: "Spec One"\n'
        "type: entity\n"
        "lang: en\n"
        "role: entity\n"
        "layer: wiki\n"
        'summary: "Spec."\n'
        "tags: []\n"
        "entity_type: spec_sheet\n"
        "entity_id: SP-OK\n"
        "---\n",
        encoding="utf-8",
    )

    has_et = any(line.startswith("entity_type:") for line in override_lines)
    has_rel = any(line.startswith("relations:") for line in override_lines)
    guide_fm = [
        'title: "Guide One"',
        "type: concept",
        "lang: en",
        "role: concept",
        "layer: wiki",
        'summary: "Guide."',
        "tags: []",
    ]
    if not has_et:
        guide_fm.append("entity_type: repair_guide")
    guide_fm.extend(override_lines)
    if not has_rel:
        guide_fm.extend(
            [
                "relations:",
                "  - type: references_spec",
                "    target: SP-OK",
            ]
        )
    (vault / "wiki" / "guide.md").write_text(
        "---\n" + "\n".join(guide_fm) + "\n---\nBody.\n",
        encoding="utf-8",
    )

    # 1. CLI lint (--json and text) succeeds cleanly and finding messages are strict UTF-8
    rc_lint = cli_main(["lint", str(vault), "--domain-only", "--json"])
    io_lint = capsys.readouterr()
    assert rc_lint == 1
    io_lint.out.encode("utf-8", errors="strict")
    lint_data = json.loads(io_lint.out)
    assert [(f["path"], f["code"], f["severity"]) for f in lint_data["findings"]] == [
        ("wiki/guide.md", expected_code, "error")
    ]
    assert "\ud800" not in lint_data["findings"][0]["message"]

    rc_lint_txt = cli_main(["lint", str(vault), "--domain-only"])
    io_lint_txt = capsys.readouterr()
    assert rc_lint_txt == 1
    io_lint_txt.out.encode("utf-8", errors="strict")

    # 2. CLI export-graph succeeds and writes valid UTF-8 JSON artifacts
    out_dir = tmp_path / f"graph_{case_name}"
    rc_eg = cli_main(["export-graph", str(vault), "--out", str(out_dir)])
    io_eg = capsys.readouterr()
    assert rc_eg == 0, io_eg
    nodes = json.loads((out_dir / "nodes.json").read_text(encoding="utf-8"))
    edges = json.loads((out_dir / "edges.json").read_text(encoding="utf-8"))
    guide_node = next(n for n in nodes if n["id"] == "page:wiki/guide.md")
    if omitted_node_key is not None:
        assert omitted_node_key not in guide_node
    typed_edges = [e for e in edges if e["relation_type"] == "references_spec"]
    assert bool(typed_edges) is expect_edge

    # 3. MCP export_graph matches CLI and serializes strictly as UTF-8
    mcp_graph = mcp_tools.export_graph(vault)
    json.dumps(mcp_graph, ensure_ascii=False, sort_keys=True).encode("utf-8", errors="strict")
    assert mcp_graph["nodes"] == nodes
    assert mcp_graph["edges"] == edges

    # 4. CLI neighbors (--json and text) succeeds and matches MCP neighbors
    rc_nb = cli_main(["neighbors", "wiki/guide.md", "--vault", str(vault), "--json"])
    io_nb = capsys.readouterr()
    assert rc_nb == 0
    io_nb.out.encode("utf-8", errors="strict")
    nb_data = json.loads(io_nb.out)
    assert nb_data == mcp_tools.neighbors(vault, "wiki/guide.md")
    rel_out = [r for r in nb_data["outbound"] if r["via"] == "relation"]
    assert bool(rel_out) is expect_edge


def test_b5_unpaired_surrogate_in_unused_domain_field_leaves_no_schema_behavior_unchanged(
    tmp_path: Path, capsys
):
    """B5: without .octopus-kb/domain-schema.yaml, unused domain keys with surrogates are untouched."""
    vault = tmp_path / "no_schema_surr"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "INDEX.md").write_text(
        '---\ntitle: "INDEX"\ntype: meta\nlang: en\nrole: index\nlayer: wiki\nsummary: "Index."\ntags: []\n---\n- [[Guide One]]\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "guide.md").write_text(
        "---\n"
        'title: "Guide One"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Guide."\n'
        "tags: []\n"
        "entity_type: repair_guide\n"
        "entity_id: RG-1\n"
        'component: "seal\\uD800"\n'
        "---\nBody.\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out_no_schema"
    assert cli_main(["lint", str(vault), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["findings"] == []
    assert cli_main(["export-graph", str(vault), "--out", str(out_dir)]) == 0
    capsys.readouterr()
    nodes = json.loads((out_dir / "nodes.json").read_text(encoding="utf-8"))
    guide_node = next(n for n in nodes if n["id"] == "page:wiki/guide.md")
    assert "component" not in guide_node and "entity_id" not in guide_node
    assert cli_main(["neighbors", "wiki/guide.md", "--vault", str(vault), "--json"]) == 0
    capsys.readouterr()
