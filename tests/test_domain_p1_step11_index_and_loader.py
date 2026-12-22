"""Step 1.1 tests (test-first): domain_index loader security, schema validation, field rules,
relation resolution, variant scale checks, and mirror parity."""

from __future__ import annotations

import hashlib
import importlib.resources as resources
import os
import stat
from pathlib import Path
from time import perf_counter

import pytest

from octopus_kb_compound import domain_index as di
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.domain_index import (
    DomainSchemaError,
    build_domain_index,
    lint_domain_pages,
    load_domain_schema,
)
from octopus_kb_compound.models import PageRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "src" / "octopus_kb_compound"

PLAN_EXAMPLE_YAML = """\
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


def _write_schema(vault: Path, content: str | bytes) -> Path:
    ctrl = vault / ".octopus-kb"
    ctrl.mkdir(parents=True, exist_ok=True)
    path = ctrl / "domain-schema.yaml"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _assert_bounded_oneline(exc: Exception, *, forbidden: str = "") -> None:
    msg = str(exc)
    assert msg, "error message must be non-empty"
    assert "\n" not in msg and "\r" not in msg, f"error must be one line: {msg!r}"
    assert len(msg) <= 300, f"error message too long ({len(msg)}): {msg!r}"
    if forbidden:
        assert forbidden not in msg, f"error echoed file content {forbidden!r}: {msg!r}"


def _make_page(path: str, title: str, frontmatter: dict, body: str = "") -> PageRecord:
    return PageRecord(path=path, title=title, body=body, frontmatter=frontmatter)


def _load_plan_schema(tmp_path: Path):
    vault = tmp_path / "schema_vault"
    vault.mkdir(exist_ok=True)
    _write_schema(vault, PLAN_EXAMPLE_YAML)
    schema = load_domain_schema(vault)
    assert schema is not None
    return schema


# --- Mirror & packaged resource ---


def test_domain_schema_v1_mirror_is_byte_identical_and_loaded_from_package():
    repo_file = REPO_ROOT / "schemas" / "domain-schema" / "v1.json"
    pkg_file = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "domain-schema", "v1.json"
    )
    assert repo_file.is_file()
    assert pkg_file.is_file()
    assert pkg_file.read_bytes() == repo_file.read_bytes()

    loader_path = Path(str(di._schema_path())).resolve()
    assert loader_path.is_file()
    assert loader_path.is_relative_to(PKG_ROOT.resolve())


# --- §4.5 item 3: verbatim example schema ---


def test_plan_example_schema_loads_verbatim_with_exact_sha256(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    raw = PLAN_EXAMPLE_YAML.encode("utf-8")
    _write_schema(vault, raw)

    schema = load_domain_schema(vault)
    assert schema is not None
    assert schema.version == 1
    assert schema.domain == "pump_service"
    assert schema.sha256 == hashlib.sha256(raw).hexdigest()
    assert set(schema.entity_types) == {"fault_code", "repair_guide", "spec_sheet"}
    assert set(schema.relation_types) == {"maps_to", "sub_guide", "references_spec"}
    assert schema.relation_types["references_spec"].dangling == "warning"
    assert schema.governance_checks.min_title_chars == 4
    assert schema.governance_checks.distinct_variant is not None
    assert schema.governance_checks.distinct_variant.key_field == "fault_mode"


# --- §3.1 absence & unsupported platform capability ---


def test_absence_returns_none_without_reading(tmp_path: Path):
    vault_no_ctrl = tmp_path / "no_ctrl"
    vault_no_ctrl.mkdir()
    assert load_domain_schema(vault_no_ctrl) is None

    vault_empty_ctrl = tmp_path / "empty_ctrl"
    (vault_empty_ctrl / ".octopus-kb").mkdir(parents=True)
    assert load_domain_schema(vault_empty_ctrl) is None


def test_unsupported_platform_allows_absent_schema_and_refuses_present_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault_absent = tmp_path / "absent"
    (vault_absent / ".octopus-kb").mkdir(parents=True)

    vault_present = tmp_path / "present"
    _write_schema(vault_present, PLAN_EXAMPLE_YAML)

    monkeypatch.setattr(di, "_has_secure_read_support", lambda: False)

    # Absent schema still works normally (compatibility commitment)
    assert load_domain_schema(vault_absent) is None

    # Present schema refuses without insecure fallback
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault_present)
    _assert_bounded_oneline(exc_info.value, forbidden="pump_service")


# --- §4.5 item 1: Loader security & filesystem invariants ---


def test_loader_rejects_internal_symlink(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / ".octopus-kb").mkdir(parents=True)
    target = vault / "other.yaml"
    target.write_text(PLAN_EXAMPLE_YAML, encoding="utf-8")
    (vault / ".octopus-kb" / "domain-schema.yaml").symlink_to(target)

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "symlink_rejected" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="pump_service")


def test_loader_rejects_broken_symlink(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").symlink_to(vault / "nonexistent.yaml")

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "symlink_rejected" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value)


def test_loader_rejects_hard_link(tmp_path: Path):
    vault = tmp_path / "vault"
    schema_path = _write_schema(vault, PLAN_EXAMPLE_YAML)
    os.link(schema_path, vault / "hardlink.yaml")
    assert schema_path.stat().st_nlink == 2

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "hardlink_rejected" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="pump_service")


def test_loader_rejects_fifo_without_blocking(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / ".octopus-kb").mkdir(parents=True)
    os.mkfifo(vault / ".octopus-kb" / "domain-schema.yaml")

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "non_regular_file" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value)


def test_loader_rejects_oversized_file(tmp_path: Path):
    vault = tmp_path / "vault"
    payload = b"version: 1\ndomain: pump\n# " + (b"X" * (256 * 1024 + 32)) + b"\n"
    _write_schema(vault, payload)

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "too_large" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="XXXXXX")


def test_loader_rejects_control_dir_swapped_between_validate_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault = tmp_path / "vault"
    _write_schema(vault, PLAN_EXAMPLE_YAML)
    decoy = tmp_path / "decoy_ctrl"
    decoy.mkdir()
    (decoy / "domain-schema.yaml").write_text(PLAN_EXAMPLE_YAML, encoding="utf-8")

    real_open = os.open
    swapped = False

    def spy_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if not swapped and path == ".octopus-kb" and "dir_fd" in kwargs:
            swapped = True
            ctrl = vault / ".octopus-kb"
            backup = tmp_path / "orig_ctrl"
            os.rename(ctrl, backup)
            os.rename(decoy, ctrl)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert swapped
    assert "control_dir_changed" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="pump_service")


def test_loader_rejects_file_modified_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault = tmp_path / "vault"
    schema_path = _write_schema(vault, PLAN_EXAMPLE_YAML)

    real_read = os.read
    mutated = False

    def spy_read(fd, n):
        nonlocal mutated
        data = real_read(fd, n)
        if not mutated and data:
            mutated = True
            # Append a space to change st_size / mtime on the same inode
            with open(schema_path, "ab") as fh:
                fh.write(b" ")
        return data

    monkeypatch.setattr(os, "read", spy_read)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert mutated
    assert "changed_during_read" in str(exc_info.value) or "read_length_mismatch" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="pump_service")


def test_loader_rejects_short_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vault = tmp_path / "vault"
    _write_schema(vault, PLAN_EXAMPLE_YAML)

    real_read = os.read
    calls = 0

    def short_read(fd, n):
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_read(fd, 10)
        return b""

    monkeypatch.setattr(os, "read", short_read)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "read_length_mismatch" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="pump_service")


def test_loader_rejects_invalid_utf8(tmp_path: Path):
    vault = tmp_path / "vault"
    _write_schema(vault, b"version: 1\ndomain: SECRET_BAD_UTF8_\xff\xfe\n")

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "invalid_utf8" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="SECRET_BAD_UTF8")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores chmod 000")
def test_loader_rejects_unreadable_file(tmp_path: Path):
    vault = tmp_path / "vault"
    schema_path = _write_schema(vault, PLAN_EXAMPLE_YAML)
    schema_path.chmod(0o000)
    try:
        with pytest.raises(DomainSchemaError) as exc_info:
            load_domain_schema(vault)
        _assert_bounded_oneline(exc_info.value, forbidden="pump_service")
    finally:
        schema_path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_loader_rejects_yaml_anchors_and_aliases(tmp_path: Path):
    secret = "SECRET_ANCHOR_PAYLOAD"
    for bad in (
        f"version: 1\ndomain: &a {secret}\nentity_types: {{}}\n",
        f"version: 1\ndomain: &a demo\nentity_types:\n  foo: *a\n# {secret}\n",
    ):
        vault = tmp_path / f"v_{abs(hash(bad))}"
        _write_schema(vault, bad)
        with pytest.raises(DomainSchemaError) as exc_info:
            load_domain_schema(vault)
        _assert_bounded_oneline(exc_info.value, forbidden=secret)


def test_loader_rejects_excessive_nesting_depth(tmp_path: Path):
    vault = tmp_path / "depth"
    # Depth 9 nested mappings
    nested = "version: 1\ndomain: demo\nentity_types:\n  a: " + ("{k: " * 8) + "SECRET_DEEP" + ("}" * 8) + "\n"
    _write_schema(vault, nested)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "depth_exceeded" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="SECRET_DEEP")


def test_loader_rejects_oversized_collection(tmp_path: Path):
    vault = tmp_path / "coll"
    items = ", ".join(f"f{i}" for i in range(501))
    text = f"version: 1\ndomain: demo\nentity_types:\n  a:\n    required_fields: [{items}]\n"
    _write_schema(vault, text)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "collection_too_large" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="f500")


def test_loader_rejects_oversized_scalar(tmp_path: Path):
    vault = tmp_path / "scalar"
    secret = "SECRET_LONG_" + ("z" * 505)
    _write_schema(vault, f"version: 1\ndomain: {secret}\nentity_types: {{}}\n")
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "scalar_too_long" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="SECRET_LONG_")


def test_loader_rejects_too_many_yaml_events(tmp_path: Path):
    vault = tmp_path / "events"
    # 101 mappings x 250 items each (~50,500 events, each collection <= 500, size < 256 KiB)
    lines = ["version: 1", "domain: demo", "entity_types:"]
    row = "[" + ",".join(["a"] * 248) + "]"
    for i in range(202):
        lines.append(f"  t{i}: {row}")
    payload = "\n".join(lines) + "\n"
    assert len(payload.encode("utf-8")) < 256 * 1024
    _write_schema(vault, payload)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "too_many_events" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value)


@pytest.mark.parametrize(
    "label,yaml_text,secret",
    [
        (
            "overly_long_number",
            "version: 1\ndomain: demo\nentity_types: {}\ngovernance_checks:\n  min_title_chars: " + ("9" * 40) + "\n",
            "9999999999",
        ),
        (
            "duplicate_keys",
            "version: 1\ndomain: SECRET_DUP\ndomain: other\nentity_types: {}\n",
            "SECRET_DUP",
        ),
        (
            "version_3",
            "version: 3\ndomain: SECRET_V3\nentity_types: {}\n",
            "SECRET_V3",
        ),
        (
            "unknown_nested_key",
            "version: 1\ndomain: demo\nentity_types:\n  pump:\n    SECRET_UNKNOWN_KEY: true\n",
            "SECRET_UNKNOWN_KEY",
        ),
        (
            "undeclared_relation_type_ref",
            "version: 1\ndomain: demo\nentity_types:\n  pump: {}\nrelation_types:\n  links_to: { from: [pump], to: [SECRET_MISSING_TYPE] }\n",
            "SECRET_MISSING_TYPE",
        ),
        (
            "undeclared_distinct_variant_type_ref",
            "version: 1\ndomain: demo\nentity_types:\n  pump: {}\ngovernance_checks:\n  distinct_variant: { entity_types: [SECRET_MISSING_TYPE], key_field: mode }\n",
            "SECRET_MISSING_TYPE",
        ),
        (
            "invalid_entity_type_name",
            "version: 1\ndomain: demo\nentity_types:\n  Bad-Type-SECRET: {}\n",
            "Bad-Type-SECRET",
        ),
        (
            "invalid_relation_type_name",
            "version: 1\ndomain: demo\nentity_types:\n  pump: {}\nrelation_types:\n  BadRel-SECRET: { from: [pump], to: [pump] }\n",
            "BadRel-SECRET",
        ),
        (
            "reserved_rel_wikilink",
            "version: 1\ndomain: demo\nentity_types:\n  pump: {}\nrelation_types:\n  wikilink: { from: [pump], to: [pump] }\n",
            "",
        ),
        (
            "reserved_rel_alias",
            "version: 1\ndomain: demo\nentity_types:\n  pump: {}\nrelation_types:\n  alias: { from: [pump], to: [pump] }\n",
            "",
        ),
        (
            "reserved_rel_related_entities",
            "version: 1\ndomain: demo\nentity_types:\n  pump: {}\nrelation_types:\n  related_entities: { from: [pump], to: [pump] }\n",
            "",
        ),
        (
            "reserved_rel_relation",
            "version: 1\ndomain: demo\nentity_types:\n  pump: {}\nrelation_types:\n  relation: { from: [pump], to: [pump] }\n",
            "",
        ),
        (
            "key_field_non_str_type",
            "version: 1\ndomain: demo\nentity_types:\n  guide:\n    field_types: { fault_mode: int }\ngovernance_checks:\n  distinct_variant: { entity_types: [guide], key_field: fault_mode }\n",
            "",
        ),
    ],
)
def test_loader_rejects_invalid_schema_variants(
    tmp_path: Path, label: str, yaml_text: str, secret: str
):
    vault = tmp_path / label
    _write_schema(vault, yaml_text)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    _assert_bounded_oneline(exc_info.value, forbidden=secret)


@pytest.mark.parametrize(
    "label,yaml_text",
    [
        ("scope_aliases", "version: 1\ndomain: demo\nentity_types:\n  a: {}\nscope_aliases: {}\n"),
        ("trees", "version: 1\ndomain: demo\nentity_types:\n  a: {}\ntrees: {}\n"),
        ("enforce_on_propose", "version: 1\ndomain: demo\nentity_types:\n  a: {}\nenforce_on_propose: true\n"),
        (
            "rel_expand",
            "version: 1\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], expand: true }\n",
        ),
        (
            "rel_constraint",
            "version: 1\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], constraint: x }\n",
        ),
        (
            "rel_first_check",
            "version: 1\ndomain: demo\nentity_types:\n  a: {}\nrelation_types:\n  r: { from: [a], to: [a], first_check: true }\n",
        ),
    ],
)
def test_loader_rejects_phase2_keys_with_higher_version_message(
    tmp_path: Path, label: str, yaml_text: str
):
    vault = tmp_path / label
    _write_schema(vault, yaml_text)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    _assert_bounded_oneline(exc_info.value)
    assert "higher" in str(exc_info.value).lower() or "version" in str(exc_info.value).lower()


# --- §4.5 item 5: Relation resolution (6 outcomes + precedence + identity validity) ---


def test_relation_resolution_six_outcomes_and_precedence(tmp_path: Path):
    schema = _load_plan_schema(tmp_path)

    pages = [
        # Valid fault code
        _make_page(
            "wiki/fc1.md",
            "Fault FC1",
            {
                "title": "Fault FC1",
                "entity_type": "fault_code",
                "entity_id": "FC-01",
                "applies_to": ["PX-100"],
                "relations": [
                    # 1. valid by entity_id
                    {"type": "maps_to", "target": "RG-01", "note": "note A"},
                    # duplicate exact (should dedupe)
                    {"type": "maps_to", "target": "RG-01", "note": "note A"},
                    # same key, different note (should keep both!)
                    {"type": "maps_to", "target": "RG-01", "note": "note B"},
                    # 2. valid by page:
                    {"type": "maps_to", "target": "page:wiki/rg1.md"},
                    # 3. ineligible: page: pointing to existing UNTYPED page
                    {"type": "maps_to", "target": "page:wiki/untyped.md"},
                    # 4. missing: page: pointing to non-existent page
                    {"type": "maps_to", "target": "page:wiki/does-not-exist.md"},
                    # 5. ineligible: page: pointing to duplicate-ID page
                    {"type": "maps_to", "target": "page:wiki/dup1.md"},
                    # 6. ambiguous: entity_id matching duplicate pages
                    {"type": "maps_to", "target": "DUP-ID"},
                    # 7. ineligible: entity_id matching single identity-invalid page (unknown entity_type)
                    {"type": "maps_to", "target": "BAD-TYPE-ID"},
                    # 8. missing: unknown entity_id
                    {"type": "maps_to", "target": "RG-MISSING"},
                    # 9. endpoint_mismatch: maps_to expects repair_guide, SP-01 is spec_sheet
                    {"type": "maps_to", "target": "SP-01"},
                    # 10. invalid: unknown relation type + missing target (shape/type error MUST win over missing!)
                    {"type": "not_declared", "target": "NO-SUCH-TARGET"},
                    # 11. invalid: target with leading/trailing whitespace (NOT trimmed!)
                    {"type": "maps_to", "target": " RG-01 "},
                    # 12. invalid: control char in note
                    {"type": "maps_to", "target": "RG-01", "note": "bad\x07note"},
                    # 13. invalid: unknown key in relation item
                    {"type": "maps_to", "target": "RG-01", "extra": "nope"},
                    # 14. invalid: non-scalar value in relation item
                    {"type": "maps_to", "target": "RG-01", "note": ["list"]},
                ],
            },
        ),
        # Valid repair guide
        _make_page(
            "wiki/rg1.md",
            "Seal Repair Guide",
            {
                "title": "Seal Repair Guide",
                "entity_type": "repair_guide",
                "entity_id": "RG-01",
                "component": "seal",
                "fault_mode": "leak",
                "relations": [
                    # missing with dangling: warning
                    {"type": "references_spec", "target": "SP-MISSING"},
                ],
            },
        ),
        # Valid spec sheet
        _make_page(
            "wiki/sp1.md",
            "Torque Spec Sheet",
            {
                "title": "Torque Spec Sheet",
                "entity_type": "spec_sheet",
                "entity_id": "SP-01",
            },
        ),
        # Existing untyped page (in visible_pages, NOT participating)
        _make_page(
            "wiki/untyped.md",
            "Untyped Note",
            {"title": "Untyped Note"},
        ),
        # Duplicate entity_id pair (both identity-invalid -> their relations skipped)
        _make_page(
            "wiki/dup1.md",
            "Duplicate One",
            {
                "title": "Duplicate One",
                "entity_type": "repair_guide",
                "entity_id": "DUP-ID",
                "component": "seal",
                "fault_mode": "dup1",
                "relations": [{"type": "sub_guide", "target": "RG-01"}],
            },
        ),
        _make_page(
            "wiki/dup2.md",
            "Duplicate Two",
            {
                "title": "Duplicate Two",
                "entity_type": "repair_guide",
                "entity_id": "DUP-ID",
                "component": "seal",
                "fault_mode": "dup2",
                "relations": [{"type": "sub_guide", "target": "NONEXISTENT"}],
            },
        ),
        # Unknown entity_type with unique valid entity_id -> identity-invalid
        _make_page(
            "wiki/badtype.md",
            "Unknown Type Page",
            {
                "title": "Unknown Type Page",
                "entity_type": "mystery_type",
                "entity_id": "BAD-TYPE-ID",
                "relations": [{"type": "maps_to", "target": "RG-01"}],
            },
        ),
        # Invalid entity_id starting with page: and control char
        _make_page(
            "wiki/badid_prefix.md",
            "Bad Prefix Page",
            {
                "title": "Bad Prefix Page",
                "entity_type": "spec_sheet",
                "entity_id": "page:wiki/sp1.md",
            },
        ),
        _make_page(
            "wiki/badid_ctrl.md",
            "Bad Ctrl Page",
            {
                "title": "Bad Ctrl Page",
                "entity_type": "spec_sheet",
                "entity_id": "SP-\x1f-02",
            },
        ),
    ]

    index = build_domain_index(pages, schema)
    fc_entry = index.entries["wiki/fc1.md"]
    outcomes = [r.outcome for r in fc_entry.resolved_relations]
    assert outcomes == [
        "valid",              # 0: RG-01 note A
        "valid",              # 1: RG-01 note A (dup)
        "valid",              # 2: RG-01 note B
        "valid",              # 3: page:wiki/rg1.md (no note)
        "ineligible",         # 4: page:wiki/untyped.md
        "missing",            # 5: page:wiki/does-not-exist.md
        "ineligible",         # 6: page:wiki/dup1.md
        "ambiguous",          # 7: DUP-ID
        "ineligible",         # 8: BAD-TYPE-ID
        "missing",            # 9: RG-MISSING
        "endpoint_mismatch",  # 10: SP-01
        "invalid",            # 11: not_declared + NO-SUCH-TARGET (shape wins!)
        "invalid",            # 12: " RG-01 "
        "invalid",            # 13: control char
        "invalid",            # 14: extra key
        "invalid",            # 15: non-scalar
    ]

    # Identity-invalid source pages produce ZERO resolved relations and ZERO relation findings
    assert index.identity_valid["wiki/dup1.md"] is False
    assert index.identity_valid["wiki/dup2.md"] is False
    assert index.identity_valid["wiki/badtype.md"] is False
    assert index.entries["wiki/dup1.md"].resolved_relations == ()
    assert index.entries["wiki/dup2.md"].resolved_relations == ()
    assert index.entries["wiki/badtype.md"].resolved_relations == ()

    # Typed edges: 3 distinct valid edges (no-note, note A, note B; duplicate note A collapsed)
    assert len(index.typed_edges) == 3
    notes = sorted(e.note or "" for e in index.typed_edges)
    assert notes == ["", "note A", "note B"]

    # Check findings
    findings = lint_domain_pages(pages, index)
    by_path_code = [(f.path, f.code, f.severity) for f in findings]
    assert ("wiki/dup1.md", "DOMAIN_DUPLICATE_ENTITY_ID", "error") in by_path_code
    assert ("wiki/dup2.md", "DOMAIN_DUPLICATE_ENTITY_ID", "error") in by_path_code
    assert not any(
        f.path in {"wiki/dup1.md", "wiki/dup2.md", "wiki/badtype.md"}
        and "RELATION" in f.code
        for f in findings
    )
    assert ("wiki/badid_prefix.md", "DOMAIN_INVALID_FIELD", "error") in by_path_code
    assert ("wiki/badid_ctrl.md", "DOMAIN_INVALID_FIELD", "error") in by_path_code
    assert ("wiki/rg1.md", "DOMAIN_DANGLING_RELATION", "warning") in by_path_code
    # Ensure duplicate ID finding has no paths tuple leaked
    for f in findings:
        assert f.paths is None


# --- §4.5 item 5b: Field rules, precedence table, applies_to, symlink alias, 200 vs 201 relations ---


def test_field_precedence_and_applies_to_normalization(tmp_path: Path):
    schema = _load_plan_schema(tmp_path)

    def _findings_for(fm: dict, *, title: str = "Valid Title") -> list[tuple[str, str]]:
        p = _make_page("wiki/test.md", title, fm)
        idx = build_domain_index([p], schema)
        return [(f.code, f.severity or "") for f in lint_domain_pages([p], idx)]

    # Missing required field / bare empty [] / empty string / whitespace-only string
    for bad_comp in (None, [], "", "   "):
        fm = {"title": "Valid Title", "entity_type": "repair_guide", "entity_id": "RG-1", "fault_mode": "leak"}
        if bad_comp is not None:
            fm["component"] = bad_comp
        codes = _findings_for(fm)
        assert codes == [("DOMAIN_MISSING_REQUIRED_FIELD", "error")], (bad_comp, codes)

    # key_field is a list -> DOMAIN_INVALID_FIELD (exactly one finding!)
    codes = _findings_for({
        "title": "Valid Title",
        "entity_type": "repair_guide",
        "entity_id": "RG-1",
        "component": "seal",
        "fault_mode": ["leak", "crack"],
    })
    assert codes == [("DOMAIN_INVALID_FIELD", "error")]

    # entity_id leading/trailing whitespace -> DOMAIN_INVALID_FIELD (NOT trimmed!)
    for bad_id in (" RG-1", "RG-1 ", " RG-1 "):
        codes = _findings_for({
            "title": "Valid Title",
            "entity_type": "spec_sheet",
            "entity_id": bad_id,
        })
        assert codes == [("DOMAIN_INVALID_FIELD", "error")], (bad_id, codes)

    # entity_id whitespace-only or bare empty -> DOMAIN_MISSING_REQUIRED_FIELD
    for empty_id in ("", "   ", []):
        codes = _findings_for({
            "title": "Valid Title",
            "entity_type": "spec_sheet",
            "entity_id": empty_id,
        })
        assert codes == [("DOMAIN_MISSING_REQUIRED_FIELD", "error")], (empty_id, codes)

    # applies_to normalization table (optional: spec_sheet)
    for opt_empty in (None, []):
        fm = {"title": "Valid Title", "entity_type": "spec_sheet", "entity_id": "SP-1"}
        if opt_empty is not None:
            fm["applies_to"] = opt_empty
        p = _make_page("wiki/test.md", "Valid Title", fm)
        idx = build_domain_index([p], schema)
        assert idx.entries["wiki/test.md"].scope_state == "universal"
        assert lint_domain_pages([p], idx) == []

    # applies_to single string -> normalized list (both optional and required)
    for et in ("spec_sheet", "fault_code"):
        p = _make_page("wiki/test.md", "Valid Title", {"title": "Valid Title", "entity_type": et, "entity_id": "E-1", "applies_to": "  PX-100  "})
        idx = build_domain_index([p], schema)
        assert idx.entries["wiki/test.md"].scope_state == "valid"
        assert idx.entries["wiki/test.md"].applies_to == ("PX-100",)
        assert lint_domain_pages([p], idx) == []

    # applies_to required and absent/bare/[] -> DOMAIN_MISSING_REQUIRED_FIELD + scope_state == "invalid"!
    for req_empty in (None, []):
        fm = {"title": "Valid Title", "entity_type": "fault_code", "entity_id": "FC-1"}
        if req_empty is not None:
            fm["applies_to"] = req_empty
        p = _make_page("wiki/test.md", "Valid Title", fm)
        idx = build_domain_index([p], schema)
        assert idx.entries["wiki/test.md"].scope_state == "invalid"
        assert [(f.code, f.severity) for f in lint_domain_pages([p], idx)] == [
            ("DOMAIN_MISSING_REQUIRED_FIELD", "error")
        ]

    # applies_to quoted empty/whitespace/invalid elements -> DOMAIN_INVALID_FIELD (both optional and required!)
    for et in ("spec_sheet", "fault_code"):
        for bad_scope in ("", "   ", [""], ["   "], ["PX-100", ""], {"a": "b"}, [["PX-100"]]):
            p = _make_page(
                "wiki/test.md",
                "Valid Title",
                {"title": "Valid Title", "entity_type": et, "entity_id": "E-1", "applies_to": bad_scope},
            )
            idx = build_domain_index([p], schema)
            assert idx.entries["wiki/test.md"].scope_state == "invalid"
            assert [(f.code, f.severity) for f in lint_domain_pages([p], idx)] == [
                ("DOMAIN_INVALID_FIELD", "error")
            ], (et, bad_scope)

    # Scalar conversions: bool, int, float (reject scientific notation, nan, inf, >32 chars)
    # Valid bool & float
    assert _findings_for({
        "title": "Valid Title",
        "entity_type": "repair_guide",
        "entity_id": "RG-1",
        "component": "seal",
        "fault_mode": "leak",
        "has_diagram": "TRUE",
        "torque_nm": "42.5",
    }) == []
    for bad_float in ("1e5", "1E-2", "nan", "NaN", "inf", "-inf", "1." + "0" * 35):
        codes = _findings_for({
            "title": "Valid Title",
            "entity_type": "repair_guide",
            "entity_id": "RG-1",
            "component": "seal",
            "fault_mode": "leak",
            "torque_nm": bad_float,
        })
        assert codes == [("DOMAIN_INVALID_FIELD", "error")], (bad_float, codes)

    assert _findings_for({
        "title": "Valid Title",
        "entity_type": "repair_guide",
        "entity_id": "RG-1",
        "component": "seal",
        "fault_mode": "leak",
        "has_diagram": "yes",
    }) == [("DOMAIN_INVALID_FIELD", "error")]

    # DOMAIN_SHORT_TITLE: title < 4 chars and empty component vs non-empty component
    assert _findings_for(
        {"title": "P1", "entity_type": "spec_sheet", "entity_id": "SP-1"},
        title="P1",
    ) == [("DOMAIN_SHORT_TITLE", "warning")]
    assert _findings_for(
        {"title": "P1", "entity_type": "spec_sheet", "entity_id": "SP-1", "component": "seal"},
        title="P1",
    ) == []


def test_required_applies_to_missing_is_invalid_not_universal_in_variant_check(tmp_path: Path):
    vault = tmp_path / "vault"
    _write_schema(
        vault,
        """\
