"""Step 2.6: C3 `graph step-tree` CLI, JSON Schema mirror, pruning, validation, limits, truncation."""

from __future__ import annotations

import importlib.resources as resources
import json
import shutil
from pathlib import Path

import jsonschema
import pytest

from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.domain_index import build_domain_index, load_domain_schema
from octopus_kb_compound.domain_trees import MAX_TREE_ROWS
from octopus_kb_compound.graph_query import GraphQueryError, MAX_DETAIL_ITEMS, step_tree
from octopus_kb_compound.models import PageRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"
EXAMPLE_V2 = REPO_ROOT / "examples" / "domain-schemas" / "pump-service-v2.yaml"
TREE_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "domain_p2" / "pump_fault_tree.md"


def _load_step_tree_schema() -> dict:
    repo = (REPO_ROOT / "schemas" / "cli" / "graph-step-tree.json").read_bytes()
    pkg = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "cli", "graph-step-tree.json"
    ).read_bytes()
    assert pkg == repo
    return json.loads(repo.decode("utf-8"))


def _validate_step_tree_payload(payload: dict) -> None:
    schema = _load_step_tree_schema()
    errors = list(jsonschema.Draft202012Validator(schema).iter_errors(payload))
    assert not errors, [e.message for e in errors]


def _seed_tree_vault(dest: Path, *, schema_text: str | None = None) -> Path:
    shutil.copytree(DOMAIN_VAULT, dest)
    if schema_text is not None:
        (dest / ".octopus-kb" / "domain-schema.yaml").write_text(schema_text, encoding="utf-8")
    else:
        shutil.copy2(EXAMPLE_V2, dest / ".octopus-kb" / "domain-schema.yaml")

    tree_dir = dest / "wiki" / "trees"
    tree_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TREE_FIXTURE, tree_dir / "pump-vibration.md")

    # Add a collision-fixture tree where row id "C1" ALSO equals a cause label "C1",
    # plus an out-of-group scope "PX-900" and duplicate cause labels across distinct row ids.
    (tree_dir / "collision-tree.md").write_text(
        "---\n"
        'title: "Collision Fixture Tree"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Fixture for id/cause collision and repeated cause labels."\n'
        "tags: []\n"
        "entity_type: fault_tree\n"
        "entity_id: FT-COLLIDE\n"
        "---\n"
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| C1 | C1 | SubA |  | std-1 | hot | PX-100 |\n"
        "| R2 | C1 | SubB |  | std-2 | hot | PX-100 |\n"
        "| R3 | C1 | SubB |  | std-3 | cold | PX-900 |\n"
        "| R4 | Bearing Wear | Inner Race |  | std-4 | hot | PX-200 |\n"
        "| R5 | bearing  wear | Outer Race |  | std-5 |  |  |\n",
        encoding="utf-8",
    )

    # Malformed tree page
    (tree_dir / "bad-tree.md").write_text(
        "---\n"
        'title: "Broken Tree"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Malformed tree."\n'
        "tags: []\n"
        "entity_type: fault_tree\n"
        "entity_id: FT-BAD\n"
        "---\n"
        "<!-- octopus:tree -->\n"
        "| Broken |\n"
        "|---|\n",
        encoding="utf-8",
    )
    return dest


def test_graph_step_tree_schema_mirror_matches():
    _load_step_tree_schema()


