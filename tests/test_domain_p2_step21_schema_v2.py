"""Step 2.1: domain-schema v2 loader, JSON Schema mirror, canonical_scope, and v2 variant overlap."""

from __future__ import annotations

import importlib.resources as resources
import json
import shutil
from pathlib import Path

import pytest

from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.domain_index import (
    DomainSchemaError,
    MAX_ERROR_CHARS,
    build_domain_index,
    canonical_scope,
    lint_domain_pages,
    load_domain_schema,
)
from octopus_kb_compound.models import PageRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"
EXAMPLE_V2 = REPO_ROOT / "examples" / "domain-schemas" / "pump-service-v2.yaml"


def _write_schema(vault: Path, content: str) -> Path:
    ctrl = vault / ".octopus-kb"
    ctrl.mkdir(parents=True, exist_ok=True)
    path = ctrl / "domain-schema.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def _assert_bounded_oneline(exc: Exception, forbidden: str = "") -> None:
    msg = str(exc)
    assert msg
    assert "\n" not in msg and "\r" not in msg
    assert len(msg) <= MAX_ERROR_CHARS
    if forbidden:
        assert forbidden not in msg


def _make_page(path: str, title: str, fm: dict) -> PageRecord:
    return PageRecord(path=path, title=title, body="", frontmatter=fm)


def test_v2_json_schema_mirror_matches_repo_byte_for_byte():
    repo_v2 = (REPO_ROOT / "schemas" / "domain-schema" / "v2.json").read_bytes()
    pkg_v2 = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "domain-schema", "v2.json"
    ).read_bytes()
    assert pkg_v2 == repo_v2

    repo_v1 = (REPO_ROOT / "schemas" / "domain-schema" / "v1.json").read_bytes()
    pkg_v1 = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "domain-schema", "v1.json"
    ).read_bytes()
    assert pkg_v1 == repo_v1


def test_example_pump_service_v2_loads_cleanly_and_manifest_records_version_2(tmp_path: Path):
    vault = tmp_path / "v2_vault"
    shutil.copytree(DOMAIN_VAULT, vault)
    shutil.copy2(EXAMPLE_V2, vault / ".octopus-kb" / "domain-schema.yaml")

    schema = load_domain_schema(vault)
    assert schema is not None
    assert schema.version == 2
    assert schema.domain == "pump_service"
    assert schema.relation_types["maps_to"].expand is True
    assert schema.relation_types["sub_guide"].expand is False
    assert schema.relation_types["references_spec"].expand is True
    assert schema.scope_aliases == {
        "px 100": "px-100",
        "px100": "px-100",
        "px 200": "px-200",
        "px200": "px-200",
    }
    assert schema.mutually_exclusive_scopes == (frozenset({"px-100", "px-200"}),)
    assert schema.scope_exclusive_group == {"px-100": 0, "px-200": 0}

    # Export graph writes domain_schema.version == 2 into manifest.json.
    out_dir = tmp_path / "graph_out"
    rc = cli_main(["export-graph", str(vault), "--out", str(out_dir)])
    assert rc == 0
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain_schema"]["version"] == 2
    assert manifest["domain_schema"]["domain"] == "pump_service"


def test_v1_still_rejects_all_phase2_keys_including_mutually_exclusive_scopes(tmp_path: Path):
    for label, yaml_text in (
        ("scope_aliases", "version: 1\ndomain: d\nentity_types:\n  a: {}\nscope_aliases: {}\n"),
        (
            "mutually_exclusive_scopes",
            "version: 1\ndomain: d\nentity_types:\n  a: {}\nmutually_exclusive_scopes: [[A, B]]\n",
        ),
        ("trees", "version: 1\ndomain: d\nentity_types:\n  a: {}\ntrees: {}\n"),
        ("enforce_on_propose", "version: 1\ndomain: d\nentity_types:\n  a: {}\nenforce_on_propose: true\n"),
        (
            "expand",
            "version: 1\ndomain: d\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], expand: true }\n",
        ),
        (
            "constraint",
            "version: 1\ndomain: d\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], constraint: c }\n",
        ),
        (
            "first_check",
            "version: 1\ndomain: d\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], first_check: true }\n",
        ),
    ):
        vault = tmp_path / f"v1_{label}"
        _write_schema(vault, yaml_text)
        with pytest.raises(DomainSchemaError) as exc_info:
            load_domain_schema(vault)
        assert "requires_higher_version" in str(exc_info.value)
        _assert_bounded_oneline(exc_info.value)