version: 1
domain: pump_service
entity_types:
  repair_guide:
    required_fields: [component, fault_mode, applies_to]
governance_checks:
  distinct_variant: { entity_types: [repair_guide], key_field: fault_mode }
""",
    )
    schema = load_domain_schema(vault)
    assert schema is not None

    pages = [
        _make_page(
            "wiki/g1.md",
            "Guide One",
            {
                "title": "Guide One",
                "entity_type": "repair_guide",
                "entity_id": "RG-1",
                "component": "seal",
                "fault_mode": "leak",
                "applies_to": ["PX-100"],
            },
        ),
        _make_page(
            "wiki/g2.md",
            "Guide Two",
            {
                "title": "Guide Two",
                "entity_type": "repair_guide",
                "entity_id": "RG-2",
                "component": "seal",
                "fault_mode": "leak",
                # applies_to missing (required) -> scope_state == "invalid", NOT universal!
            },
        ),
    ]
    index = build_domain_index(pages, schema)
    assert index.entries["wiki/g2.md"].scope_state == "invalid"
    findings = lint_domain_pages(pages, index)
    codes = [(f.path, f.code) for f in findings]
    assert ("wiki/g2.md", "DOMAIN_MISSING_REQUIRED_FIELD") in codes
    assert not any(code == "DOMAIN_UNDIFFERENTIATED_VARIANT" for _, code in codes)


def test_relations_200_valid_vs_201_invalidates_entire_list(tmp_path: Path):
    schema = _load_plan_schema(tmp_path)
    target_page = _make_page(
        "wiki/rg_target.md",
        "Target Guide",
        {
            "title": "Target Guide",
            "entity_type": "repair_guide",
            "entity_id": "RG-TARGET",
            "component": "seal",
            "fault_mode": "target_mode",
        },
    )

    rels_200 = [
        {"type": "sub_guide", "target": "RG-TARGET", "note": f"n{i}"}
        for i in range(200)
    ]
    p200 = _make_page(
        "wiki/rg_200.md",
        "Guide 200",
        {
            "title": "Guide 200",
            "entity_type": "repair_guide",
            "entity_id": "RG-200",
            "component": "seal",
            "fault_mode": "m200",
            "relations": rels_200,
        },
    )
    idx_200 = build_domain_index([p200, target_page], schema)
    assert len(idx_200.typed_edges) == 200
    assert lint_domain_pages([p200, target_page], idx_200) == []

    rels_201 = rels_200 + [{"type": "sub_guide", "target": "MISSING-201", "note": "n200"}]
    p201 = _make_page(
        "wiki/rg_201.md",
        "Guide 201",
        {
            "title": "Guide 201",
            "entity_type": "repair_guide",
            "entity_id": "RG-201",
            "component": "seal",
            "fault_mode": "m201",
            "relations": rels_201,
        },
    )
    idx_201 = build_domain_index([p201, target_page], schema)
    assert idx_201.typed_edges == ()
    assert idx_201.entries["wiki/rg_201.md"].resolved_relations == ()
    findings_201 = lint_domain_pages([p201, target_page], idx_201)
    assert [(f.path, f.code, f.severity) for f in findings_201] == [
        ("wiki/rg_201.md", "DOMAIN_INVALID_FIELD", "error")
    ]


def test_vault_internal_symlink_alias_treated_as_duplicate_entity_id(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    _write_schema(vault, PLAN_EXAMPLE_YAML)
    orig = vault / "wiki" / "spec-orig.md"
    orig.write_text(
        "---\n"
        'title: "Pump Spec"\n'
        "type: entity\n"
        "lang: en\n"
        "role: entity\n"
        "layer: wiki\n"
        'summary: "Spec."\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-SYM-1\n"
        "---\nBody.\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "spec-alias.md").symlink_to(orig)

    schema = load_domain_schema(vault)
    assert schema is not None
    pages = ObsidianStore(vault).list_page_records()
    index = build_domain_index(pages, schema)
    assert sorted(index.id_table["SP-SYM-1"]) == ["wiki/spec-alias.md", "wiki/spec-orig.md"]
    assert index.identity_valid["wiki/spec-alias.md"] is False
    assert index.identity_valid["wiki/spec-orig.md"] is False
    findings = lint_domain_pages(pages, index)
    assert [(f.path, f.code) for f in findings] == [
        ("wiki/spec-alias.md", "DOMAIN_DUPLICATE_ENTITY_ID"),
        ("wiki/spec-orig.md", "DOMAIN_DUPLICATE_ENTITY_ID"),
    ]


# --- §4.5 item 5a: Variant check dedupe, cap at 50, linear scale ---


def test_variant_check_dedupe_cap_and_linear_scale(tmp_path: Path):
    schema = _load_plan_schema(tmp_path)

    # 1. Single page with duplicate applies_to values [PX-100, PX-100] must NOT self-conflict
    single = _make_page(
        "wiki/single.md",
        "Single Guide",
        {
            "title": "Single Guide",
            "entity_type": "repair_guide",
            "entity_id": "RG-S1",
            "component": "seal",
            "fault_mode": "solo_leak",
            "applies_to": ["PX-100", "px-100"],
        },
    )
    idx_single = build_domain_index([single], schema)
    assert lint_domain_pages([single], idx_single) == []

    # 2. Multi-scope overlap reports each conflicting page ONCE
    multi = [
        _make_page(
            "wiki/m1.md",
            "Guide M1",
            {
                "title": "Guide M1",
                "entity_type": "repair_guide",
                "entity_id": "RG-M1",
                "component": "seal",
                "fault_mode": "Multi Leak",
                "applies_to": ["PX-100", "PX-200"],
            },
        ),
        _make_page(
            "wiki/m2.md",
            "Guide M2",
            {
                "title": "Guide M2",
                "entity_type": "repair_guide",
                "entity_id": "RG-M2",
                "component": "seal",
                "fault_mode": "  multi   leak ",
                "applies_to": ["px-100", "PX-200"],
            },
        ),
    ]
    idx_multi = build_domain_index(multi, schema)
    findings_multi = lint_domain_pages(multi, idx_multi)
    assert [(f.path, f.code, f.severity) for f in findings_multi] == [
        ("wiki/m1.md", "DOMAIN_UNDIFFERENTIATED_VARIANT", "warning"),
        ("wiki/m2.md", "DOMAIN_UNDIFFERENTIATED_VARIANT", "warning"),
    ]

    # 3. Large mostly-disjoint group (600 pages, only 2 overlap on SHARED)
    disjoint_pages = [
        _make_page(
            f"wiki/d_{i:04d}.md",
            f"Guide D{i}",
            {
                "title": f"Guide D{i}",
                "entity_type": "repair_guide",
                "entity_id": f"RG-D-{i}",
                "component": "seal",
                "fault_mode": "disjoint_mode",
                "applies_to": [f"M-{i}", "SHARED"] if i in (10, 500) else [f"M-{i}"],
            },
        )
        for i in range(600)
    ]
    t0 = perf_counter()
    idx_disjoint = build_domain_index(disjoint_pages, schema)
    findings_disjoint = lint_domain_pages(disjoint_pages, idx_disjoint)
    dt_disjoint = perf_counter() - t0
    assert [f.path for f in findings_disjoint] == ["wiki/d_0010.md", "wiki/d_0500.md"]
    assert dt_disjoint < 2.0

    # 4. Large all-overlapping group (120 pages -> first 50 by path order, exact 70 omitted)
    overlap_pages = [
        _make_page(
            f"wiki/o_{i:04d}.md",
            f"Guide O{i}",
            {
                "title": f"Guide O{i}",
                "entity_type": "repair_guide",
                "entity_id": f"RG-O-{i}",
                "component": "seal",
                "fault_mode": "overlap_mode",
                "applies_to": ["PX-100"],
            },
        )
        for i in range(120)
    ]
    t1 = perf_counter()
    idx_overlap = build_domain_index(overlap_pages, schema)
    findings_overlap = lint_domain_pages(overlap_pages, idx_overlap)
    dt_overlap = perf_counter() - t1
    assert len(findings_overlap) == 50
    assert [f.path for f in findings_overlap] == [f"wiki/o_{i:04d}.md" for i in range(50)]
    assert all(
        f.message.endswith(" across 120 overlapping pages (70 more omitted)")
        for f in findings_overlap
    )
    assert dt_overlap < 2.0


def test_n4_variant_conflict_loop_operation_count_scales_linearly(tmp_path: Path):
    """N4: deterministic line-event count in _find_variant_conflicts grows linearly (5x input -> ~5x ops)."""
    import sys

    schema = _load_plan_schema(tmp_path)

    def _measure_ops(pages: list[PageRecord]) -> tuple[int, list]:
        idx = build_domain_index(pages, schema)
        ops = 0

        def _tracer(frame, event, arg):
            nonlocal ops
            if frame.f_code.co_name == "_find_variant_conflicts":
                if event == "line":
                    ops += 1
                return _tracer
            return _tracer if event == "call" else None

        prev = sys.gettrace()
        sys.settrace(_tracer)
        try:
            findings = lint_domain_pages(pages, idx)
        finally:
            sys.settrace(prev)
        return ops, findings

    for kind in ("disjoint", "overlap"):
        counts: dict[int, int] = {}
        for n in (200, 1000):
            if kind == "disjoint":
                pages = [
                    _make_page(
                        f"wiki/d_{i:04d}.md",
                        f"Guide D{i}",
                        {
                            "title": f"Guide D{i}",
                            "entity_type": "repair_guide",
                            "entity_id": f"RG-D-{i}",
                            "component": "seal",
                            "fault_mode": "disjoint_mode",
                            "applies_to": [f"M-{i}", "SHARED"] if i in (1, n - 1) else [f"M-{i}"],
                        },
                    )
                    for i in range(n)
                ]
            else:
                pages = [
                    _make_page(
                        f"wiki/o_{i:04d}.md",
                        f"Guide O{i}",
                        {
                            "title": f"Guide O{i}",
                            "entity_type": "repair_guide",
                            "entity_id": f"RG-O-{i}",
                            "component": "seal",
                            "fault_mode": "overlap_mode",
                            "applies_to": ["PX-100"],
                        },
                    )
                    for i in range(n)
                ]
            ops, findings = _measure_ops(pages)
            assert ops > 0, "_find_variant_conflicts was not traced"
            if kind == "disjoint":
                assert len(findings) == 2
            else:
                assert len(findings) == 50
            counts[n] = ops

        ratio = counts[1000] / counts[200]
        # 5x input size: linear growth is ~5.0; quadratic would be ~25.0.
        assert 3.5 <= ratio <= 6.5, (kind, counts, ratio)


# --- §4.5 item 7: Malformed frontmatter parse-failure page does not appear in domain checks ---


def test_parse_failure_frontmatter_page_excluded_from_domain_checks(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    _write_schema(vault, PLAN_EXAMPLE_YAML)
    (vault / "wiki" / "broken-fm.md").write_text(
        "---\n"
        "title: Broken\n"
        "entity_type: repair_guide\n"
        "bad: [unterminated\n"
        "---\nBody.\n",
        encoding="utf-8",
    )
    schema = load_domain_schema(vault)
    assert schema is not None
    pages = ObsidianStore(vault).list_page_records()
    index = build_domain_index(pages, schema)
    assert "wiki/broken-fm.md" in index.visible_pages
    assert "wiki/broken-fm.md" not in index.entries
    assert lint_domain_pages(pages, index) == []


def test_event_limits_reject_before_constructing_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    called = False

    def fail_if_called(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("load_frontmatter must not run when event check fails")

    monkeypatch.setattr(di, "load_frontmatter", fail_if_called)

    cases = [
        ("anchor", "version: 1\ndomain: &a demo\nentity_types: {}\n"),
        ("scalar", "version: 1\ndomain: " + ("x" * 501) + "\nentity_types: {}\n"),
        ("depth", "version: 1\ndomain: d\nentity_types:\n  a: " + ("{k: " * 8) + "v" + ("}" * 8) + "\n"),
    ]
    for label, text in cases:
        vault = tmp_path / label
        _write_schema(vault, text)
        with pytest.raises(DomainSchemaError):
            load_domain_schema(vault)
    assert not called


def test_loader_rejects_same_size_content_change_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault = tmp_path / "vault"
    schema_path = _write_schema(vault, PLAN_EXAMPLE_YAML)
    original_len = len(PLAN_EXAMPLE_YAML.encode("utf-8"))

    real_read = os.read
    mutated = False

    def spy_read(fd, n):
        nonlocal mutated
        data = real_read(fd, n)
        if not mutated and data:
            mutated = True
            # Rewrite same length and bump mtime so st_size matches but stat_stamp differs
            st = os.stat(schema_path)
            os.utime(schema_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            assert schema_path.stat().st_size == original_len
        return data

    monkeypatch.setattr(os, "read", spy_read)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert mutated
    assert "changed_during_read" in str(exc_info.value)


def test_loader_rejects_symlink_control_dir(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "domain-schema.yaml").write_text(PLAN_EXAMPLE_YAML, encoding="utf-8")
    (vault / ".octopus-kb").symlink_to(outside)

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "control_dir_unsafe" in str(exc_info.value)


def test_scalar_int_and_list_types_and_universal_variant_group(tmp_path: Path):
    vault = tmp_path / "vault"
    _write_schema(
        vault,
        """\