def test_step_tree_mutually_exclusive_pruning_ruled_out_and_confirmed(tmp_path: Path, capsys):
    vault = _seed_tree_vault(tmp_path / "v2_tree")

    # 1. Resolve by entity_id (FT-501) with --scope PX100 (alias -> px-100):
    #    R2 (PX-200) and R5 (PX-200) pruned; R1 (PX-100), R3 (universal), R4 (PX100), R6 (universal) stay!
    rc = cli_main(
        ["graph", "step-tree", "FT-501", "--vault", str(vault), "--scope", "PX100", "--json"]
    )
    io = capsys.readouterr()
    assert rc == 0
    p = json.loads(io.out)
    _validate_step_tree_payload(p)
    assert p["status"] == "ok"
    assert p["tree_path"] == "wiki/trees/pump-vibration.md"
    assert p["canonical_scope"] == "px-100"
    assert p["remaining_paths"] == 4
    assert [r["id"] for r in p["rows"]["items"]] == ["R1", "R3", "R4", "R6"]
    assert [(g["cause"], g["count"]) for g in p["groups"]] == [
        ("Bearing Wear", 2),
        ("Seal Leakage", 1),
        ("Alignment", 1),
    ]
    assert p["groups"][0]["standards"]["items"] == ["runout <= 0.05 mm", "temp <= 75 C"]

    # 2. Resolve by exact visible vault-relative path + --ruled-out R1 + --confirmed "bearing  wear"
    #    Only R3 survives under PX-100!
    rc2 = cli_main(
        [
            "graph",
            "step-tree",
            "wiki/trees/pump-vibration.md",
            "--vault",
            str(vault),
            "--scope",
            "PX-100",
            "--ruled-out",
            "R1",
            "--confirmed",
            "bearing  wear",
            "--json",
        ]
    )
    p2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    _validate_step_tree_payload(p2)
    assert p2["remaining_paths"] == 1
    assert [r["id"] for r in p2["rows"]["items"]] == ["R3"]

    # 3. Rule out by whole cause cell (normalized): "seal leakage" removes R4 & R5
    rc3 = cli_main(
        [
            "graph",
            "step-tree",
            "Vibration Fault Tree",
            "--vault",
            str(vault),
            "--ruled-out",
            "SEAL  LEAKAGE",
            "--json",
        ]
    )
    p3 = json.loads(capsys.readouterr().out)
    assert rc3 == 0
    _validate_step_tree_payload(p3)
    assert p3["remaining_paths"] == 4
    assert [r["id"] for r in p3["rows"]["items"]] == ["R1", "R2", "R3", "R6"]

    # 4. Text mode runs cleanly
    rc_txt = cli_main(
        ["graph", "step-tree", "FT-501", "--vault", str(vault), "--scope", "PX-100"]
    )
    io_txt = capsys.readouterr()
    assert rc_txt == 0
    assert "remaining_paths=4" in io_txt.out
    assert "group\tBearing Wear\t2\t" in io_txt.out


def test_step_tree_without_scope_aliases_still_prunes_mutually_exclusive_scopes(
    tmp_path: Path, capsys
):
    schema_no_aliases = (
        "version: 2\n"
        "domain: pump_service\n"
        "entity_types:\n"
        "  fault_code: { required_fields: [applies_to] }\n"
        "  repair_guide: { required_fields: [component, fault_mode] }\n"
        "  spec_sheet: {}\n"
        "  fault_tree: {}\n"
        "relation_types:\n"
        "  maps_to: { from: [fault_code], to: [repair_guide], expand: true }\n"
        "  sub_guide: { from: [repair_guide], to: [repair_guide] }\n"
        "  references_spec: { from: [repair_guide], to: [spec_sheet], dangling: warning }\n"
        "mutually_exclusive_scopes:\n"
        "  - [PX-100, PX-200]\n"
        "trees:\n"
        "  fault_tree:\n"
        "    columns: { id: ID, levels: [Level 1, Level 2, Level 3], standard: Standard, condition: Condition, scope: Scope }\n"
        '    max_empty_standard_ratio: "0.5"\n'
    )
    vault = _seed_tree_vault(tmp_path / "no_aliases", schema_text=schema_no_aliases)
    # Query FT-COLLIDE with --scope PX-100: R4 (PX-200, same group) pruned;
    # R1/R2 (PX-100), R3 (PX-900, outside group), R5 (universal) ALL stay!
    rc = cli_main(
        ["graph", "step-tree", "FT-COLLIDE", "--vault", str(vault), "--scope", "PX-100", "--json"]
    )
    p = json.loads(capsys.readouterr().out)
    assert rc == 0
    _validate_step_tree_payload(p)
    assert p["remaining_paths"] == 4
    assert [r["id"] for r in p["rows"]["items"]] == ["C1", "R2", "R3", "R5"]


