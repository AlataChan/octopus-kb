"""Step 2.5: B1 v2 `trees` config validation, fault-tree parser, and domain tree lint."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.domain_index import (
    DomainSchemaError,
    build_domain_index,
    lint_domain_pages,
    load_domain_schema,
)
from octopus_kb_compound.domain_trees import (
    MAX_TREE_CELL_CHARS,
    MAX_TREE_COLUMNS,
    MAX_TREE_CONFLICT_FINDINGS_PER_TREE,
    MAX_TREE_ROWS,
    parse_domain_tree,
)
from octopus_kb_compound.models import PageRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"
EXAMPLE_V2 = REPO_ROOT / "examples" / "domain-schemas" / "pump-service-v2.yaml"
TREE_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "domain_p2" / "pump_fault_tree.md"


def _write_schema(vault: Path, text: str) -> None:
    (vault / ".octopus-kb").mkdir(parents=True, exist_ok=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(text, encoding="utf-8")


def _load_v2_example_schema(tmp_path: Path):
    vault = tmp_path / "schema_holder"
    (vault / ".octopus-kb").mkdir(parents=True)
    shutil.copy2(EXAMPLE_V2, vault / ".octopus-kb" / "domain-schema.yaml")
    schema = load_domain_schema(vault)
    assert schema is not None
    return schema


def _tree_page(path: str, body: str, eid: str = "FT-1") -> PageRecord:
    return PageRecord(
        path=path,
        title="Fault Tree Page",
        body=body,
        frontmatter={"entity_type": "fault_tree", "entity_id": eid, "title": "Fault Tree Page"},
    )


def test_example_v2_schema_with_trees_and_synthetic_fixture_parse_cleanly(tmp_path: Path):
    schema = _load_v2_example_schema(tmp_path)
    assert "fault_tree" in schema.trees
    cfg = schema.trees["fault_tree"]
    assert cfg.columns.id == "ID"
    assert cfg.columns.levels == ("Level 1", "Level 2", "Level 3")
    assert str(cfg.max_empty_standard_ratio) == "0.25"

    # Parse synthetic committed tree fixture
    from octopus_kb_compound.vault import load_page

    vault = tmp_path / "tree_vault"
    shutil.copytree(DOMAIN_VAULT, vault)
    shutil.copy2(EXAMPLE_V2, vault / ".octopus-kb" / "domain-schema.yaml")
    tree_dest = vault / "wiki" / "trees" / "pump-vibration.md"
    tree_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TREE_FIXTURE, tree_dest)

    page = load_page(tree_dest, root=vault)
    parsed = parse_domain_tree(page, schema, "fault_tree")
    assert parsed.has_marker is True
    assert parsed.error is None
    assert parsed.tree is not None
    assert len(parsed.tree.rows) == 6
    # R1 & R2 have disjoint scopes (px-100 vs px-200) -> no conflict
    assert parsed.tree.rows[0].causes == ("Bearing Wear", "Inner Race", "Spalling")
    assert parsed.tree.rows[0].canonical_scope == "px-100"
    assert parsed.tree.rows[1].canonical_scope == "px-200"
    # R3 has trailing empty level & empty scope -> universal (None)
    assert parsed.tree.rows[2].causes == ("Bearing Wear", "Outer Race")
    assert parsed.tree.rows[2].canonical_scope is None
    # R4 uses scope alias PX100 -> canonical px-100, and unescapes \| in Extra Notes without breaking split
    assert parsed.tree.rows[3].canonical_scope == "px-100"
    assert parsed.tree.rows[3].standard == "leak <= 2 drops/min"

    # Zero tree findings on the clean synthetic fixture
    idx = build_domain_index([page], schema)
    assert [f for f in lint_domain_pages([page], idx) if f.code.startswith("DOMAIN_TREE_")] == []


@pytest.mark.parametrize(
    "label,trees_yaml,secret",
    [
        (
            "undeclared_entity_type",
            "trees:\n  SECRET_UNDECLARED:\n    columns: {id: ID, levels: [L1], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: '0.2'\n",
            "SECRET_UNDECLARED",
        ),
        (
            "duplicate_normalized_columns",
            "trees:\n  ft:\n    columns: {id: ID, levels: [' id '], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: '0.2'\n",
            "",
        ),
        (
            "empty_levels",
            "trees:\n  ft:\n    columns: {id: ID, levels: [], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: '0.2'\n",
            "",
        ),
        (
            "ratio_above_one",
            "trees:\n  ft:\n    columns: {id: ID, levels: [L1], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: '1.01'\n",
            "",
        ),
        (
            "ratio_negative",
            "trees:\n  ft:\n    columns: {id: ID, levels: [L1], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: '-0.1'\n",
            "",
        ),
        (
            "ratio_scientific",
            "trees:\n  ft:\n    columns: {id: ID, levels: [L1], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: '1e-1'\n",
            "",
        ),
        (
            "ratio_nan",
            "trees:\n  ft:\n    columns: {id: ID, levels: [L1], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: 'NaN'\n",
            "",
        ),
        (
            "ratio_inf",
            "trees:\n  ft:\n    columns: {id: ID, levels: [L1], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: 'inf'\n",
            "",
        ),
        (
            "blank_column_name",
            "trees:\n  ft:\n    columns: {id: '   ', levels: [L1], standard: S, condition: C, scope: Sc}\n    max_empty_standard_ratio: '0.5'\n",
            "",
        ),
    ],
)
def test_v2_trees_config_validation_rejects_invalid_definitions(
    tmp_path: Path, label: str, trees_yaml: str, secret: str
):
    vault = tmp_path / label
    _write_schema(
        vault,
        "version: 2\ndomain: demo\nentity_types:\n  ft: {}\n" + trees_yaml,
    )
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    msg = str(exc_info.value)
    assert msg and "\n" not in msg
    if secret:
        assert secret not in msg


def test_tree_recognition_respects_code_blocks_and_cell_escaping(tmp_path: Path):
    schema = _load_v2_example_schema(tmp_path)

    # 1. Marker inside top-level ``` or ~~~ fence -> ignored (not a tree, no parse error)
    for fence_open, fence_close in (("```markdown", "```"), ("~~~markdown", "~~~")):
        only_fenced = _tree_page(
            "wiki/fenced.md",
            f"{fence_open}\n<!-- octopus:tree -->\n| bad |\n|---|\n{fence_close}\n",
        )
        res_fenced = parse_domain_tree(only_fenced, schema, "fault_tree")
        assert res_fenced.has_marker is False
        assert res_fenced.error is None

    # 2. Non-blank content (such as a fenced code block) between marker and table -> DOMAIN_TREE_PARSE_ERROR
    intervening = (
        "<!-- octopus:tree -->\n\n"
        "```markdown\n"
        "| Fake |\n"
        "|---|\n"
        "| bad |\n"
        "```\n\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| R1 | Seal |  |  | 1 mm | hot | PX-100 |\n"
    )
    res_intervening = parse_domain_tree(_tree_page("wiki/intervening.md", intervening), schema, "fault_tree")
    assert res_intervening.has_marker is True
    assert res_intervening.tree is None
    assert res_intervening.error == "tree table must directly follow the marker"

    # 3. Direct top-level table after marker: escaped pipes and pipes inside inline code spans do not split cells.
    body = (
        "<!-- octopus:tree -->\n\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| R1 | `a|b` cause | sub \\| detail |  | `<= 1|2` mm | cond \\| 1 | PX-100 |\n"
    )
    res = parse_domain_tree(_tree_page("wiki/code_skip.md", body), schema, "fault_tree")
    assert res.has_marker is True
    assert res.error is None
    assert res.tree is not None
    row = res.tree.rows[0]
    assert row.causes == ("`a|b` cause", "sub | detail")
    assert row.standard == "`<= 1|2` mm"
    assert row.condition == "cond | 1"


@pytest.mark.parametrize(
    "label,body",
    [
        (
            "no_table_after_marker",
            "<!-- octopus:tree -->\nJust prose without any table.\n",
        ),
        (
            "zero_data_rows",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n",
        ),
        (
            "duplicate_scope_column_conflicting_values",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | scope |\n"
            "|---|---|---|---|---|---|---|---|\n"
            "| R1 | Seal | Wear |  | <= 1 mm | hot | PX-100 | PX-200 |\n",
        ),
        (
            "missing_declared_column",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition |\n"
            "|---|---|---|---|---|---|\n"
            "| R1 | Seal | Wear |  | <= 1 mm | hot |\n",
        ),
        (
            "row_column_count_mismatch",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | Seal | Wear |\n",
        ),
        (
            "duplicate_row_id_case_sensitive",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | Seal | Wear |  | <= 1 mm | hot | PX-100 |\n"
            "| R1 | Shaft | Bend |  | <= 2 mm | hot | PX-100 |\n",
        ),
        (
            "blank_row_id",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "|  | Seal | Wear |  | <= 1 mm | hot | PX-100 |\n",
        ),
        (
            "blank_first_level_no_inheritance",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | Seal | Wear |  | <= 1 mm | hot | PX-100 |\n"
            "| R2 |  | Crack |  | <= 2 mm | hot | PX-100 |\n",
        ),
        (
            "interior_level_gap",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | Seal |  | Spall | <= 1 mm | hot | PX-100 |\n",
        ),
    ],
)
def test_malformed_tree_emits_single_parse_error_and_no_other_tree_findings(
    tmp_path: Path, label: str, body: str
):
    schema = _load_v2_example_schema(tmp_path)
    page = _tree_page(f"wiki/{label}.md", body)
    idx = build_domain_index([page], schema)
    tree_findings = [f for f in lint_domain_pages([page], idx) if f.code.startswith("DOMAIN_TREE_")]
    assert len(tree_findings) == 1
    assert tree_findings[0].code == "DOMAIN_TREE_PARSE_ERROR"
    assert tree_findings[0].severity == "error"


def test_tree_case_sensitive_ids_distinct(tmp_path: Path):
    schema = _load_v2_example_schema(tmp_path)
    body = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| r1 | Seal | Wear |  | <= 1 mm | hot | PX-100 |\n"
        "| R1 | Shaft | Bend |  | <= 2 mm | hot | PX-100 |\n"
    )
    res = parse_domain_tree(_tree_page("wiki/cs.md", body), schema, "fault_tree")
    assert res.error is None and res.tree is not None and len(res.tree.rows) == 2


def test_tree_limits_at_exact_max_and_max_plus_one(tmp_path: Path):
    schema = _load_v2_example_schema(tmp_path)
    base_headers = ["ID", "Level 1", "Level 2", "Level 3", "Standard", "Condition", "Scope"]

    # 1. Columns: 30 (7 declared + 23 extra) OK vs 31 (7 + 24 extra) parse error
    for num_extra, expect_ok in ((MAX_TREE_COLUMNS - 7, True), (MAX_TREE_COLUMNS - 6, False)):
        headers = base_headers + [f"Extra{i}" for i in range(num_extra)]
        row = ["R1", "Seal", "", "", "std", "cond", "PX-100"] + ["x"] * num_extra
        body = (
            "<!-- octopus:tree -->\n"
            + "| " + " | ".join(headers) + " |\n"
            + "| " + " | ".join(["---"] * len(headers)) + " |\n"
            + "| " + " | ".join(row) + " |\n"
        )
        res = parse_domain_tree(_tree_page("wiki/cols.md", body), schema, "fault_tree")
        if expect_ok:
            assert res.error is None and res.tree is not None and len(res.tree.columns) == MAX_TREE_COLUMNS
        else:
            assert res.error is not None and res.tree is None

    # 2. Cell length: 2,000 chars OK vs 2,001 chars parse error
    for length, expect_ok in ((MAX_TREE_CELL_CHARS, True), (MAX_TREE_CELL_CHARS + 1, False)):
        body = (
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            f"| R1 | Seal |  |  | {'s' * length} | cond | PX-100 |\n"
        )
        res = parse_domain_tree(_tree_page("wiki/cell.md", body), schema, "fault_tree")
        if expect_ok:
            assert res.error is None and res.tree is not None
        else:
            assert res.error is not None and res.tree is None

    # 3. Rows: 2,000 OK vs 2,001 parse error
    header = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
    )
    rows_2000 = [f"| R{i} | C{i} |  |  | std | cond | PX-100 |" for i in range(MAX_TREE_ROWS)]
    res_ok = parse_domain_tree(
        _tree_page("wiki/rows_ok.md", header + "\n".join(rows_2000) + "\n"),
        schema,
        "fault_tree",
    )
    assert res_ok.error is None and res_ok.tree is not None and len(res_ok.tree.rows) == MAX_TREE_ROWS

    rows_2001 = rows_2000 + ["| R_OVER | C_OVER |  |  | std | cond | PX-100 |"]
    res_over = parse_domain_tree(
        _tree_page("wiki/rows_over.md", header + "\n".join(rows_2001) + "\n"),
        schema,
        "fault_tree",
    )
    assert res_over.error is not None and res_over.tree is None


def test_tree_lint_empty_standard_and_standard_conflict_and_cap_50(tmp_path: Path):
    schema = _load_v2_example_schema(tmp_path)  # max_empty_standard_ratio = 0.25

    # 1. Exact ratio 1/4 == 0.25 -> NO warning; 2/4 == 0.50 > 0.25 -> ONE DOMAIN_TREE_EMPTY_STANDARD warning
    body_ok_ratio = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| R1 | A |  |  |  |  | PX-100 |\n"
        "| R2 | B |  |  | s2 |  | PX-100 |\n"
        "| R3 | C |  |  | s3 |  | PX-100 |\n"
        "| R4 | D |  |  | s4 |  | PX-100 |\n"
    )
    p_ok = _tree_page("wiki/r_ok.md", body_ok_ratio)
    f_ok = lint_domain_pages([p_ok], build_domain_index([p_ok], schema))
    assert not any(f.code == "DOMAIN_TREE_EMPTY_STANDARD" for f in f_ok)

    body_bad_ratio = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| R1 | A |  |  |  |  | PX-100 |\n"
        "| R2 | B |  |  |  |  | PX-100 |\n"
        "| R3 | C |  |  | s3 |  | PX-100 |\n"
        "| R4 | D |  |  | s4 |  | PX-100 |\n"
    )
    p_bad = _tree_page("wiki/r_bad.md", body_bad_ratio)
    f_bad = [f for f in lint_domain_pages([p_bad], build_domain_index([p_bad], schema)) if f.code == "DOMAIN_TREE_EMPTY_STANDARD"]
    assert len(f_bad) == 1 and f_bad[0].severity == "warning"

    # 2. Standard conflict fixtures:
    #    - Disjoint scopes (PX-100 vs PX-200): NO conflict
    #    - Equal standards (universal vs PX-100 both "10 mm"): NO conflict
    #    - Universal vs specific differing ("10 mm" vs "12 mm"): CONFLICT
    #    - Alias overlap (PX100 vs PX-100 differing): CONFLICT
    body_conf = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| R1 | Disjoint |  |  | 10 mm | hot | PX-100 |\n"
        "| R2 | Disjoint |  |  | 20 mm | hot | PX-200 |\n"
        "| R3 | EqualStd |  |  | 10 mm | hot |  |\n"
        "| R4 | EqualStd |  |  | 10 mm | hot | PX-100 |\n"
        "| R5 | UnivConflict |  |  | 10 mm | hot |  |\n"
        "| R6 | UnivConflict |  |  | 12 mm | hot | PX-100 |\n"
        "| R7 | AliasConflict |  |  | 10 mm | hot | PX100 |\n"
        "| R8 | AliasConflict |  |  | 15 mm | hot | PX-100 |\n"
    )
    p_conf = _tree_page("wiki/conf.md", body_conf)
    conf_findings = [
        f
        for f in lint_domain_pages([p_conf], build_domain_index([p_conf], schema))
        if f.code == "DOMAIN_TREE_STANDARD_CONFLICT"
    ]
    assert len(conf_findings) == 2
    assert all(f.severity == "warning" for f in conf_findings)
    msgs = "\n".join(f.message for f in conf_findings)
    assert "UnivConflict" in msgs and "AliasConflict" in msgs
    assert "Disjoint" not in msgs and "EqualStd" not in msgs

    # 3. Conflict cap at 50 per tree with exact omitted count (53 conflicting groups -> 50 findings + "(3 more omitted)")
    many_rows = [
        "<!-- octopus:tree -->",
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |",
        "|---|---|---|---|---|---|---|",
    ]
    for g in range(MAX_TREE_CONFLICT_FINDINGS_PER_TREE + 3):
        many_rows.append(f"| A{g} | Cause{g:03d} |  |  | 1 mm | cond | PX-100 |")
        many_rows.append(f"| B{g} | Cause{g:03d} |  |  | 2 mm | cond | PX-100 |")
    p_many = _tree_page("wiki/many_conf.md", "\n".join(many_rows) + "\n")
    many_findings = [
        f
        for f in lint_domain_pages([p_many], build_domain_index([p_many], schema))
        if f.code == "DOMAIN_TREE_STANDARD_CONFLICT"
    ]
    assert len(many_findings) == MAX_TREE_CONFLICT_FINDINGS_PER_TREE
    assert "(3 more omitted)" in many_findings[0].message


def test_trees_do_not_change_export_graph_or_neighbors_and_cli_lint_composes_them(
    tmp_path: Path, capsys
):
    vault_no_tree = tmp_path / "no_tree"
    shutil.copytree(DOMAIN_VAULT, vault_no_tree)
    shutil.copy2(EXAMPLE_V2, vault_no_tree / ".octopus-kb" / "domain-schema.yaml")

    vault_with_tree = tmp_path / "with_tree"
    shutil.copytree(vault_no_tree, vault_with_tree)

    # Add a fault_tree page WITHOUT tree table vs WITH malformed tree table -> export-graph & neighbors identical!
    base_fm = (
        "---\n"
        'title: "Tree Test Page"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Fault tree."\n'
        "tags: []\n"
        "entity_type: fault_tree\n"
        "entity_id: FT-999\n"
        "---\n"
    )
    (vault_no_tree / "wiki" / "ft999.md").write_text(base_fm + "No table.\n", encoding="utf-8")
    (vault_with_tree / "wiki" / "ft999.md").write_text(
        base_fm + "<!-- octopus:tree -->\n| Broken |\n|---|\n", encoding="utf-8"
    )

    out_a = tmp_path / "graph_a"
    out_b = tmp_path / "graph_b"
    assert cli_main(["export-graph", str(vault_no_tree), "--out", str(out_a)]) == 0
    assert cli_main(["export-graph", str(vault_with_tree), "--out", str(out_b)]) == 0
    capsys.readouterr()

    for fname in ("nodes.json", "edges.json", "manifest.json", "aliases.json"):
        assert (out_a / fname).read_bytes() == (out_b / fname).read_bytes()

    assert cli_main(["neighbors", "wiki/ft999.md", "--vault", str(vault_no_tree), "--json"]) == 0
    nb_a = json.loads(capsys.readouterr().out)
    assert cli_main(["neighbors", "wiki/ft999.md", "--vault", str(vault_with_tree), "--json"]) == 0
    nb_b = json.loads(capsys.readouterr().out)
    # Compare all fields except vault path string in `next`
    nb_a["next"] = []
    nb_b["next"] = []
    assert nb_a == nb_b

    # CLI lint --domain-only reports DOMAIN_TREE_PARSE_ERROR on the malformed tree
    rc = cli_main(["lint", str(vault_with_tree), "--domain-only", "--json"])
    assert rc == 1
    lint_payload = json.loads(capsys.readouterr().out)
    assert any(
        f["code"] == "DOMAIN_TREE_PARSE_ERROR" and f["path"] == "wiki/ft999.md"
        for f in lint_payload["findings"]
    )


def test_duplicate_row_id_error_reports_row_numbers_only_no_cell_echo(tmp_path: Path):
    """Review B4 regression: duplicate row IDs never appear in parser errors or lint findings."""
    schema = _load_v2_example_schema(tmp_path)
    secret_id = "MARKER_SECRET_DUP_ROW_ID"
    body = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        f"| {secret_id} | Seal | Wear |  | <= 1 mm | hot | PX-100 |\n"
        f"| {secret_id} | Shaft | Bend |  | <= 2 mm | hot | PX-100 |\n"
    )
    page = _tree_page("wiki/dup_no_echo.md", body)
    parsed = parse_domain_tree(page, schema, "fault_tree")
    assert parsed.error is not None
    assert secret_id not in parsed.error
    assert "row 2" in parsed.error and "row 1" in parsed.error

    findings = [
        f
        for f in lint_domain_pages([page], build_domain_index([page], schema))
        if f.code == "DOMAIN_TREE_PARSE_ERROR"
    ]
    assert len(findings) == 1
    assert secret_id not in findings[0].message


def test_indented_markdown_code_blocks_excluded_from_tree_recognition_and_tables(tmp_path: Path):
    """Review B5 regression: 4-space and tab indented code blocks are never parsed as fault trees."""
    schema = _load_v2_example_schema(tmp_path)

    # 1. Indented example alone (4 spaces after blank line) -> has_marker is False!
    indented_alone = (
        "Documentation example:\n\n"
        "    <!-- octopus:tree -->\n"
        "    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "    |---|---|---|---|---|---|---|\n"
        "    | EX1 | Example | Sub |  | 1 mm |  | PX-100 |\n"
    )
    p_alone = _tree_page("wiki/indented_alone.md", indented_alone)
    res_alone = parse_domain_tree(p_alone, schema, "fault_tree")
    assert res_alone.has_marker is False
    assert res_alone.tree is None
    assert res_alone.error is None

    # Tab-indented example alone -> also ignored
    tab_alone = (
        "Tab example:\n\n"
        "\t<!-- octopus:tree -->\n"
        "\t| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "\t|---|---|---|---|---|---|---|\n"
        "\t| EX1 | Example | Sub |  | 1 mm |  | PX-100 |\n"
    )
    res_tab = parse_domain_tree(_tree_page("wiki/tab_alone.md", tab_alone), schema, "fault_tree")
    assert res_tab.has_marker is False

    # 2. Indented example BEFORE a real top-level tree -> indented example ignored, real tree parsed!
    indented_before_real = (
        "Example syntax:\n\n"
        "    <!-- octopus:tree -->\n\n"
        "    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "    |---|---|---|---|---|---|---|\n"
        "    | EX1 | FakeCause |  |  | fake |  | PX-100 |\n\n"
        "Real diagnostic tree:\n\n"
        "<!-- octopus:tree -->\n\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| REAL1 | Bearing Wear |  |  | <= 0.05 mm | hot | PX-100 |\n"
    )
    res_real = parse_domain_tree(
        _tree_page("wiki/indented_before_real.md", indented_before_real),
        schema,
        "fault_tree",
    )
    assert res_real.has_marker is True
    assert res_real.error is None
    assert res_real.tree is not None
    assert [r.row_id for r in res_real.tree.rows] == ["REAL1"]

    # 3. Indented table directly after a qualifying top-level marker -> DOMAIN_TREE_PARSE_ERROR
    indented_after_marker = (
        "<!-- octopus:tree -->\n\n"
        "    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "    |---|---|---|---|---|---|---|\n"
        "    | EX2 | AlsoIndented |  |  | fake2 |  | PX-100 |\n"
    )
    res_bad = parse_domain_tree(
        _tree_page("wiki/indented_after_marker.md", indented_after_marker),
        schema,
        "fault_tree",
    )
    assert res_bad.has_marker is True
    assert res_bad.tree is None
    assert res_bad.error == "tree table must directly follow the marker"


def test_empty_standard_ratio_exact_integer_comparison_and_separator_cell_limit(tmp_path: Path):
    """Review N1 & N2 regressions: exact rational ratio comparison (0.333...) and 2,000-char separator cap."""
    # N1: 2 empty standards out of 6 (1/3) vs threshold 0.33333333333333333333333333333 (29 threes < 1/3)
    vault_n1 = tmp_path / "n1_vault"
    _write_schema(
        vault_n1,
        "version: 2\n"
        "domain: demo\n"
        "entity_types:\n"
        "  fault_tree: {}\n"
        "trees:\n"
        "  fault_tree:\n"
        "    columns: { id: ID, levels: [Level 1], standard: Standard, condition: Condition, scope: Scope }\n"
        '    max_empty_standard_ratio: "0.33333333333333333333333333333"\n',
    )
    schema_lt = load_domain_schema(vault_n1)
    assert schema_lt is not None

    body_2_of_6 = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|\n"
        "| R1 | C1 |  |  |  |\n"
        "| R2 | C2 |  |  |  |\n"
        "| R3 | C3 | s3 |  |  |\n"
        "| R4 | C4 | s4 |  |  |\n"
        "| R5 | C5 | s5 |  |  |\n"
        "| R6 | C6 | s6 |  |  |\n"
    )
    page_n1 = _tree_page("wiki/n1.md", body_2_of_6)
    findings_lt = [
        f
        for f in lint_domain_pages([page_n1], build_domain_index([page_n1], schema_lt))
        if f.code == "DOMAIN_TREE_EMPTY_STANDARD"
    ]
    assert len(findings_lt) == 1

    # Slightly above 1/3 -> must NOT emit warning
    vault_n1_gt = tmp_path / "n1_gt_vault"
    _write_schema(
        vault_n1_gt,
        "version: 2\n"
        "domain: demo\n"
        "entity_types:\n"
        "  fault_tree: {}\n"
        "trees:\n"
        "  fault_tree:\n"
        "    columns: { id: ID, levels: [Level 1], standard: Standard, condition: Condition, scope: Scope }\n"
        '    max_empty_standard_ratio: "0.33333333333333333333333333334"\n',
    )
    schema_gt = load_domain_schema(vault_n1_gt)
    assert schema_gt is not None
    findings_gt = [
        f
        for f in lint_domain_pages([page_n1], build_domain_index([page_n1], schema_gt))
        if f.code == "DOMAIN_TREE_EMPTY_STANDARD"
    ]
    assert findings_gt == []

    # N2: separator row cell length 2,000 OK vs 2,001 rejected
    schema = _load_v2_example_schema(tmp_path)
    for sep_len, expect_ok in ((MAX_TREE_CELL_CHARS, True), (MAX_TREE_CELL_CHARS + 1, False)):
        body_sep = (
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            f"|{'-' * sep_len}|---|---|---|---|---|---|\n"
            "| R1 | Seal |  |  | 1 mm | hot | PX-100 |\n"
        )
        res_sep = parse_domain_tree(_tree_page("wiki/sep.md", body_sep), schema, "fault_tree")
        if expect_ok:
            assert res_sep.error is None and res_sep.tree is not None
        else:
            assert res_sep.error is not None and res_sep.tree is None
            assert "separator" in res_sep.error


def test_container_fenced_code_blocks_in_lists_excluded_from_trees_and_step_tree(tmp_path: Path):
    """Review B7 regression: fenced code blocks opened on bullet/ordered list lines are never parsed as trees."""
    from octopus_kb_compound.graph_query import GraphQueryError, step_tree

    schema = _load_v2_example_schema(tmp_path)

    sample_tree_lines = [
        "<!-- octopus:tree -->",
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |",
        "|---|---|---|---|---|---|---|",
        "| R1 | Seal | Face Wear |  | <= 1 mm | hot | PX-100 |",
        "| R2 | Bearing | Clearance |  | <= 0.1 mm | cold | PX-200 |",
    ]
    real_tree_block = (
        "\n\nReal diagnostic tree:\n\n"
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| ACTUAL | Real Cause | Sub |  | <= 0.05 mm | run | PX-100 |\n"
    )

    def _wrap_in_list_fence(prefix: str, indent: str, fence_open: str, fence_close: str) -> str:
        inner = "\n".join(f"{indent}{ln}" for ln in sample_tree_lines)
        return f"{prefix}{fence_open}\n{inner}\n{indent}{fence_close}\n"

    cases = [
        ("bullet_tilde", _wrap_in_list_fence("- ", "  ", "~~~markdown", "~~~")),
        ("ordered_tilde", _wrap_in_list_fence("1. ", "   ", "~~~markdown", "~~~")),
        ("bullet_backtick3", _wrap_in_list_fence("- ", "  ", "```", "```")),
        ("bullet_backtick4_space", _wrap_in_list_fence("- ", "  ", "```` ", "````")),
        ("ordered_paren_backtick", _wrap_in_list_fence("1) ", "   ", "```markdown", "```")),
        (
            "blockquote_bullet_tilde",
            "> - ~~~markdown\n"
            + "\n".join(f">   {ln}" for ln in sample_tree_lines)
            + "\n>   ~~~\n",
        ),
        (
            "list_continuation_tilde",
            "1. Documentation example:\n\n   ~~~markdown\n"
            + "\n".join(f"   {ln}" for ln in sample_tree_lines)
            + "\n   ~~~\n",
        ),
    ]

    vault = tmp_path / "b7_vault"
    shutil.copytree(DOMAIN_VAULT, vault)
    shutil.copy2(EXAMPLE_V2, vault / ".octopus-kb" / "domain-schema.yaml")
    (vault / "wiki" / "trees").mkdir(parents=True, exist_ok=True)

    for idx, (name, example_md) in enumerate(cases):
        # 1. Example alone must NOT be recognized as a tree
        alone_page = _tree_page(f"wiki/trees/alone_{name}.md", example_md)
        parsed_alone = parse_domain_tree(alone_page, schema, "fault_tree")
        assert parsed_alone.has_marker is False, f"{name} alone falsely recognized as tree"
        assert parsed_alone.tree is None
        assert parsed_alone.error is None

        # 2. Example preceding a real one-row tree must parse ONLY the real tree
        combined_md = example_md + real_tree_block
        combined_page = _tree_page(f"wiki/trees/real_{name}.md", combined_md)
        parsed_real = parse_domain_tree(combined_page, schema, "fault_tree")
        assert parsed_real.has_marker is True, f"{name} before real tree missed real marker"
        assert parsed_real.error is None
        assert parsed_real.tree is not None
        assert [r.row_id for r in parsed_real.tree.rows] == ["ACTUAL"]

        # 3. Verify step_tree behavior end-to-end on the vault
        alone_id = f"FT-B7-ALONE-{idx}"
        real_id = f"FT-B7-REAL-{idx}"
        (vault / "wiki" / "trees" / f"alone_{name}.md").write_text(
            "---\n"
            f'title: "Alone {name}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Fenced list example only."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {alone_id}\n"
            "---\n"
            + example_md,
            encoding="utf-8",
        )
        (vault / "wiki" / "trees" / f"real_{name}.md").write_text(
            "---\n"
            f'title: "Real {name}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Fenced list example followed by real tree."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {real_id}\n"
            "---\n"
            + combined_md,
            encoding="utf-8",
        )

    for idx, (name, _) in enumerate(cases):
        with pytest.raises(GraphQueryError) as exc_info:
            step_tree(vault, f"FT-B7-ALONE-{idx}")
        assert "invalid_tree" in str(exc_info.value)
        assert "R1" not in str(exc_info.value)

        res = step_tree(vault, f"FT-B7-REAL-{idx}")
        assert res.exit_code == 0, f"{name} real step_tree failed"
        assert res.payload["remaining_paths"] == 1
        assert [row["id"] for row in res.payload["rows"]["items"]] == ["ACTUAL"]

    assert cli_main(["graph", "step-tree", "FT-B7-ALONE-0", "--vault", str(vault)]) == 2

    # Non-blank list-fenced block between a qualifying marker and table -> DOMAIN_TREE_PARSE_ERROR
    table_fenced_md = (
        "<!-- octopus:tree -->\n\n"
        "- ~~~markdown\n"
        "  | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "  |---|---|---|---|---|---|---|\n"
        "  | FAKE | Fake |  |  | 1 mm |  | PX-100 |\n"
        "  ~~~\n\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| ACTUAL | Real |  |  | 2 mm |  | PX-100 |\n"
    )
    parsed_tbl = parse_domain_tree(_tree_page("wiki/trees/tbl_fence.md", table_fenced_md), schema, "fault_tree")
    assert parsed_tbl.has_marker is True
    assert parsed_tbl.tree is None
    assert parsed_tbl.error == "tree table must directly follow the marker"


def test_b10_ordered_list_fence_after_setext_heading_refdef_and_blocks(tmp_path: Path, capsys):
    """Review B10 regression: Setext headings, ref defs, and block ends let `2. ~~~markdown` open a fence."""
    from octopus_kb_compound.graph_query import GraphQueryError, step_tree

    schema = _load_v2_example_schema(tmp_path)
    fixture_tree_lines = [
        "<!-- octopus:tree -->",
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |",
        "|---|---|---|---|---|---|---|---|",
        "| R1 | Seal | Face |  | <= 1 mm | hot | PX-100 | n1 |",
        "| R2 | Seal | Ring |  | <= 2 mm | hot | PX-200 | n2 |",
        "| R3 | Bearing | Race |  | <= 0.1 mm | cold |  | n3 |",
        "| R4 | Shaft | Bend |  | <= 0.2 mm | run | PX-200 | n4 |",
        "| R5 | Impeller | Wear |  | <= 0.5 mm | run | PX-100 | n5 |",
        "| R6 | Housing | Crack |  | none | run |  | n6 |",
    ]
    ordered_fenced_example = (
        "2. ~~~markdown\n"
        + "\n".join(f"   {ln}" for ln in fixture_tree_lines)
        + "\n   ~~~\n"
    )
    genuine_tree = (
        "\n<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| ACTUAL | Genuine Cause | Check |  | <= 0.05 mm | run | PX-100 | real |\n"
    )

    prefixes = [
        ("setext_eq", "Example\n===\n"),
        ("setext_dash", "Example\n-\n"),
        ("setext_multiline", "Example\nHeading\n---\n"),
        ("refdef_simple", "[ref]: https://example.com\n"),
        ("refdef_titled", '[ref]: https://example.com "Example"\n'),
        ("refdef_multiline", '[ref]:\n  https://example.com\n  "Title"\n'),
        ("atx_heading", "## Example\n"),
        ("thematic_break", "***\n"),
        ("html_comment_multiline", "<!--\ncomment\n-->\n"),
    ]

    vault = tmp_path / "b10_vault"
    shutil.copytree(DOMAIN_VAULT, vault)
    shutil.copy2(EXAMPLE_V2, vault / ".octopus-kb" / "domain-schema.yaml")
    (vault / "wiki" / "trees").mkdir(parents=True, exist_ok=True)

    for idx, (name, pre) in enumerate(prefixes):
        alone_md = pre + ordered_fenced_example
        combined_md = alone_md + genuine_tree

        # Parser check: alone -> not a tree
        p_alone = parse_domain_tree(_tree_page(f"wiki/trees/b10_a_{name}.md", alone_md), schema, "fault_tree")
        assert p_alone.has_marker is False, f"{name} alone falsely parsed as tree"
        assert p_alone.tree is None and p_alone.error is None

        # Parser check: combined -> only ACTUAL
        p_comb = parse_domain_tree(_tree_page(f"wiki/trees/b10_c_{name}.md", combined_md), schema, "fault_tree")
        assert p_comb.has_marker is True and p_comb.error is None and p_comb.tree is not None
        assert [r.row_id for r in p_comb.tree.rows] == ["ACTUAL"]

        (vault / "wiki" / "trees" / f"b10_a_{name}.md").write_text(
            "---\n"
            f'title: "B10 Alone {name}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "B10 alone."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: FT-B10-A-{idx}\n"
            "---\n"
            + alone_md,
            encoding="utf-8",
        )
        (vault / "wiki" / "trees" / f"b10_c_{name}.md").write_text(
            "---\n"
            f'title: "B10 Combined {name}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "B10 combined."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: FT-B10-C-{idx}\n"
            "---\n"
            + combined_md,
            encoding="utf-8",
        )

    for idx, (name, _) in enumerate(prefixes):
        with pytest.raises(GraphQueryError, match="invalid_tree"):
            step_tree(vault, f"FT-B10-A-{idx}")

        rc_alone = cli_main(["graph", "step-tree", f"FT-B10-A-{idx}", "--vault", str(vault), "--json"])
        capsys.readouterr()
        assert rc_alone == 2, f"CLI alone failed for {name}"

        rc_comb = cli_main(["graph", "step-tree", f"FT-B10-C-{idx}", "--vault", str(vault), "--json"])
        out_comb = json.loads(capsys.readouterr().out)
        assert rc_comb == 0
        assert out_comb["remaining_paths"] == 1
        assert [row["id"] for row in out_comb["rows"]["items"]] == ["ACTUAL"]

        # With exclusive scope PX-200 -> zero remaining paths (ACTUAL is PX-100 only)
        rc_px200 = cli_main(
            [
                "graph",
                "step-tree",
                f"FT-B10-C-{idx}",
                "--vault",
                str(vault),
                "--scope",
                "PX-200",
                "--json",
            ]
        )
        out_px200 = json.loads(capsys.readouterr().out)
        assert rc_px200 == 0
        assert out_px200["remaining_paths"] == 0


def test_b11_escaped_backticks_do_not_merge_columns_and_preserve_inline_code_pipes(
    tmp_path: Path, capsys
):
    """Review B11 regression: escaped backticks do not open code spans; malformed 9-col row rejected."""
    schema = _load_v2_example_schema(tmp_path)

    header = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "|---|---|---|---|---|---|---|---|\n"
    )
    # 1. Valid 8-column row with escaped backticks in adjacent cells
    valid_8col = header + "| R1 | Wear | Race |  | literal \\` | hot \\` run | PX-100 | note |\n"
    res_8 = parse_domain_tree(_tree_page("wiki/b11_8col.md", valid_8col), schema, "fault_tree")
    assert res_8.error is None and res_8.tree is not None
    assert len(res_8.tree.rows) == 1
    row = res_8.tree.rows[0]
    assert row.row_id == "R1"
    assert row.standard == r"literal \`"
    assert row.condition == r"hot \` run"
    assert row.scope == "PX-100"
    assert row.canonical_scope == "px-100"

    # 2. Malformed 9-column variant MUST fail with DOMAIN_TREE_PARSE_ERROR
    bad_9col = header + "| R1 | Wear | Race |  | literal \\` | hot \\` run | PX-100 | PX-200 | note |\n"
    p_bad9 = _tree_page("wiki/b11_9col.md", bad_9col)
    res_9 = parse_domain_tree(p_bad9, schema, "fault_tree")
    assert res_9.error is not None and res_9.tree is None
    assert "9 columns" in res_9.error
    lint_9 = lint_domain_pages([p_bad9], build_domain_index([p_bad9], schema))
    assert any(f.code == "DOMAIN_TREE_PARSE_ERROR" for f in lint_9)

    # 3. Genuine inline code spans (including escaped backslash before backtick, backslash before closing tick,
    #    and escaped first tick before unescaped opener) still protect interior pipes
    genuine_inline = (
        header
        + "| R1 | Wear | Race |  | `a | b` | `c | d\\` | PX-100 | note |\n"
        + "| R2 | Shaft | Bend |  | \\\\`x | y` | \\``p | q` | PX-200 | note |\n"
    )
    res_inline = parse_domain_tree(_tree_page("wiki/b11_inline.md", genuine_inline), schema, "fault_tree")
    assert res_inline.error is None and res_inline.tree is not None
    assert [r.row_id for r in res_inline.tree.rows] == ["R1", "R2"]
    assert res_inline.tree.rows[0].standard == "`a | b`"
    assert res_inline.tree.rows[0].condition == "`c | d\\`"
    assert res_inline.tree.rows[1].standard == "\\\\`x | y`"
    assert res_inline.tree.rows[1].condition == "\\``p | q`"

    # 4. End-to-end CLI step-tree checks on 8-col, 9-col, and genuine inline-code tables
    vault = tmp_path / "b11_vault"
    shutil.copytree(DOMAIN_VAULT, vault)
    shutil.copy2(EXAMPLE_V2, vault / ".octopus-kb" / "domain-schema.yaml")
    (vault / "wiki" / "trees").mkdir(parents=True, exist_ok=True)
    for eid, fname, body in (
        ("FT-B11-8COL", "b11_8.md", valid_8col),
        ("FT-B11-9COL", "b11_9.md", bad_9col),
        ("FT-B11-INLINE", "b11_in.md", genuine_inline),
    ):
        (vault / "wiki" / "trees" / fname).write_text(
            "---\n"
            f'title: "{eid}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "B11 test."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {eid}\n"
            "---\n"
            + body,
            encoding="utf-8",
        )

    assert cli_main(["graph", "step-tree", "FT-B11-8COL", "--vault", str(vault), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["remaining_paths"] == 1
    assert cli_main(["graph", "step-tree", "FT-B11-8COL", "--vault", str(vault), "--scope", "PX-100", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["remaining_paths"] == 1
    assert cli_main(["graph", "step-tree", "FT-B11-8COL", "--vault", str(vault), "--scope", "PX-200", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["remaining_paths"] == 0

    for extra_args in ([], ["--scope", "PX-100"], ["--scope", "PX-200"]):
        rc9 = cli_main(["graph", "step-tree", "FT-B11-9COL", "--vault", str(vault), *extra_args, "--json"])
        capsys.readouterr()
        assert rc9 == 2

    assert cli_main(["graph", "step-tree", "FT-B11-INLINE", "--vault", str(vault), "--scope", "PX-100", "--json"]) == 0
    out_in_100 = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in out_in_100["rows"]["items"]] == ["R1"]
    assert cli_main(["graph", "step-tree", "FT-B11-INLINE", "--vault", str(vault), "--scope", "PX-200", "--json"]) == 0
    out_in_200 = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in out_in_200["rows"]["items"]] == ["R2"]


def test_top_level_tree_contract_b12_b13_html_blocks_fail_loud_and_newlines(tmp_path: Path, capsys):
    """Round-4 top-level recognition contract: B12, B13, list/quote/indented exclusions, HTML blocks, fail-loud, CRLF/CR."""
    schema = _load_v2_example_schema(tmp_path)

    six_rows = [
        "<!-- octopus:tree -->",
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |",
        "|---|---|---|---|---|---|---|---|",
        "| R1 | Seal | Face |  | <= 1 mm | hot | PX-100 | n1 |",
        "| R2 | Seal | Ring |  | <= 2 mm | hot | PX-200 | n2 |",
        "| R3 | Bearing | Race |  | <= 0.1 mm | cold |  | n3 |",
        "| R4 | Shaft | Bend |  | <= 0.2 mm | run | PX-200 | n4 |",
        "| R5 | Impeller | Wear |  | <= 0.5 mm | run | PX-100 | n5 |",
        "| R6 | Housing | Crack |  | none | run |  | n6 |",
    ]
    genuine_actual = (
        "\n<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| ACTUAL | Genuine Cause | Check |  | <= 0.05 mm | run | PX-100 | real |\n"
    )

    # 1. Non-top-level markers/tables (list items, blockquotes, 1-3 spaces, 4+ spaces, tab, B13) -> no tree, no lint finding
    non_top_level_cases = [
        ("indent_1", " <!-- octopus:tree -->\n | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n |---|---|---|---|---|---|---|\n | R1 | A |  |  | 1 |  | PX-100 |\n"),
        ("indent_2", "  <!-- octopus:tree -->\n  | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n  |---|---|---|---|---|---|---|\n  | R1 | A |  |  | 1 |  | PX-100 |\n"),
        ("indent_3", "   <!-- octopus:tree -->\n   | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n   |---|---|---|---|---|---|---|\n   | R1 | A |  |  | 1 |  | PX-100 |\n"),
        ("indent_4", "    <!-- octopus:tree -->\n    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n    |---|---|---|---|---|---|---|\n    | R1 | A |  |  | 1 |  | PX-100 |\n"),
        ("indent_tab", "\t<!-- octopus:tree -->\n\t| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n\t|---|---|---|---|---|---|---|\n\t| R1 | A |  |  | 1 |  | PX-100 |\n"),
        ("blockquote", "> <!-- octopus:tree -->\n> | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n> |---|---|---|---|---|---|---|\n> | R1 | A |  |  | 1 |  | PX-100 |\n"),
        ("bullet_inline", "- <!-- octopus:tree -->\n  | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n  |---|---|---|---|---|---|---|\n  | R1 | A |  |  | 1 |  | PX-100 |\n"),
        (
            "b13_list_3space_mixed_4space",
            "1. Diagnostics\n\n"
            "   <!-- octopus:tree -->\n\n"
            "   | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Extra Notes |\n"
            "   |---|---|---|---|---|---|---|---|\n"
            "   | R1 | Wear | Race | | 1 mm | hot | PX-100 | first |\n"
            "    | R1 | Wear | Race | | 2 mm | hot | PX-200 | dup |\n",
        ),
        (
            "b13_list_10_4space",
            "10. Diagnostics\n\n"
            "    <!-- octopus:tree -->\n\n"
            "    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "    |---|---|---|---|---|---|---|\n"
            "    | R1 | Wear | Race | | 1 mm | hot | PX-100 |\n",
        ),
    ]
    for name, body in non_top_level_cases:
        p = _tree_page(f"wiki/non_top_{name}.md", body)
        parsed = parse_domain_tree(p, schema, "fault_tree")
        assert parsed.has_marker is False, f"{name} unexpectedly recognized as tree"
        assert parsed.tree is None and parsed.error is None
        assert [f for f in lint_domain_pages([p], build_domain_index([p], schema)) if f.code.startswith("DOMAIN_TREE_")] == []

    # 2. Top-level HTML blocks types 1-5 (<!-- -->, <pre>, <script>, <style>, <textarea>, <? ?>, <!X >, <![CDATA[ ]]>) -> ignored
    html_block_cases = [
        ("html_comment", "<!--\n<!-- octopus:tree -->\n| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n|---|---|---|---|---|---|---|\n| R1 | A |  |  | 1 |  | PX-100 |\n-->\n"),
        ("pre_block", "<pre>\n\n<!-- octopus:tree -->\n| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n|---|---|---|---|---|---|---|\n| R1 | A |  |  | 1 |  | PX-100 |\n</pre>\n"),
        ("script_block", "<script>\n<!-- octopus:tree -->\n</script>\n"),
        ("style_block", "<style>\n<!-- octopus:tree -->\n</style>\n"),
        ("textarea_block", "<textarea>\n<!-- octopus:tree -->\n</textarea>\n"),
        ("pi_block", "<?xml\n\n<!-- octopus:tree -->\n?>\n"),
        ("decl_block", "<!DOCTYPE\n\n<!-- octopus:tree -->\n>\n"),
        ("cdata_block", "<![CDATA[\n\n<!-- octopus:tree -->\n]]>\n"),
    ]
    for name, body in html_block_cases:
        p = _tree_page(f"wiki/html_{name}.md", body)
        parsed = parse_domain_tree(p, schema, "fault_tree")
        assert parsed.has_marker is False, f"{name} leaked marker from HTML block"
        # Same HTML block followed by a blank line + real tree -> parses ONLY ACTUAL
        parsed_after = parse_domain_tree(_tree_page(f"wiki/html_after_{name}.md", body + genuine_actual), schema, "fault_tree")
        assert parsed_after.has_marker is True and parsed_after.error is None and parsed_after.tree is not None
        assert [r.row_id for r in parsed_after.tree.rows] == ["ACTUAL"]

    # 3. Marker not preceded by a blank line -> not a marker; later qualifying marker counts; trailing spaces/tabs allowed
    no_blank_above = (
        "Paragraph directly above.\n"
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| FAKE | A |  |  | 1 |  | PX-100 |\n"
    )
    assert parse_domain_tree(_tree_page("wiki/no_blank.md", no_blank_above), schema, "fault_tree").has_marker is False
    with_later_qualifying = (
        no_blank_above
        + "\n<!-- octopus:tree -->   \t \n"
        + "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        + "|---|---|---|---|---|---|---|\n"
        + "| ACTUAL | Real |  |  | 2 |  | PX-100 |\n"
    )
    res_later = parse_domain_tree(_tree_page("wiki/later_marker.md", with_later_qualifying), schema, "fault_tree")
    assert res_later.error is None and res_later.tree is not None
    assert [r.row_id for r in res_later.tree.rows] == ["ACTUAL"]

    # 4. Text between marker & table, row without leading |, row with leading space -> DOMAIN_TREE_PARSE_ERROR; blank line ends cleanly
    fail_loud_cases = [
        (
            "text_between_marker_and_table",
            "<!-- octopus:tree -->\n\nIntro paragraph before table.\n\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | A |  |  | 1 |  | PX-100 |\n",
            "tree table must directly follow the marker",
        ),
        (
            "row_with_leading_space",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | A |  |  | 1 |  | PX-100 |\n"
            " | R2 | B |  |  | 2 |  | PX-200 |\n",
            "column 0",
        ),
        (
            "row_without_leading_pipe",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | A |  |  | 1 |  | PX-100 |\n"
            "R2 | B |  |  | 2 |  | PX-200 |\n",
            "column 0",
        ),
        (
            "prose_without_blank_line_after_table",
            "<!-- octopus:tree -->\n"
            "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
            "|---|---|---|---|---|---|---|\n"
            "| R1 | A |  |  | 1 |  | PX-100 |\n"
            "Trailing note without blank line.\n",
            "column 0",
        ),
    ]
    for name, body, expected_msg in fail_loud_cases:
        p = _tree_page(f"wiki/fail_{name}.md", body)
        res = parse_domain_tree(p, schema, "fault_tree")
        assert res.has_marker is True and res.tree is None and res.error is not None
        assert expected_msg in res.error
        lint_f = [f for f in lint_domain_pages([p], build_domain_index([p], schema)) if f.code.startswith("DOMAIN_TREE_")]
        assert len(lint_f) == 1 and lint_f[0].code == "DOMAIN_TREE_PARSE_ERROR"

    # Blank line cleanly ends table before prose or another table
    blank_terminated = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| R1 | A |  |  | 1 |  | PX-100 |\n\n"
        "Following prose after blank line.\n"
    )
    res_term = parse_domain_tree(_tree_page("wiki/blank_end.md", blank_terminated), schema, "fault_tree")
    assert res_term.error is None and res_term.tree is not None
    assert [r.row_id for r in res_term.tree.rows] == ["R1"]

    # 5. CRLF and CR-only bodies parse identically
    for label, nl in (("crlf", "\r\n"), ("cr_only", "\r")):
        nl_body = (
            f"Intro.{nl}{nl}"
            f"<!-- octopus:tree -->{nl}{nl}"
            f"| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |{nl}"
            f"|---|---|---|---|---|---|---|{nl}"
            f"| R1 | Bearing | Race |  | <= 1 mm | hot | PX-100 |{nl}{nl}"
            f"Footer note.{nl}"
        )
        res_nl = parse_domain_tree(_tree_page(f"wiki/{label}.md", nl_body), schema, "fault_tree")
        assert res_nl.error is None and res_nl.tree is not None, f"{label} failed"
        assert [r.row_id for r in res_nl.tree.rows] == ["R1"]

    # 6. B12 lazy list continuation (including duplicate row IDs inside example) + B13 CLI end-to-end
    b12_example = (
        "1. Read the sample\n"
        "before proceeding.\n"
        "2. ~~~markdown\n"
        + "\n".join(f"   {ln}" for ln in six_rows)
        + "\n   ~~~\n"
    )
    b12_dup_example = b12_example.replace("| R2 |", "| R1 |")

    vault = tmp_path / "r4_vault"
    shutil.copytree(DOMAIN_VAULT, vault)
    shutil.copy2(EXAMPLE_V2, vault / ".octopus-kb" / "domain-schema.yaml")
    (vault / "wiki" / "trees").mkdir(parents=True, exist_ok=True)
    for eid, fname, body in (
        ("FT-B12-ALONE", "b12_alone.md", b12_example),
        ("FT-B12-DUP-ALONE", "b12_dup_alone.md", b12_dup_example),
        ("FT-B12-COMB", "b12_comb.md", b12_example + genuine_actual),
        ("FT-B12-DUP-COMB", "b12_dup_comb.md", b12_dup_example + genuine_actual),
        ("FT-B13-LIST", "b13_list.md", non_top_level_cases[-2][1]),
        ("FT-QUOTE-LIST", "quote_tree.md", non_top_level_cases[5][1]),
    ):
        (vault / "wiki" / "trees" / fname).write_text(
            "---\n"
            f'title: "{eid}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Round 4 regression."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {eid}\n"
            "---\n"
            + body,
            encoding="utf-8",
        )

    # Standalone B12 (with or without dup IDs), B13 list-nested, and blockquote -> CLI exit 2, zero tree lint findings
    for eid in ("FT-B12-ALONE", "FT-B12-DUP-ALONE", "FT-B13-LIST", "FT-QUOTE-LIST"):
        rc = cli_main(["graph", "step-tree", eid, "--vault", str(vault), "--json"])
        capsys.readouterr()
        assert rc == 2, f"{eid} expected exit 2"

    # Combined B12 (including dup IDs inside the list-fenced example) -> ONLY ACTUAL; scope PX-200 -> 0 paths
    for eid in ("FT-B12-COMB", "FT-B12-DUP-COMB"):
        assert cli_main(["graph", "step-tree", eid, "--vault", str(vault), "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["remaining_paths"] == 1
        assert [r["id"] for r in out["rows"]["items"]] == ["ACTUAL"]

        assert cli_main(["graph", "step-tree", eid, "--vault", str(vault), "--scope", "PX-200", "--json"]) == 0
        out_200 = json.loads(capsys.readouterr().out)
        assert out_200["remaining_paths"] == 0

    # Domain lint emits ZERO tree findings on any of these pages
    rc_lint = cli_main(["lint", str(vault), "--domain-only", "--json"])
    lint_data = json.loads(capsys.readouterr().out)
    assert rc_lint == 0 or not any(f["code"].startswith("DOMAIN_TREE_") for f in lint_data["findings"])
    assert not any(f["code"].startswith("DOMAIN_TREE_") for f in lint_data["findings"])

    # 7. Refined Option C extra regressions:
    #    - top-level ``` fence indented 2 spaces containing a column-0 marker+table -> no tree
    #    - `> ~~~` fence with `>`-prefixed example lines followed by a top-level tree -> only the real tree
    #    - 4-space indented code containing a ``` line followed by a top-level tree -> the real tree
    indented2_fence_col0_marker = (
        "  ```markdown\n"
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| FAKE | Seal |  |  | 1 mm |  | PX-100 |\n"
        "  ```\n"
    )
    res_ind2 = parse_domain_tree(
        _tree_page("wiki/indented2_fence.md", indented2_fence_col0_marker),
        schema,
        "fault_tree",
    )
    assert res_ind2.has_marker is False and res_ind2.tree is None and res_ind2.error is None

    quote_fence_before_real = (
        "> ~~~markdown\n"
        + "\n".join(f"> {ln}" for ln in six_rows)
        + "\n> ~~~\n"
        + genuine_actual
    )
    res_quote_fence = parse_domain_tree(
        _tree_page("wiki/quote_fence_real.md", quote_fence_before_real),
        schema,
        "fault_tree",
    )
    assert res_quote_fence.error is None and res_quote_fence.tree is not None
    assert [r.row_id for r in res_quote_fence.tree.rows] == ["ACTUAL"]

    # Even if a blockquote fence or 4-space indented code block has an unclosed fence line,
    # the first column-0 non-`>` line ends the nested fence and the genuine top-level tree is parsed!
    indented4_fence_before_real = (
        "Indented code example:\n\n"
        "    ```markdown\n"
        "    <!-- octopus:tree -->\n"
        "    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "    |---|---|---|---|---|---|---|\n"
        "    | FAKE | Seal |  |  | 1 mm |  | PX-100 |\n"
        + genuine_actual
    )
    res_ind4_fence = parse_domain_tree(
        _tree_page("wiki/indented4_fence_real.md", indented4_fence_before_real),
        schema,
        "fault_tree",
    )
    assert res_ind4_fence.error is None and res_ind4_fence.tree is not None
    assert [r.row_id for r in res_ind4_fence.tree.rows] == ["ACTUAL"]

    # CLI verification of those three extra cases
    for eid, fname, body in (
        ("FT-IND2-FENCE", "ind2_fence.md", indented2_fence_col0_marker),
        ("FT-QUOTE-FENCE-REAL", "quote_fence_real.md", quote_fence_before_real),
        ("FT-IND4-FENCE-REAL", "ind4_fence_real.md", indented4_fence_before_real),
    ):
        (vault / "wiki" / "trees" / fname).write_text(
            "---\n"
            f'title: "{eid}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Refined Option C regression."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {eid}\n"
            "---\n"
            + body,
            encoding="utf-8",
        )
    assert cli_main(["graph", "step-tree", "FT-IND2-FENCE", "--vault", str(vault), "--json"]) == 2
    capsys.readouterr()
    for eid in ("FT-QUOTE-FENCE-REAL", "FT-IND4-FENCE-REAL"):
        assert cli_main(["graph", "step-tree", eid, "--vault", str(vault), "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["remaining_paths"] == 1
        assert [r["id"] for r in out["rows"]["items"]] == ["ACTUAL"]