version: 1
domain: pump_service
entity_types:
  repair_guide:
    required_fields: [fault_mode]
    field_types: { fault_mode: str, rev_num: int, steps: list }
governance_checks:
  distinct_variant: { entity_types: [repair_guide], key_field: fault_mode }
""",
    )
    schema = load_domain_schema(vault)
    assert schema is not None

    # Valid int (-18 digits, 18 digits) and valid list
    ok = _make_page(
        "wiki/ok.md",
        "Guide OK",
        {
            "title": "Guide OK",
            "entity_type": "repair_guide",
            "entity_id": "RG-1",
            "fault_mode": "ok_mode",
            "rev_num": "-123456789012345678",
            "steps": ["step 1"],
        },
    )
    assert lint_domain_pages([ok], build_domain_index([ok], schema)) == []

    # Invalid int (19 digits, float string) and invalid list (scalar string)
    for bad_rev in ("1234567890123456789", "1.5", "true"):
        bad = _make_page(
            "wiki/bad.md",
            "Guide Bad",
            {
                "title": "Guide Bad",
                "entity_type": "repair_guide",
                "entity_id": "RG-2",
                "fault_mode": "bad_mode",
                "rev_num": bad_rev,
            },
        )
        assert [f.code for f in lint_domain_pages([bad], build_domain_index([bad], schema))] == [
            "DOMAIN_INVALID_FIELD"
        ]

    bad_list = _make_page(
        "wiki/badlist.md",
        "Guide BadList",
        {
            "title": "Guide BadList",
            "entity_type": "repair_guide",
            "entity_id": "RG-3",
            "fault_mode": "bad_list_mode",
            "steps": "not-a-list",
        },
    )
    assert [f.code for f in lint_domain_pages([bad_list], build_domain_index([bad_list], schema))] == [
        "DOMAIN_INVALID_FIELD"
    ]

    # Universal page in a group of 3 (two disjoint scoped + one universal) -> all 3 reported!
    univ_group = [
        _make_page(
            "wiki/u1.md",
            "Guide U1",
            {"title": "Guide U1", "entity_type": "repair_guide", "entity_id": "U-1", "fault_mode": "u_mode", "applies_to": ["PX-100"]},
        ),
        _make_page(
            "wiki/u2.md",
            "Guide U2",
            {"title": "Guide U2", "entity_type": "repair_guide", "entity_id": "U-2", "fault_mode": "u_mode", "applies_to": ["PX-200"]},
        ),
        _make_page(
            "wiki/u3.md",
            "Guide U3",
            {"title": "Guide U3", "entity_type": "repair_guide", "entity_id": "U-3", "fault_mode": "u_mode"},
        ),
    ]
    findings = lint_domain_pages(univ_group, build_domain_index(univ_group, schema))
    assert [(f.path, f.code) for f in findings] == [
        ("wiki/u1.md", "DOMAIN_UNDIFFERENTIATED_VARIANT"),
        ("wiki/u2.md", "DOMAIN_UNDIFFERENTIATED_VARIANT"),
        ("wiki/u3.md", "DOMAIN_UNDIFFERENTIATED_VARIANT"),
    ]


def test_loader_returns_none_for_symlink_control_dir_without_schema(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    empty_dir = tmp_path / "empty_ctrl"
    empty_dir.mkdir()
    (vault / ".octopus-kb").symlink_to(empty_dir)

    assert load_domain_schema(vault) is None


def test_loader_rejects_regular_file_control_dir(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".octopus-kb").write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    _assert_bounded_oneline(exc_info.value, forbidden="not a directory")


# --- Code review round 2 regressions: B1, B2, B3, B4, N1 ---


@pytest.mark.parametrize(
    "label,yaml_text,secret",
    [
        (
            "scanner_value_error_unicode_escape",
            'version: 1\ndomain: "SECRET_ESC_\\U00110000"\nentity_types: {}\n',
            "SECRET_ESC_",
        ),
        (
            "escaped_unpaired_surrogate_domain",
            'version: 1\ndomain: "SECRET_SURR_\\uD800"\nentity_types: {}\n',
            "SECRET_SURR_",
        ),
        (
            "escaped_unpaired_surrogate_field",
            'version: 1\ndomain: pump_service\nentity_types:\n  pump:\n    required_fields: ["SECRET_F_\\uDC00"]\n',
            "SECRET_F_",
        ),
    ],
)
def test_b1_loader_rejects_yaml_scanner_value_error_and_unpaired_surrogates(
    tmp_path: Path, label: str, yaml_text: str, secret: str
):
    vault = tmp_path / label
    _write_schema(vault, yaml_text)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    _assert_bounded_oneline(exc_info.value, forbidden=secret)


@pytest.mark.parametrize("fail_call", [1, 2, 3])
def test_b2_fstat_oserror_converted_to_bounded_domain_schema_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_call: int
):
    import errno as _errno

    vault = tmp_path / f"fstat_{fail_call}"
    _write_schema(vault, PLAN_EXAMPLE_YAML)
    real_fstat = os.fstat
    seen = {"n": 0}

    def flaky_fstat(fd):
        seen["n"] += 1
        if seen["n"] == fail_call:
            raise OSError(_errno.EIO, "simulated fstat I/O failure SECRET_OS_MSG")
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", flaky_fstat)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert seen["n"] == fail_call
    assert f"errno={_errno.EIO}" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value, forbidden="SECRET_OS_MSG")


@pytest.mark.parametrize("fail_close_call", [1, 2, 3])
def test_b2_each_fd_close_failure_alone_raises_domain_schema_error_without_fd_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_close_call: int
):
    """B2: each of root_fd (1), leaf_fd (2), ctrl_fd (3) failing ALONE on close raises DomainSchemaError
    and still releases every opened descriptor."""
    import errno as _errno

    vault = tmp_path / f"close_{fail_close_call}"
    _write_schema(vault, PLAN_EXAMPLE_YAML)

    real_open = os.open
    real_close = os.close
    opened_fds: list[int] = []
    closed_fds: list[int] = []
    close_calls = {"n": 0}

    def spy_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened_fds.append(fd)
        return fd

    def spy_close(fd):
        close_calls["n"] += 1
        closed_fds.append(fd)
        real_close(fd)
        if close_calls["n"] == fail_close_call:
            raise OSError(_errno.EIO, f"simulated close failure #{fail_close_call}")

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "close", spy_close)

    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert close_calls["n"] >= fail_close_call
    assert f"errno={_errno.EIO}" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value)
    assert set(opened_fds) == set(closed_fds), f"leaked fds: {set(opened_fds) - set(closed_fds)}"


def test_b2_close_oserror_does_not_mask_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """B2: when an error occurs on ctrl_fd/leaf_fd, a failing cleanup close must not mask it."""
    import errno as _errno

    vault_sym = tmp_path / "sym"
    (vault_sym / ".octopus-kb").mkdir(parents=True)
    (vault_sym / ".octopus-kb" / "domain-schema.yaml").symlink_to(vault_sym / "missing.yaml")

    real_close = os.close
    close_calls = {"n": 0}

    def close_fails_on_ctrl_cleanup(fd):
        close_calls["n"] += 1
        real_close(fd)
        # 1st close is root_fd (succeeds), 2nd close is ctrl_fd cleanup during symlink_rejected
        if close_calls["n"] == 2:
            raise OSError(_errno.EIO, "ctrl close failed during cleanup")

    monkeypatch.setattr(os, "close", close_fails_on_ctrl_cleanup)
    with pytest.raises(DomainSchemaError) as exc_sym:
        load_domain_schema(vault_sym)
    assert close_calls["n"] == 2
    assert "symlink_rejected" in str(exc_sym.value)


def test_n7_control_dir_disappearing_after_schema_observed_raises_control_dir_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """N7: once domain-schema.yaml is positively observed, control_dir disappearing must error, not return None."""
    vault = tmp_path / "disappear"
    _write_schema(vault, PLAN_EXAMPLE_YAML)
    ctrl_dir = (vault / ".octopus-kb").resolve()

    real_lstat = os.lstat
    calls = {"ctrl_missing": False}

    def flaky_lstat(path, *args, **kwargs):
        if Path(path) == ctrl_dir:
            calls["ctrl_missing"] = True
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", flaky_lstat)
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert calls["ctrl_missing"] is True
    assert "control_dir_changed" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value)


@pytest.mark.parametrize(
    "field_name,bad_type",
    [
        ("entity_id", "int"),
        ("entity_type", "bool"),
        ("negative_constraints", "bool"),
        ("applies_to", "int"),
        ("relations", "str"),
        ("component", "int"),
        ("variant", "float"),
    ],
)
def test_b3_incompatible_reserved_field_type_declarations_rejected_at_load(
    tmp_path: Path, field_name: str, bad_type: str
):
    vault = tmp_path / f"bad_{field_name}_{bad_type}"
    _write_schema(
        vault,
        (
            "version: 1\n"
            "domain: pump_service\n"
            "entity_types:\n"
            "  pump:\n"
            f"    field_types: {{ {field_name}: {bad_type} }}\n"
        ),
    )
    with pytest.raises(DomainSchemaError) as exc_info:
        load_domain_schema(vault)
    assert "reserved_field_type_conflict" in str(exc_info.value)
    _assert_bounded_oneline(exc_info.value)


def test_b3_compatible_reserved_field_type_declarations_allowed_and_keep_scope_rules(
    tmp_path: Path,
):
    vault = tmp_path / "compat"
    _write_schema(
        vault,
        """\