def test_step_tree_token_validation_collision_contradiction_and_zero_surviving_rows(
    tmp_path: Path, capsys
):
    vault = _seed_tree_vault(tmp_path / "v2_val")

    # 1. ID-only confirmation ("R2" is only a row id, not a cause) -> exit 2!
    rc_id_conf = cli_main(
        ["graph", "step-tree", "FT-COLLIDE", "--vault", str(vault), "--confirmed", "R2", "--json"]
    )
    io_id_conf = capsys.readouterr()
    assert rc_id_conf == 2
    assert io_id_conf.out == ""
    assert "unknown_token" in io_id_conf.err

    # 2. Normalized contradiction: same normalized cause in --ruled-out and --confirmed -> exit 2!
    rc_contra = cli_main(
        [
            "graph",
            "step-tree",
            "FT-COLLIDE",
            "--vault",
            str(vault),
            "--ruled-out",
            "Bearing Wear",
            "--confirmed",
            "  bearing  wear ",
            "--json",
        ]
    )
    io_contra = capsys.readouterr()
    assert rc_contra == 2
    assert io_contra.out == ""
    assert "contradiction" in io_contra.err

    # 3. ID/cause collision ("C1" is BOTH a row id AND a cause label):
    #    ruled-out treats "C1" as row id; confirmed treats "C1" as cause -> NOT a contradiction!
    #    Removes row C1 only; R2 and R3 still carry cause C1 -> 2 remaining paths!
    rc_col = cli_main(
        [
            "graph",
            "step-tree",
            "FT-COLLIDE",
            "--vault",
            str(vault),
            "--ruled-out",
            "C1",
            "--confirmed",
            "C1",
            "--json",
        ]
    )
    p_col = json.loads(capsys.readouterr().out)
    assert rc_col == 0
    _validate_step_tree_payload(p_col)
    assert p_col["remaining_paths"] == 2
    assert [r["id"] for r in p_col["rows"]["items"]] == ["R2", "R3"]

    # 4. Valid selection leaving zero surviving rows (ruling out the only row id with confirmed cause SubA)
    #    is NOT an error: returns exit 0 with remaining_paths == 0!
    rc_zero = cli_main(
        [
            "graph",
            "step-tree",
            "FT-COLLIDE",
            "--vault",
            str(vault),
            "--ruled-out",
            "C1",
            "--confirmed",
            "SubA",
            "--json",
        ]
    )
    p_zero = json.loads(capsys.readouterr().out)
    assert rc_zero == 0
    _validate_step_tree_payload(p_zero)
    assert p_zero["status"] == "ok"
    assert p_zero["remaining_paths"] == 0
    assert p_zero["groups"] == []
    assert p_zero["rows"] == {"items": [], "total": 0, "truncated": False}

    # 5. Unknown token (not matching anything in original tree) -> exit 2!
    rc_unk = cli_main(
        ["graph", "step-tree", "FT-COLLIDE", "--vault", str(vault), "--ruled-out", "NO_SUCH", "--json"]
    )
    io_unk = capsys.readouterr()
    assert rc_unk == 2
    assert io_unk.out == ""

    # 6. First-occurrence display label preserved when casing/spacing differs ("Bearing Wear" vs "bearing  wear")
    rc_grp = cli_main(
        ["graph", "step-tree", "FT-COLLIDE", "--vault", str(vault), "--confirmed", "bearing wear", "--json"]
    )
    p_grp = json.loads(capsys.readouterr().out)
    assert rc_grp == 0
    assert p_grp["remaining_paths"] == 2
    assert [(g["cause"], g["count"]) for g in p_grp["groups"]] == [("Bearing Wear", 2)]

    # 7. Repeated cause labels across distinct row ids count as separate diagnostic paths (R2 & R3 both C1 > SubB)
    rc_rep = cli_main(
        ["graph", "step-tree", "FT-COLLIDE", "--vault", str(vault), "--confirmed", "SubB", "--json"]
    )
    p_rep = json.loads(capsys.readouterr().out)
    assert rc_rep == 0
    assert p_rep["remaining_paths"] == 2
    assert [r["id"] for r in p_rep["rows"]["items"]] == ["R2", "R3"]


