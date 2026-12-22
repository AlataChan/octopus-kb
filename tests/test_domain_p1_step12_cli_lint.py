"""Step 1.2 tests: CLI domain lint composition, flags, exit-code matrix, escaping,
schema validation, and isolation of lint_pages/validate/apply/vault-summary/propose."""

from __future__ import annotations

import importlib.resources as resources
import json
from pathlib import Path

import jsonschema
import pytest

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.llm import ChatClient, ChatResponse

REPO_ROOT = Path(__file__).resolve().parents[1]

SAMPLE_SCHEMA = """\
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


def _seed_base_vault(vault: Path, *, schema_text: str | None = SAMPLE_SCHEMA) -> None:
    (vault / "wiki").mkdir(parents=True, exist_ok=True)
    (vault / "raw").mkdir(parents=True, exist_ok=True)
    (vault / "AGENTS.md").write_text(
        '---\ntitle: "Schema"\ntype: meta\nlang: en\nrole: schema\nlayer: wiki\nsummary: "Schema."\ntags: []\n---\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "LOG.md").write_text(
        '---\ntitle: "LOG"\ntype: log\nlang: en\nrole: log\nlayer: wiki\nsummary: "Log."\ntags: []\n---\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "INDEX.md").write_text(
        '---\ntitle: "INDEX"\ntype: meta\nlang: en\nrole: index\nlayer: wiki\nsummary: "Index."\ntags: []\n---\n# Index\n\n- [[LOG]]\n',
        encoding="utf-8",
    )
    if schema_text is not None:
        (vault / ".octopus-kb").mkdir(parents=True, exist_ok=True)
        (vault / ".octopus-kb" / "domain-schema.yaml").write_text(schema_text, encoding="utf-8")


def _add_page(vault: Path, rel: str, fm_lines: list[str], body: str = "", *, link_in_index: bool = True) -> None:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "\n".join(fm_lines) + "\n---\n" + body, encoding="utf-8")
    if link_in_index:
        index_path = vault / "wiki" / "INDEX.md"
        index_path.write_text(
            index_path.read_text(encoding="utf-8") + f"- [[{rel}]]\n",
            encoding="utf-8",
        )


def _validate_lint_json(payload: dict) -> None:
    repo_schema = json.loads((REPO_ROOT / "schemas" / "cli" / "lint.json").read_text(encoding="utf-8"))
    pkg_schema = json.loads(
        resources.files("octopus_kb_compound").joinpath("_schemas", "cli", "lint.json").read_text(encoding="utf-8")
    )
    assert repo_schema == pkg_schema
    for schema in (repo_schema, pkg_schema):
        errors = list(jsonschema.Draft202012Validator(schema).iter_errors(payload))
        assert not errors, [e.message for e in errors]


def test_lint_cli_schema_mirror_matches_and_rejects_invalid_severity():
    repo_bytes = (REPO_ROOT / "schemas" / "cli" / "lint.json").read_bytes()
    pkg_bytes = resources.files("octopus_kb_compound").joinpath("_schemas", "cli", "lint.json").read_bytes()
    assert repo_bytes == pkg_bytes
    schema = json.loads(repo_bytes.decode("utf-8"))

    bad_payload = {
        "findings": [
            {"code": "DOMAIN_SHORT_TITLE", "path": "wiki/a.md", "message": "short", "severity": "info"}
        ]
    }
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(bad_payload))


def test_lint_domain_only_without_schema_exits_2(tmp_path: Path, capsys):
    vault = tmp_path / "vault"
    _seed_base_vault(vault, schema_text=None)

    rc = cli_main(["lint", str(vault), "--domain-only"])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "domain_schema_missing" in captured.err
    assert "\n" not in captured.err.strip()

    rc_json = cli_main(["lint", str(vault), "--domain-only", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == 2
    assert captured_json.out == ""
    assert captured_json.err.strip()


def test_lint_invalid_schema_exits_2_no_partial_stdout_no_secret_echo(tmp_path: Path, capsys):
    vault = tmp_path / "vault"
    _seed_base_vault(vault, schema_text="version: 3\ndomain: SECRET_LEAK_TOKEN\nentity_types: {}\n")

    rc = cli_main(["lint", str(vault), "--json"])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert captured.err.strip()
    assert "\n" not in captured.err.strip()
    assert "SECRET_LEAK_TOKEN" not in captured.err


def test_lint_pages_api_unchanged_even_when_domain_schema_exists(tmp_path: Path):
    vault = tmp_path / "vault"
    _seed_base_vault(vault)
    _add_page(
        vault,
        "wiki/short.md",
        [
            'title: "P1"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Spec."',
            "tags: []",
            "entity_type: unknown_bad_type",
        ],
    )
    pages = ObsidianStore(vault).view().pages
    assert lint_pages(pages, vault_root=vault) == []


def test_lint_every_domain_code_positive_and_negative_via_cli(tmp_path: Path, capsys):
    # Clean vault (negative case for every single domain code)
    clean_vault = tmp_path / "clean"
    _seed_base_vault(clean_vault)
    _add_page(
        clean_vault,
        "wiki/fc1.md",
        [
            'title: "Fault Code 101"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Fault 101."',
            "tags: []",
            "entity_type: fault_code",
            "entity_id: FC-101",
            "applies_to: [PX-100]",
            "relations:",
            "  - type: maps_to",
            "    target: RG-101",
        ],
    )
    _add_page(
        clean_vault,
        "wiki/rg1.md",
        [
            'title: "Seal Repair Guide"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Repair seal."',
            "tags: []",
            "entity_type: repair_guide",
            "entity_id: RG-101",
            "component: seal",
            "fault_mode: seal_leak",
            "has_diagram: true",
            "torque_nm: 35.5",
            "applies_to: [PX-100]",
            "relations:",
            "  - type: references_spec",
            "    target: SP-101",
        ],
    )
    _add_page(
        clean_vault,
        "wiki/sp1.md",
        [
            'title: "Torque Specification"',
            "type: entity",
            "lang: en",
            "role: entity",
            "layer: wiki",
            'summary: "Torque spec."',
            "tags: []",
            "entity_type: spec_sheet",
            "entity_id: SP-101",
        ],
    )
    rc_clean = cli_main(["lint", str(clean_vault), "--json"])
    out_clean = json.loads(capsys.readouterr().out)
    assert rc_clean == 0
    assert out_clean["findings"] == []
    _validate_lint_json(out_clean)

    # Vault triggering EVERY domain finding code in §4.2
    bad_vault = tmp_path / "bad"
    _seed_base_vault(bad_vault)
    # 1. DOMAIN_UNKNOWN_ENTITY_TYPE
    _add_page(
        bad_vault,
        "wiki/unknown_et.md",
        [
            'title: "Unknown Entity"',
            "type: entity",
            "lang: en",
            "role: entity",
            "layer: wiki",
            'summary: "Unknown."',
            "tags: []",
            "entity_type: bogus_type",
            "entity_id: BOGUS-1",
        ],
    )
    # 2. DOMAIN_MISSING_REQUIRED_FIELD (missing component & fault_mode)
    _add_page(
        bad_vault,
        "wiki/missing_req.md",
        [
            'title: "Missing Req Guide"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Missing fields."',
            "tags: []",
            "entity_type: repair_guide",
            "entity_id: RG-MISS",
        ],
    )
    # 3. DOMAIN_INVALID_FIELD (bad float)
    _add_page(
        bad_vault,
        "wiki/invalid_field.md",
        [
            'title: "Invalid Float Guide"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Bad float."',
            "tags: []",
            "entity_type: repair_guide",
            "entity_id: RG-INV",
            "component: seal",
            "fault_mode: inv_mode",
            "torque_nm: 1e4",
        ],
    )
    # 4. DOMAIN_DUPLICATE_ENTITY_ID
    for idx in (1, 2):
        _add_page(
            bad_vault,
            f"wiki/dup_{idx}.md",
            [
                f'title: "Dup Spec {idx}"',
                "type: entity",
                "lang: en",
                "role: entity",
                "layer: wiki",
                'summary: "Dup."',
                "tags: []",
                "entity_type: spec_sheet",
                "entity_id: SP-DUP",
            ],
        )
    # 5. All 5 relation codes from a valid fault_code
    _add_page(
        bad_vault,
        "wiki/untyped.md",
        [
            'title: "Untyped Note"',
            "type: note",
            "lang: en",
            "role: note",
            "layer: wiki",
            'summary: "Untyped."',
            "tags: []",
        ],
    )
    _add_page(
        bad_vault,
        "wiki/sp_ok.md",
        [
            'title: "Valid Spec Sheet"',
            "type: entity",
            "lang: en",
            "role: entity",
            "layer: wiki",
            'summary: "Spec."',
            "tags: []",
            "entity_type: spec_sheet",
            "entity_id: SP-OK",
        ],
    )
    _add_page(
        bad_vault,
        "wiki/fc_rels.md",
        [
            'title: "Fault Relations"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Relations."',
            "tags: []",
            "entity_type: fault_code",
            "entity_id: FC-REL",
            "applies_to: [PX-100]",
            "relations:",
            "  - type: nope_rel",
            "    target: SP-OK",
            "  - type: maps_to",
            "    target: page:wiki/untyped.md",
            "  - type: maps_to",
            "    target: SP-DUP",
            "  - type: maps_to",
            "    target: SP-OK",
            "  - type: maps_to",
            "    target: RG-MISSING",
        ],
    )
    # 6. DOMAIN_UNDIFFERENTIATED_VARIANT
    for idx in (1, 2):
        _add_page(
            bad_vault,
            f"wiki/var_{idx}.md",
            [
                f'title: "Seal Variant {idx}"',
                "type: concept",
                "lang: en",
                "role: concept",
                "layer: wiki",
                'summary: "Variant."',
                "tags: []",
                "entity_type: repair_guide",
                f"entity_id: RG-VAR-{idx}",
                "component: seal",
                "fault_mode: clash_mode",
                "applies_to: [PX-100]",
            ],
        )
    # 7. DOMAIN_SHORT_TITLE
    _add_page(
        bad_vault,
        "wiki/short.md",
        [
            'title: "P1"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Short."',
            "tags: []",
            "entity_type: spec_sheet",
            "entity_id: SP-SHORT",
        ],
    )

    rc_bad = cli_main(["lint", str(bad_vault), "--json"])
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    _validate_lint_json(out_bad)

    expected_codes = {
        "DOMAIN_UNKNOWN_ENTITY_TYPE",
        "DOMAIN_MISSING_REQUIRED_FIELD",
        "DOMAIN_INVALID_FIELD",
        "DOMAIN_DUPLICATE_ENTITY_ID",
        "DOMAIN_INVALID_RELATION",
        "DOMAIN_INELIGIBLE_RELATION_TARGET",
        "DOMAIN_AMBIGUOUS_RELATION",
        "DOMAIN_RELATION_ENDPOINT_MISMATCH",
        "DOMAIN_DANGLING_RELATION",
        "DOMAIN_UNDIFFERENTIATED_VARIANT",
        "DOMAIN_SHORT_TITLE",
    }
    found_codes = {row["code"] for row in out_bad["findings"]}
    assert expected_codes.issubset(found_codes), expected_codes - found_codes
    for row in out_bad["findings"]:
        if row["code"].startswith("DOMAIN_"):
            assert row["severity"] in ("error", "warning")
            assert "provenance" in row


def test_lint_domain_only_and_fail_on_exit_code_matrix(tmp_path: Path, capsys):
    # Case A: core finding (ORPHAN_PAGE) + domain warning (DOMAIN_SHORT_TITLE), NO domain error
    vault_mix = tmp_path / "mix"
    _seed_base_vault(vault_mix)
    _add_page(
        vault_mix,
        "wiki/p1.md",
        [
            'title: "P1"',
            "type: concept",
            "lang: en",
            "role: concept",
            "layer: wiki",
            'summary: "Short orphan."',
            "tags: []",
            "entity_type: spec_sheet",
            "entity_id: SP-1",
        ],
        link_in_index=False,  # triggers core ORPHAN_PAGE
    )

    # Default (--fail-on any): core + domain, rc=1, core comes BEFORE domain
    rc = cli_main(["lint", str(vault_mix), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert [r["code"] for r in data["findings"]] == ["ORPHAN_PAGE", "DOMAIN_SHORT_TITLE"]
    assert "severity" not in data["findings"][0]
    assert data["findings"][1]["severity"] == "warning"
    _validate_lint_json(data)

    # --fail-on error: core finding counts as error -> rc=1
    rc = cli_main(["lint", str(vault_mix), "--fail-on", "error", "--json"])
    capsys.readouterr()
    assert rc == 1

    # --domain-only --fail-on any: only domain warning -> rc=1
    rc = cli_main(["lint", str(vault_mix), "--domain-only", "--fail-on", "any", "--json"])
    data_do = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert [r["code"] for r in data_do["findings"]] == ["DOMAIN_SHORT_TITLE"]

    # --domain-only --fail-on error: only domain warning -> rc=0!
    rc = cli_main(["lint", str(vault_mix), "--domain-only", "--fail-on", "error", "--json"])
    data_do_err = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert [r["code"] for r in data_do_err["findings"]] == ["DOMAIN_SHORT_TITLE"]

    # Case B: clean core + domain warning only -> --fail-on error exits 0, --fail-on any exits 1
    vault_warn = tmp_path / "warn_only"
    _seed_base_vault(vault_warn)
    _add_page(
        vault_warn,
        "wiki/p2.md",
        [
            'title: "P2"',
            "type: entity",
            "lang: en",
            "role: entity",
            "layer: wiki",
            'summary: "Short."',
            "tags: []",
            "entity_type: spec_sheet",
            "entity_id: SP-2",
        ],
    )
    assert cli_main(["lint", str(vault_warn), "--fail-on", "any"]) == 1
    capsys.readouterr()
    assert cli_main(["lint", str(vault_warn), "--fail-on", "error"]) == 0
    capsys.readouterr()

    # Case C: domain error present -> all 4 combinations exit 1
    vault_err = tmp_path / "dom_err"
    _seed_base_vault(vault_err)
    _add_page(
        vault_err,
        "wiki/err.md",
        [
            'title: "Bad Type"',
            "type: entity",
            "lang: en",
            "role: entity",
            "layer: wiki",
            'summary: "Bad."',
            "tags: []",
            "entity_type: undeclared_t",
            "entity_id: E-1",
        ],
    )
    for flags in ([], ["--fail-on", "error"], ["--domain-only"], ["--domain-only", "--fail-on", "error"]):
        assert cli_main(["lint", str(vault_err), *flags]) == 1
        capsys.readouterr()


def test_lint_text_escapes_control_chars_on_domain_rows_only(tmp_path: Path, capsys):
    vault = tmp_path / "vault"
    _seed_base_vault(vault)
    # Path with tab character + entity_type with tab/newline inside message
    tab_rel = "wiki/tab\tname.md"
    _add_page(
        vault,
        tab_rel,
        [
            'title: "Tab Page"',
            "type: entity",
            "lang: en",
            "role: entity",
            "layer: wiki",
            'summary: "Tab."',
            "tags: []",
            'entity_type: "bad\\ttype\\nline"',
            "entity_id: SP-TAB",
        ],
        link_in_index=False,
    )

    rc_text = cli_main(["lint", str(vault), "--domain-only"])
    text_out = capsys.readouterr().out.splitlines()
    assert rc_text == 1
    assert len(text_out) == 1
    cols = text_out[0].split("\t")
    assert len(cols) == 3, f"escaped domain line must keep 3 TSV columns: {text_out[0]!r}"
    assert cols[0] == "DOMAIN_UNKNOWN_ENTITY_TYPE"
    assert "\\u0009" in cols[1]
    assert "\\u0009" in cols[2] and "\\u000a" in cols[2]

    # JSON preserves raw values
    rc_json = cli_main(["lint", str(vault), "--domain-only", "--json"])
    json_out = json.loads(capsys.readouterr().out)
    assert rc_json == 1
    assert json_out["findings"][0]["path"] == tab_rel
    assert "\t" in json_out["findings"][0]["message"]
    assert "\n" in json_out["findings"][0]["message"]


def test_broken_schema_does_not_affect_validate_apply_summary_or_propose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    """§4.5 item 2: validate, apply, vault-summary, and propose (stubbed) behave identically with broken schema."""
    broken_schema = "version: 999\n&bad_anchor: [unterminated\n"

    def _run_workflow(root: Path, *, with_broken_schema: bool) -> dict:
        _seed_base_vault(
            root,
            schema_text=broken_schema if with_broken_schema else None,
        )
        raw_page = root / "raw" / "pump-source.md"
        raw_page.write_text(
            "---\n"
            'title: "Pump Field Report"\n'
            "type: raw_source\n"
            "lang: en\n"
            "role: raw_source\n"
            "layer: source\n"
            "tags: [pump]\n"
            "---\n"
            "Line one describes impeller wear on PX-100.\n",
            encoding="utf-8",
        )

        # 1. vault-summary
        rc_sum = cli_main(["vault-summary", str(root)])
        sum_io = capsys.readouterr()

        # 2. propose (stubbed LLM, zero network calls)
        stub_reply = json.dumps(
            {
                "operations": [
                    {
                        "op": "create_page",
                        "path": "wiki/impeller-wear.md",
                        "frontmatter": {
                            "title": "Impeller Wear",
                            "type": "concept",
                            "lang": "en",
                            "role": "concept",
                            "layer": "wiki",
                            "summary": "Impeller wear notes.",
                            "tags": ["pump"],
                        },
                        "body": "# Impeller Wear\n\nObserved on PX-100.\n",
                        "rationale": "Capture impeller wear.",
                        "confidence": 0.9,
                        "source_span": {
                            "path": "raw/pump-source.md",
                            "start_line": 1,
                            "end_line": 1,
                        },
                    }
                ]
            }
        )

        def fake_chat(self, req, **_kwargs):
            return ChatResponse(
                content=stub_reply,
                model="qwen2.5:7b-instruct",
                input_tokens=50,
                output_tokens=60,
                finish_reason="stop",
            )

        monkeypatch.setattr(ChatClient, "chat", fake_chat)
        rc_prop = cli_main(["propose", str(raw_page), "--vault", str(root), "--json"])
        prop_io = capsys.readouterr()
        assert rc_prop == 0, prop_io
        prop_data = json.loads(prop_io.out)
        prop_path = root / prop_data["path"]

        # 3. validate (dry)
        rc_val = cli_main(["validate", str(prop_path), "--vault", str(root), "--json"])
        val_io = capsys.readouterr()
        val_data = json.loads(val_io.out)

        # 4. validate --apply
        rc_app = cli_main(["validate", str(prop_path), "--vault", str(root), "--apply", "--json"])
        app_io = capsys.readouterr()
        app_data = json.loads(app_io.out)

        return {
            "summary": (rc_sum, sum_io.out, sum_io.err),
            "propose_rc": rc_prop,
            "propose_id": prop_data["proposal_id"],
            "propose_ops": prop_data["operations"],
            "validate": (rc_val, val_data["status"], val_data.get("verdict")),
            "apply": (rc_app, app_data["status"], app_data.get("verdict")),
            "applied_page": (root / "wiki" / "impeller-wear.md").read_text(encoding="utf-8")
            if (root / "wiki" / "impeller-wear.md").exists()
            else None,
        }

    no_schema = _run_workflow(tmp_path / "v_clean", with_broken_schema=False)
    with_broken = _run_workflow(tmp_path / "v_broken", with_broken_schema=True)
    assert with_broken == no_schema
    assert with_broken["summary"][0] == 0
    assert with_broken["propose_rc"] == 0
    assert with_broken["validate"][0] == 0
    assert with_broken["apply"][0] == 0
    assert with_broken["applied_page"] is not None