version: 1
domain: pump_service
entity_types:
  pump:
    field_types:
      entity_type: str
      entity_id: str
      component: str
      variant: str
      applies_to: list
      negative_constraints: list
      relations: list
""",
    )
    schema = load_domain_schema(vault)
    assert schema is not None
    # Specialized single-string applies_to expansion remains intact!
    page = _make_page(
        "wiki/p1.md",
        "Pump One",
        {
            "title": "Pump One",
            "entity_type": "pump",
            "entity_id": "P-1",
            "component": "seal",
            "variant": "v1",
            "applies_to": "PX-100",
            "negative_constraints": ["Do not run dry"],
        },
    )
    idx = build_domain_index([page], schema)
    assert lint_domain_pages([page], idx) == []
    assert idx.entries["wiki/p1.md"].applies_to == ("PX-100",)


def test_b4_optional_and_required_distinct_variant_key_field_matrix(tmp_path: Path):
    # Optional key_field ('mode' NOT in required_fields) tested through real frontmatter parsing
    vault_opt = tmp_path / "opt"
    _write_schema(
        vault_opt,
        """\
version: 1
domain: pump_service
entity_types:
  repair_guide: {}
governance_checks:
  distinct_variant: { entity_types: [repair_guide], key_field: mode }
""",
    )
    schema_opt = load_domain_schema(vault_opt)
    assert schema_opt is not None

    opt_cases = [
        ("absent.md", "", []),
        ("empty_quoted.md", 'mode: ""\n', [("DOMAIN_INVALID_FIELD", "error")]),
        ("blank_quoted.md", 'mode: "    "\n', [("DOMAIN_INVALID_FIELD", "error")]),
        ("empty_list.md", "mode: []\n", [("DOMAIN_INVALID_FIELD", "error")]),
        ("bare_empty.md", "mode:\n", [("DOMAIN_INVALID_FIELD", "error")]),
        ("nonempty_list.md", "mode: [abc]\n", [("DOMAIN_INVALID_FIELD", "error")]),
        ("mapping.md", "mode: {k: v}\n", [("DOMAIN_INVALID_FIELD", "error")]),
        ("valid_str.md", "mode: leak\n", []),
    ]
    for idx_i, (fname, mode_line, expected) in enumerate(opt_cases):
        case_vault = tmp_path / f"opt_case_{idx_i}"
        (case_vault / "wiki").mkdir(parents=True)
        (case_vault / "wiki" / fname).write_text(
            "---\n"
            'title: "Guide"\n'
            "entity_type: repair_guide\n"
            f"entity_id: RG-OPT-{idx_i}\n"
            f"{mode_line}"
            "---\nBody.\n",
            encoding="utf-8",
        )
        pages = ObsidianStore(case_vault).list_page_records()
        didx = build_domain_index(pages, schema_opt)
        got = [(f.code, f.severity) for f in lint_domain_pages(pages, didx)]
        assert got == expected, (fname, mode_line, got)

    # Required key_field ('mode' IN required_fields): required-field precedence preserved!
    vault_req = tmp_path / "req"
    _write_schema(
        vault_req,
        """\