@pytest.mark.parametrize(
    "label,yaml_text,secret",
    [
        (
            "unknown_top_key",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nSECRET_UNKNOWN: 1\n",
            "SECRET_UNKNOWN",
        ),
        (
            "closed_enforce_on_propose",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nenforce_on_propose: true\n",
            "",
        ),
        (
            "closed_constraint",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], constraint: SECRET_C }\n",
            "SECRET_C",
        ),
        (
            "closed_first_check",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], first_check: true }\n",
            "",
        ),
        (
            "trees_rejected_before_step_2_5",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\ntrees: {}\n",
            "",
        ),
        (
            "expand_capitalized_True",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], expand: True }\n",
            "",
        ),
        (
            "expand_yes",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], expand: yes }\n",
            "",
        ),
        (
            "expand_numeric_1",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], expand: 1 }\n",
            "",
        ),
        (
            "expand_list",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], expand: [true] }\n",
            "",
        ),
        (
            "alias_blank_key",
            'version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  "   ": PX-100\n',
            "",
        ),
        (
            "alias_blank_canonical",
            'version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  PX100: "   "\n',
            "",
        ),
        (
            "alias_normalized_collision_case_space",
            'version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  "PX 100": PX-100\n  "px  100": PX-100\n',
            "PX-100",
        ),
        (
            "alias_normalized_collision_nfkc",
            'version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  "PX 100": PX-100\n  "ＰＸ １００": PX-100\n',
            "PX-100",
        ),
        (
            "alias_self_mapping",
            'version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  "PX-100": "px-100"\n',
            "PX-100",
        ),
        (
            "alias_chain",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  A1: B1\n  B1: C1\n",
            "B1",
        ),
        (
            "alias_cycle",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  A1: B1\n  b1: a1\n",
            "A1",
        ),
        (
            "alias_control_char",
            'version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  "SECRET\\tA": "PX-100"\n',
            "SECRET",
        ),
        (
            "exclusive_group_single_member",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nmutually_exclusive_scopes:\n  - [PX-100]\n",
            "PX-100",
        ),
        (
            "exclusive_group_alias_collapse_to_one",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  PX100: PX-100\nmutually_exclusive_scopes:\n  - [PX-100, PX100]\n",
            "PX100",
        ),
        (
            "exclusive_group_duplicate_member_across_groups",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nmutually_exclusive_scopes:\n  - [PX-100, PX-200]\n  - [PX-200, PX-300]\n",
            "PX-200",
        ),
        (
            "exclusive_group_duplicate_member_via_alias",
            "version: 2\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases:\n  PX100: PX-100\nmutually_exclusive_scopes:\n  - [PX-100, PX-200]\n  - [PX100, PX-300]\n",
            "PX100",
        ),
        (
            "exclusive_group_blank_member",
            'version: 2\ndomain: demo\nentity_types:\n  a: {}\nmutually_exclusive_scopes:\n  - [PX-100, "   "]\n',
            "PX-100",
        ),
        (
            "v2_yaml_anchor_rejected",
            "version: 2\ndomain: demo\nentity_types:\n  a: &anc {}\n  b: *anc\n",
            "",
        ),
        (
            "v2_duplicate_key_rejected",
            "version: 2\ndomain: SECRET_DUP\ndomain: other\nentity_types:\n  a: {}\n",
            "SECRET_DUP",
        ),
    ],
)
def test_v2_loader_rejects_invalid_schemas_bounded_no_echo(
    tmp_path: Path, label: str, yaml_text: str, secret: str
):
    vault = tmp_path / label
    _write_schema(vault, yaml_text)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    _assert_bounded_oneline(exc_info.value, forbidden=secret)


def test_v2_without_scope_aliases_keeps_expand_and_exclusive_groups_effective(tmp_path: Path):
    vault = tmp_path / "no_aliases_v2"
    _write_schema(
        vault,
        "version: 2\n"
        "domain: pump_service\n"
        "entity_types:\n"
        "  fault_code: {}\n"
        "  repair_guide: {}\n"
        "relation_types:\n"
        "  maps_to: { from: [fault_code], to: [repair_guide], expand: true }\n"
        "  sub_guide: { from: [repair_guide], to: [repair_guide] }\n"
        "mutually_exclusive_scopes:\n"
        "  - [PX-100, PX-200]\n",
    )
    schema = load_domain_schema(vault)
    assert schema is not None
    assert schema.version == 2
    assert schema.scope_aliases == {}
    assert schema.relation_types["maps_to"].expand is True
    assert schema.relation_types["sub_guide"].expand is False
    assert schema.mutually_exclusive_scopes == (frozenset({"px-100", "px-200"}),)
    assert canonical_scope("  PX-100  ", schema) == "px-100"
    assert canonical_scope("ＰＸ-１００", schema) == "px-100"