def test_step_tree_security_invalid_tree_and_row_limit_and_truncation(tmp_path: Path, capsys):
    vault = _seed_tree_vault(tmp_path / "v2_sec")

    # 1. Arbitrary external path is NEVER opened directly -> not_found (exit 1)
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    rc_ext = cli_main(["graph", "step-tree", str(outside), "--vault", str(vault), "--json"])
    p_ext = json.loads(capsys.readouterr().out)
    assert rc_ext == 1
    assert p_ext["status"] == "not_found"

    # 2. Malformed tree page -> exit 2
    rc_bad = cli_main(["graph", "step-tree", "FT-BAD", "--vault", str(vault), "--json"])
    io_bad = capsys.readouterr()
    assert rc_bad == 2
    assert io_bad.out == ""

    # 3. Non-tree entity page (FC-101) -> exit 2
    rc_nt = cli_main(["graph", "step-tree", "FC-101", "--vault", str(vault), "--json"])
    io_nt = capsys.readouterr()
    assert rc_nt == 2
    assert io_nt.out == ""

    # 4. Duplicate entity_id (SP-307) -> ambiguous (exit 1)
    rc_dup = cli_main(["graph", "step-tree", "SP-307", "--vault", str(vault), "--json"])
    p_dup = json.loads(capsys.readouterr().out)
    assert rc_dup == 1
    assert p_dup["status"] == "ambiguous"
    assert p_dup["ambiguous_reason"] == "duplicate_entity_id"

    # 5. Row limit at exact 2,000 (OK, counts complete, details truncated to 200) vs 2,001 (error exit 2)
    schema = load_domain_schema(vault)
    assert schema is not None
    header = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
    )
    rows_2000 = [f"| R{i} | Group{i % 3} | Sub{i} |  | std-{i % 5} |  |  |" for i in range(MAX_TREE_ROWS)]
    page_2000 = PageRecord(
        path="wiki/trees/big.md",
        title="Big Tree",
        body=header + "\n".join(rows_2000) + "\n",
        frontmatter={"entity_type": "fault_tree", "entity_id": "FT-BIG"},
    )
    idx_2000 = build_domain_index([page_2000], schema)
    res_2000 = step_tree(vault, "FT-BIG", index=idx_2000)
    assert res_2000.exit_code == 0
    _validate_step_tree_payload(res_2000.payload)
    assert res_2000.payload["remaining_paths"] == MAX_TREE_ROWS
    assert sum(g["count"] for g in res_2000.payload["groups"]) == MAX_TREE_ROWS
    std_items_used = sum(len(g["standards"]["items"]) for g in res_2000.payload["groups"])
    assert std_items_used + len(res_2000.payload["rows"]["items"]) == MAX_DETAIL_ITEMS
    assert res_2000.payload["rows"]["total"] == MAX_TREE_ROWS
    assert res_2000.payload["rows"]["truncated"] is True

    # 2,001 rows -> invalid_tree / row limit error
    page_2001 = PageRecord(
        path="wiki/trees/over.md",
        title="Over Tree",
        body=header + "\n".join(rows_2000 + ["| R_OVER | Group0 | SubOver |  | std |  |  |"]) + "\n",
        frontmatter={"entity_type": "fault_tree", "entity_id": "FT-OVER"},
    )
    idx_2001 = build_domain_index([page_2001], schema)
    with pytest.raises(GraphQueryError):
        step_tree(vault, "FT-OVER", index=idx_2001)