version: 1
domain: pump_service
entity_types:
  repair_guide:
    required_fields: [mode]
governance_checks:
  distinct_variant: { entity_types: [repair_guide], key_field: mode }
""",
    )
    schema_req = load_domain_schema(vault_req)
    assert schema_req is not None

    req_cases = [
        ("absent.md", "", [("DOMAIN_MISSING_REQUIRED_FIELD", "error")]),
        ("empty_quoted.md", 'mode: ""\n', [("DOMAIN_MISSING_REQUIRED_FIELD", "error")]),
        ("blank_quoted.md", 'mode: "   "\n', [("DOMAIN_MISSING_REQUIRED_FIELD", "error")]),
        ("empty_list.md", "mode: []\n", [("DOMAIN_MISSING_REQUIRED_FIELD", "error")]),
        ("bare_empty.md", "mode:\n", [("DOMAIN_MISSING_REQUIRED_FIELD", "error")]),
        ("nonempty_list.md", "mode: [abc]\n", [("DOMAIN_INVALID_FIELD", "error")]),
        ("valid_str.md", "mode: leak\n", []),
    ]
    for idx_i, (fname, mode_line, expected) in enumerate(req_cases):
        case_vault = tmp_path / f"req_case_{idx_i}"
        (case_vault / "wiki").mkdir(parents=True)
        (case_vault / "wiki" / fname).write_text(
            "---\n"
            'title: "Guide"\n'
            "entity_type: repair_guide\n"
            f"entity_id: RG-REQ-{idx_i}\n"
            f"{mode_line}"
            "---\nBody.\n",
            encoding="utf-8",
        )
        pages = ObsidianStore(case_vault).list_page_records()
        didx = build_domain_index(pages, schema_req)
        got = [(f.code, f.severity) for f in lint_domain_pages(pages, didx)]
        assert got == expected, (fname, mode_line, got)


def test_n1_201_char_entity_id_stays_in_id_table_and_resolves_to_ineligible(tmp_path: Path):
    schema = _load_plan_schema(tmp_path)
    long_id = "S" * 201
    pages = [
        _make_page(
            "wiki/sp_long.md",
            "Long ID Spec",
            {
                "title": "Long ID Spec",
                "entity_type": "spec_sheet",
                "entity_id": long_id,
            },
        ),
        _make_page(
            "wiki/rg_ref.md",
            "Guide Ref",
            {
                "title": "Guide Ref",
                "entity_type": "repair_guide",
                "entity_id": "RG-1",
                "component": "seal",
                "fault_mode": "leak",
                "relations": [
                    # references_spec has dangling: warning, so missing would be warning,
                    # whereas ineligible MUST be error (DOMAIN_INELIGIBLE_RELATION_TARGET)!
                    {"type": "references_spec", "target": long_id},
                ],
            },
        ),
    ]
    index = build_domain_index(pages, schema)
    assert index.id_table[long_id] == ("wiki/sp_long.md",)
    assert index.identity_valid["wiki/sp_long.md"] is False
    rels = index.entries["wiki/rg_ref.md"].resolved_relations
    assert len(rels) == 1
    assert rels[0].outcome == "ineligible"
    assert rels[0].finding_code == "DOMAIN_INELIGIBLE_RELATION_TARGET"
    assert rels[0].finding_severity == "error"
    findings = lint_domain_pages(pages, index)
    assert [(f.path, f.code, f.severity) for f in findings] == [
        ("wiki/rg_ref.md", "DOMAIN_INELIGIBLE_RELATION_TARGET", "error"),
        ("wiki/sp_long.md", "DOMAIN_INVALID_FIELD", "error"),
    ]



# --- Code review round 3 regressions: N8 (Zl/Zp line separators) & N9 (inline-comment fixture) ---

COMMENTED_PUMP_SCHEMA_YAML = """\
version: 1
domain: pump_service  # display label recorded in manifest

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
  references_spec: { from: [repair_guide], to: [spec_sheet],   dangling: warning }  # advisory spec link