def test_canonical_scope_display_preserved_and_v2_variant_conflict_overlap(tmp_path: Path):
    # v2 schema with alias PX100 -> PX-100
    vault_v2 = tmp_path / "v2_var"
    _write_schema(
        vault_v2,
        "version: 2\n"
        "domain: pump_service\n"
        "entity_types:\n"
        "  repair_guide:\n"
        "    required_fields: [component, fault_mode]\n"
        "governance_checks:\n"
        "  distinct_variant: { entity_types: [repair_guide], key_field: fault_mode }\n"
        "scope_aliases:\n"
        "  PX100: PX-100\n",
    )
    schema_v2 = load_domain_schema(vault_v2)
    assert schema_v2 is not None

    # Same schema as v1 (no scope_aliases)
    vault_v1 = tmp_path / "v1_var"
    _write_schema(
        vault_v1,
        "version: 1\n"
        "domain: pump_service\n"
        "entity_types:\n"
        "  repair_guide:\n"
        "    required_fields: [component, fault_mode]\n"
        "governance_checks:\n"
        "  distinct_variant: { entity_types: [repair_guide], key_field: fault_mode }\n",
    )
    schema_v1 = load_domain_schema(vault_v1)
    assert schema_v1 is not None

    pages = [
        _make_page(
            "wiki/guides/g1.md",
            "Guide One",
            {
                "title": "Guide One",
                "entity_type": "repair_guide",
                "entity_id": "RG-1",
                "component": "seal",
                "fault_mode": "leak",
                "applies_to": ["PX100"],
            },
        ),
        _make_page(
            "wiki/guides/g2.md",
            "Guide Two",
            {
                "title": "Guide Two",
                "entity_type": "repair_guide",
                "entity_id": "RG-2",
                "component": "seal",
                "fault_mode": "leak",
                "applies_to": ["PX-100"],
            },
        ),
        # Universal-scope page in a separate fault_mode group
        _make_page(
            "wiki/guides/g3-univ.md",
            "Guide Universal",
            {
                "title": "Guide Universal",
                "entity_type": "repair_guide",
                "entity_id": "RG-3",
                "component": "seal",
                "fault_mode": "wear",
            },
        ),
    ]

    # Under v1: PX100 vs PX-100 are distinct scopes -> no variant conflict.
    idx_v1 = build_domain_index(pages, schema_v1)
    findings_v1 = lint_domain_pages(pages, idx_v1)
    assert not any(f.code == "DOMAIN_UNDIFFERENTIATED_VARIANT" for f in findings_v1)

    # Under v2: PX100 maps to px-100 -> overlaps PX-100 -> DOMAIN_UNDIFFERENTIATED_VARIANT on both!
    idx_v2 = build_domain_index(pages, schema_v2)
    findings_v2 = lint_domain_pages(pages, idx_v2)
    variant_paths = [
        f.path for f in findings_v2 if f.code == "DOMAIN_UNDIFFERENTIATED_VARIANT"
    ]
    assert variant_paths == ["wiki/guides/g1.md", "wiki/guides/g2.md"]

    # Display values preserved unchanged in DomainPageEntry!
    assert idx_v2.entries["wiki/guides/g1.md"].applies_to == ("PX100",)
    assert idx_v2.entries["wiki/guides/g2.md"].applies_to == ("PX-100",)
    assert idx_v2.entries["wiki/guides/g3-univ.md"].scope_state == "universal"

    # Canonical scope function checks (NFKC + casefold + whitespace collapse + alias).
    assert canonical_scope("  ＰＸ１００ ", schema_v2) == "px-100"
    assert canonical_scope("px-100", schema_v2) == "px-100"
    assert canonical_scope("PX-300", schema_v2) == "px-300"
    assert canonical_scope("   ", schema_v2) == ""
    assert canonical_scope("PX100", schema_v1) == "px100"


@pytest.mark.parametrize(
    "label,yaml_text,expected_exact",
    [
        (
            "v1_invalid_entity_type_named_expand",
            "version: 1\ndomain: demo\nentity_types:\n  expand: not_a_mapping\n",
            "domain_schema_validation_failed: schema validation failed at entity_types.<key> (type)",
        ),
        (
            "v1_invalid_entity_type_named_id",
            "version: 1\ndomain: demo\nentity_types:\n  id: not_a_mapping\n",
            "domain_schema_validation_failed: schema validation failed at entity_types.<key> (type)",
        ),
        (
            "v1_invalid_entity_type_named_scope_aliases",
            "version: 1\ndomain: demo\nentity_types:\n  scope_aliases: not_a_mapping\n",
            "domain_schema_validation_failed: schema validation failed at entity_types.<key> (type)",
        ),
        (
            "malformed_version_with_trees_preserves_v080_precedence",
            "version: not_an_int\ndomain: demo\nentity_types: {}\ntrees: {}\n",
            "domain_schema_requires_higher_version: key 'trees' requires a higher schema version (not supported in v1)",
        ),
        (
            "malformed_version_without_phase2_keys_preserves_v080_exact_error",
            "version: not_an_int\ndomain: demo\nentity_types: {}\n",
            "domain_schema_invalid_version: version must be integer 1",
        ),
    ],
)
def test_v1_and_malformed_version_diagnostics_match_v080_exact_strings(
    tmp_path: Path, label: str, yaml_text: str, expected_exact: str
):
    """Review B3 regression: v1 diagnostics and malformed-version precedence stay byte-identical to v0.8.0."""
    vault = tmp_path / label
    _write_schema(vault, yaml_text)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert str(exc_info.value) == expected_exact