governance_checks:
  distinct_variant: { entity_types: [repair_guide], key_field: fault_mode }
  min_title_chars: 4  # minimum title length when component is empty
"""
COMMENTED_PUMP_SCHEMA_SHA256 = (
    "2510d2679108ac3564651fbfcebf672cb902767ff85b91da19d122a0fc180fc9"
)


def test_n9_inline_comment_schema_fixture_loads_with_fixed_sha256(tmp_path: Path):
    vault = tmp_path / "commented_schema"
    vault.mkdir()
    raw = COMMENTED_PUMP_SCHEMA_YAML.encode("utf-8")
    assert hashlib.sha256(raw).hexdigest() == COMMENTED_PUMP_SCHEMA_SHA256
    _write_schema(vault, raw)

    schema = load_domain_schema(vault)
    assert schema is not None
    assert schema.version == 1
    assert schema.domain == "pump_service"
    assert schema.sha256 == COMMENTED_PUMP_SCHEMA_SHA256
    assert set(schema.entity_types) == {"fault_code", "repair_guide", "spec_sheet"}
    assert set(schema.relation_types) == {"maps_to", "sub_guide", "references_spec"}
    assert schema.relation_types["references_spec"].dangling == "warning"
    assert schema.governance_checks.min_title_chars == 4
    assert schema.governance_checks.distinct_variant is not None
    assert schema.governance_checks.distinct_variant.key_field == "fault_mode"


@pytest.mark.parametrize(
    "sep_label,escaped_sep",
    [
        ("line_separator_u2028", "\\u2028"),
        ("paragraph_separator_u2029", "\\u2029"),
    ],
)
def test_n8_unicode_line_and_paragraph_separators_rejected_in_entity_id_and_relations(
    tmp_path: Path, sep_label: str, escaped_sep: str
):
    # 1. Parser-backed entity_id containing U+2028 / U+2029 -> DOMAIN_INVALID_FIELD, identity invalid, 0 typed edges
    vault_id = tmp_path / f"eid_{sep_label}"
    (vault_id / "wiki").mkdir(parents=True)
    _write_schema(vault_id, PLAN_EXAMPLE_YAML)
    (vault_id / "wiki" / "spec.md").write_text(
        "---\n"
        'title: "Spec Sheet"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-1\n"
        "---\n",
        encoding="utf-8",
    )
    (vault_id / "wiki" / "guide.md").write_text(
        "---\n"
        'title: "Seal Guide"\n'
        "entity_type: repair_guide\n"
        f'entity_id: "RG{escaped_sep}201"\n'
        "component: seal\n"
        "fault_mode: leak\n"
        "relations:\n"
        "  - type: references_spec\n"
        "    target: SP-1\n"
        "---\n",
        encoding="utf-8",
    )
    schema = load_domain_schema(vault_id)
    assert schema is not None
    pages = ObsidianStore(vault_id).list_page_records()
    idx = build_domain_index(pages, schema)
    assert idx.identity_valid["wiki/guide.md"] is False
    assert idx.typed_edges == ()
    assert [(f.path, f.code, f.severity) for f in lint_domain_pages(pages, idx)] == [
        ("wiki/guide.md", "DOMAIN_INVALID_FIELD", "error")
    ]

    # 2. Parser-backed relation target and note containing U+2028 / U+2029 -> DOMAIN_INVALID_RELATION, 0 typed edges
    vault_rel = tmp_path / f"rel_{sep_label}"
    (vault_rel / "wiki").mkdir(parents=True)
    _write_schema(vault_rel, PLAN_EXAMPLE_YAML)
    (vault_rel / "wiki" / "spec.md").write_text(
        "---\n"
        'title: "Spec Sheet"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-1\n"
        "---\n",
        encoding="utf-8",
    )
    (vault_rel / "wiki" / "guide.md").write_text(
        "---\n"
        'title: "Seal Guide"\n'
        "entity_type: repair_guide\n"
        "entity_id: RG-201\n"
        "component: seal\n"
        "fault_mode: leak\n"
        "relations:\n"
        "  - type: references_spec\n"
        f'    target: "SP{escaped_sep}1"\n'
        "  - type: references_spec\n"
        "    target: SP-1\n"
        f'    note: "check{escaped_sep}seal"\n'
        "---\n",
        encoding="utf-8",
    )
    schema_rel = load_domain_schema(vault_rel)
    assert schema_rel is not None
    pages_rel = ObsidianStore(vault_rel).list_page_records()
    idx_rel = build_domain_index(pages_rel, schema_rel)
    assert idx_rel.identity_valid["wiki/guide.md"] is True
    assert idx_rel.typed_edges == ()
    assert [r.outcome for r in idx_rel.entries["wiki/guide.md"].resolved_relations] == [
        "invalid",
        "invalid",
    ]
    assert [(f.path, f.code, f.severity) for f in lint_domain_pages(pages_rel, idx_rel)] == [
        ("wiki/guide.md", "DOMAIN_INVALID_RELATION", "error"),
        ("wiki/guide.md", "DOMAIN_INVALID_RELATION", "error"),
    ]
