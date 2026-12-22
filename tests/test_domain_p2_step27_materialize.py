"""Step 2.7: A1 export-wiki header materialization, config schema mirror, escaping, and exact-byte fixtures."""

from __future__ import annotations

import importlib.resources as resources
import json
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import jsonschema
import pytest

import octopus_kb_compound.export as export_mod
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.config import ConfigError, load_config
from octopus_kb_compound.domain_index import DomainSchemaError, build_domain_index
from octopus_kb_compound.export import (
    _escape_materialize_value,
    _insert_materialized_header,
)
from octopus_kb_compound.proposals import ValidateInputError

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO_ROOT / "mcp"
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))
from octopus_kb_mcp import tools as mcp_tools  # noqa: E402

_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)

_SCHEMA_V2 = (
    "version: 2\n"
    "domain: pump_service\n"
    "entity_types:\n"
    "  fault_code:\n"
    "    required_fields: [applies_to]\n"
    "  repair_guide:\n"
    "    required_fields: [component, fault_mode]\n"
    "  spec_sheet: {}\n"
    "relation_types:\n"
    "  maps_to: { from: [fault_code], to: [repair_guide], dangling: error, expand: true }\n"
    "  references_spec: { from: [repair_guide], to: [spec_sheet], dangling: warning }\n"
)


def test_config_v1_schema_mirror_and_export_section_validation(tmp_path: Path):
    repo_bytes = (REPO_ROOT / "schemas" / "config" / "v1.json").read_bytes()
    pkg_bytes = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "config", "v1.json"
    ).read_bytes()
    assert pkg_bytes == repo_bytes
    schema = json.loads(repo_bytes.decode("utf-8"))

    # Independent parsing: materialize without asset_base_url, asset_base_url without materialize, and both.
    for toml_text, exp_url, exp_mat in (
        ('version = 1\n[export]\nmaterialize = "header"\n', None, "header"),
        ('version = 1\n[export]\nasset_base_url = "https://cdn.example.com/kb"\n', "https://cdn.example.com/kb", "none"),
        (
            'version = 1\n[export]\nasset_base_url = "https://cdn.example.com/kb/"\nmaterialize = "header"\n',
            "https://cdn.example.com/kb",
            "header",
        ),
        ('version = 1\n[export]\nmaterialize = "none"\n', None, "none"),
    ):
        data = tomllib.loads(toml_text)
        jsonschema.validate(data, schema)
        v = tmp_path / f"cfg_{abs(hash(toml_text))}"
        (v / ".octopus-kb").mkdir(parents=True)
        (v / ".octopus-kb" / "config.toml").write_text(toml_text, encoding="utf-8")
        cfg = load_config(v)
        assert cfg.export.asset_base_url == exp_url
        assert cfg.export.materialize == exp_mat

    # Invalid materialize values rejected by both JSON Schema and config loader
    for bad_toml in (
        'version = 1\n[export]\nmaterialize = "sections"\n',
        "version = 1\n[export]\nmaterialize = true\n",
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(tomllib.loads(bad_toml), schema)
        v_bad = tmp_path / f"bad_{abs(hash(bad_toml))}"
        (v_bad / ".octopus-kb").mkdir(parents=True)
        (v_bad / ".octopus-kb" / "config.toml").write_text(bad_toml, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(v_bad)


def test_escape_materialize_value_single_pass_and_hostile_markdown():
    # Pre-escaped punctuation: backslash escaped FIRST so \<http://x\> cannot become an autolink!
    assert _escape_materialize_value(r"\<http://x\>") == r"\\\<http://x\\\>"
    assert _escape_materialize_value("<https://example.com>") == r"\<https://example.com\>"
    assert _escape_materialize_value("[click](https://evil.test)") == r"\[click\]\(https://evil.test\)"
    assert _escape_materialize_value("![img](pic.png)") == r"\!\[img\]\(pic.png\)"
    assert _escape_materialize_value("<script>alert(1)</script>") == r"\<script\>alert\(1\)\</script\>"
    assert _escape_materialize_value("`code` *em* _u_ # h1") == r"\`code\` \*em\* \_u\_ \# h1"
    assert _escape_materialize_value("- leading dash") == r"\- leading dash"
    assert _escape_materialize_value("> leading quote") == r"\> leading quote"
    assert _escape_materialize_value("PX-100") == "PX-100"
    assert _escape_materialize_value("line1\n> break\r\nline3\x00\tlast") == r"line1 \> break line3 last"


def test_insert_materialized_header_bom_first_and_eof_rules():
    header_lf = "> entity_type: spec_sheet\n> entity_id: SP-1\n\n"
    header_crlf = "> entity_type: spec_sheet\r\n> entity_id: SP-1\r\n\r\n"

    # BOM without frontmatter: BOM MUST stay the first character!
    assert _insert_materialized_header("\ufeffBody text.\n", header_lf, newline="\n") == (
        "\ufeff" + header_lf + "Body text.\n"
    )
    # No BOM without frontmatter
    assert _insert_materialized_header("Body text.\n", header_lf, newline="\n") == (
        header_lf + "Body text.\n"
    )
    # BOM with frontmatter: BOM stays at byte 0, header after closing delimiter
    doc_bom_fm = "\ufeff---\ntitle: A\n---\nBody\n"
    assert _insert_materialized_header(doc_bom_fm, header_lf, newline="\n") == (
        "\ufeff---\ntitle: A\n---\n" + header_lf + "Body\n"
    )
    # Closing delimiter at EOF with no trailing newline (LF and CRLF)
    assert _insert_materialized_header("---\ntitle: A\n---", header_lf, newline="\n") == (
        "---\ntitle: A\n---\n" + header_lf
    )
    assert _insert_materialized_header("---\r\ntitle: A\r\n---", header_crlf, newline="\r\n") == (
        "---\r\ntitle: A\r\n---\r\n" + header_crlf
    )


def test_materialize_mode_precedence_and_none_ignores_missing_or_malformed_schema(
    tmp_path: Path, capsys
):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    page_bytes = b'---\ntitle: "Page"\nentity_type: spec_sheet\nentity_id: SP-1\n---\nHello.\n'
    (vault / "wiki" / "p.md").write_bytes(page_bytes)

    # 1. Absent schema: none succeeds byte-identically; header exits 2 without creating out_dir
    out_none = tmp_path / "out_none"
    assert cli_main(["export-wiki", "--vault", str(vault), "--out", str(out_none)]) == 0
    assert (out_none / "wiki" / "p.md").read_bytes() == page_bytes
    capsys.readouterr()

    out_hdr_missing = tmp_path / "out_hdr_missing"
    rc_miss = cli_main(
        ["export-wiki", "--vault", str(vault), "--out", str(out_hdr_missing), "--materialize", "header"]
    )
    io_miss = capsys.readouterr()
    assert rc_miss == 2
    assert io_miss.out == ""
    assert not out_hdr_missing.exists()

    # 2. Malformed schema + config materialize="header":
    #    - default/config mode fails with exit 2 (and MCP fails) without creating out_dir
    #    - CLI `--materialize none` overrides config and succeeds byte-identically!
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(
        "version: 3\ndomain: SECRET_BAD\nentity_types: {}\n", encoding="utf-8"
    )
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n[export]\nmaterialize = "header"\n', encoding="utf-8"
    )

    out_cfg_fail = tmp_path / "out_cfg_fail"
    rc_bad = cli_main(["export-wiki", "--vault", str(vault), "--out", str(out_cfg_fail)])
    io_bad = capsys.readouterr()
    assert rc_bad == 2
    assert "SECRET_BAD" not in io_bad.err
    assert not out_cfg_fail.exists()

    with pytest.raises(DomainSchemaError):
        mcp_tools.export_wiki(vault, tmp_path / "mcp_bad")
    assert not (tmp_path / "mcp_bad").exists()

    out_cli_override_none = tmp_path / "out_override_none"
    rc_ov = cli_main(
        ["export-wiki", "--vault", str(vault), "--out", str(out_cli_override_none), "--materialize", "none"]
    )
    assert rc_ov == 0
    assert (out_cli_override_none / "wiki" / "p.md").read_bytes() == page_bytes
    capsys.readouterr()


def test_materialize_header_exact_bytes_all_fixtures_and_mcp_honors_config(
    tmp_path: Path, capsys
):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw" / "assets").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(_SCHEMA_V2, encoding="utf-8")
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\nmaterialize = "header"\n',
        encoding="utf-8",
    )
    (vault / "raw" / "assets" / "seal.png").write_bytes(_MINIMAL_PNG)

    # Target page stored outside wiki/ and symlinked into wiki/ so domain_index indexes it
    # while _collect_wiki_markdown_files skips symlinks (outside the export set!).
    outside_target = vault / "raw" / "linked-spec.md"
    outside_target.write_text(
        "---\n"
        'title: "Outside Export Target"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-OUT\n"
        "---\n"
        "Outside body.\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "symlink-spec.md").symlink_to(outside_target)

    # In-export target with hostile markdown in title (single-quoted YAML preserves literal \<!)
    target_in_bytes = (
        "---\n"
        "title: 'Spec \\<http://x\\> [link](http://e) ![i](a.png) <b>H</b>'\n"
        "entity_type: spec_sheet\n"
        "entity_id: SP-IN\n"
        "---\n"
        "In-export spec body.\n"
    ).encode("utf-8")
    (vault / "wiki" / "target-in.md").write_bytes(target_in_bytes)

    # 1. LF frontmatter + all fields + image rewriting + hostile markdown values + in-export & out-of-export relations
    lf_bytes = (
        "---\n"
        'title: "Seal Overhaul"\n'
        "aliases:\n"
        '  - "- leading alias"\n'
        "  - '\\<http://x\\>'\n"
        "entity_type: repair_guide\n"
        "entity_id: RG-1\n"
        'component: "> seal *face*"\n'
        "fault_mode: leak\n"
        'variant: "line1\\nline2"\n'
        "applies_to: [PX-100, PX-200]\n"
        "negative_constraints:\n"
        '  - "Do not use <img> or [bad](u)"\n'
        "relations:\n"
        "  - type: references_spec\n"
        "    target: SP-IN\n"
        "  - type: references_spec\n"
        "    target: SP-OUT\n"
        "---\n"
        "# Seal Overhaul\n"
        "![Diagram](../raw/assets/seal.png)\n"
    ).encode("utf-8")
    (vault / "wiki" / "lf-guide.md").write_bytes(lf_bytes)

    # 2. CRLF frontmatter
    crlf_bytes = (
        "---\r\n"
        'title: "CRLF Fault"\r\n'
        "entity_type: fault_code\r\n"
        "entity_id: FC-CRLF\r\n"
        "applies_to: [PX-100]\r\n"
        "relations:\r\n"
        "  - type: maps_to\r\n"
        "    target: RG-1\r\n"
        "---\r\n"
        "Body CRLF.\r\n"
    ).encode("utf-8")
    (vault / "wiki" / "crlf-fc.md").write_bytes(crlf_bytes)

    # 3. BOM + frontmatter
    bom_fm_bytes = (
        "\ufeff---\n"
        'title: "BOM Page"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-BOM\n"
        "---\n"
        "BOM body.\n"
    ).encode("utf-8")
    (vault / "wiki" / "bom-fm.md").write_bytes(bom_fm_bytes)

    # 4. Closing delimiter at EOF with no trailing newline
    eof_delim_bytes = (
        "---\n"
        'title: "EOF Delimiter"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-EOF\n"
        "---"
    ).encode("utf-8")
    (vault / "wiki" / "eof-delim.md").write_bytes(eof_delim_bytes)

    # 5. Untyped page (unchanged)
    untyped_bytes = b'---\ntitle: "Plain Note"\n---\nJust notes.\n'
    (vault / "wiki" / "untyped.md").write_bytes(untyped_bytes)

    # 6. Identity-invalid page (unknown entity_type -> unchanged)
    invalid_bytes = b'---\ntitle: "Bad Type"\nentity_type: unknown_kind\nentity_id: X-1\n---\nInvalid.\n'
    (vault / "wiki" / "invalid-id.md").write_bytes(invalid_bytes)

    # 7. No frontmatter (unchanged) and BOM without frontmatter (unchanged)
    no_fm_bytes = b"# Plain Heading\nNo frontmatter here.\n"
    bom_no_fm_bytes = "\ufeff# BOM Heading\nNo frontmatter.\n".encode("utf-8")
    (vault / "wiki" / "no-fm.md").write_bytes(no_fm_bytes)
    (vault / "wiki" / "bom-no-fm.md").write_bytes(bom_no_fm_bytes)

    # Run CLI export-wiki (picks up config materialize="header" + asset_base_url)
    cli_out = tmp_path / "cli_out"
    rc = cli_main(["export-wiki", "--vault", str(vault), "--out", str(cli_out)])
    io = capsys.readouterr()
    assert rc == 0
    assert "links_rewritten: 1" in io.out

    # Run MCP export_wiki (honors config without signature change) -> byte-identical directory!
    mcp_out = tmp_path / "mcp_out"
    mcp_res = mcp_tools.export_wiki(vault, mcp_out)
    assert mcp_res["links_rewritten"] == 1
    assert mcp_res["pages_exported"] == 9

    for rel in (
        "wiki/lf-guide.md",
        "wiki/crlf-fc.md",
        "wiki/bom-fm.md",
        "wiki/eof-delim.md",
        "wiki/untyped.md",
        "wiki/invalid-id.md",
        "wiki/no-fm.md",
        "wiki/bom-no-fm.md",
        "wiki/target-in.md",
    ):
        assert (cli_out / rel).read_bytes() == (mcp_out / rel).read_bytes()

    # Exact-byte assertion 1: LF guide with hostile values, image rewrite, and out-of-export SP-OUT omitted!
    expected_lf = (
        "---\n"
        'title: "Seal Overhaul"\n'
        "aliases:\n"
        '  - "- leading alias"\n'
        "  - '\\<http://x\\>'\n"
        "entity_type: repair_guide\n"
        "entity_id: RG-1\n"
        'component: "> seal *face*"\n'
        "fault_mode: leak\n"
        'variant: "line1\\nline2"\n'
        "applies_to: [PX-100, PX-200]\n"
        "negative_constraints:\n"
        '  - "Do not use <img> or [bad](u)"\n'
        "relations:\n"
        "  - type: references_spec\n"
        "    target: SP-IN\n"
        "  - type: references_spec\n"
        "    target: SP-OUT\n"
        "---\n"
        "> entity_type: repair\\_guide\n"
        "> entity_id: RG-1\n"
        "> component: \\> seal \\*face\\*\n"
        "> variant: line1 line2\n"
        "> applies_to: PX-100, PX-200\n"
        "> aliases: \\- leading alias, \\\\\\<http://x\\\\\\>\n"
        "> negative_constraints: Do not use \\<img\\> or \\[bad\\]\\(u\\)\n"
        "> references_spec: Spec \\\\\\<http://x\\\\\\> \\[link\\]\\(http://e\\) \\!\\[i\\]\\(a.png\\) \\<b\\>H\\</b\\>\n"
        "\n"
        "# Seal Overhaul\n"
        "![Diagram](https://cdn.example.com/kb/raw/assets/seal.png)\n"
    ).encode("utf-8")
    assert (cli_out / "wiki" / "lf-guide.md").read_bytes() == expected_lf

    # Exact-byte assertion 2: CRLF preserved
    expected_crlf = (
        "---\r\n"
        'title: "CRLF Fault"\r\n'
        "entity_type: fault_code\r\n"
        "entity_id: FC-CRLF\r\n"
        "applies_to: [PX-100]\r\n"
        "relations:\r\n"
        "  - type: maps_to\r\n"
        "    target: RG-1\r\n"
        "---\r\n"
        "> entity_type: fault\\_code\r\n"
        "> entity_id: FC-CRLF\r\n"
        "> applies_to: PX-100\r\n"
        "> maps_to: Seal Overhaul\r\n"
        "\r\n"
        "Body CRLF.\r\n"
    ).encode("utf-8")
    assert (cli_out / "wiki" / "crlf-fc.md").read_bytes() == expected_crlf

    # Exact-byte assertion 3: BOM + frontmatter
    expected_bom_fm = (
        "\ufeff---\n"
        'title: "BOM Page"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-BOM\n"
        "---\n"
        "> entity_type: spec\\_sheet\n"
        "> entity_id: SP-BOM\n"
        "\n"
        "BOM body.\n"
    ).encode("utf-8")
    assert (cli_out / "wiki" / "bom-fm.md").read_bytes() == expected_bom_fm

    # Exact-byte assertion 4: closing delimiter at EOF with no trailing newline
    expected_eof = (
        "---\n"
        'title: "EOF Delimiter"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-EOF\n"
        "---\n"
        "> entity_type: spec\\_sheet\n"
        "> entity_id: SP-EOF\n"
        "\n"
    ).encode("utf-8")
    assert (cli_out / "wiki" / "eof-delim.md").read_bytes() == expected_eof

    # Exact-byte assertions 5-7: untyped, identity-invalid, no-frontmatter, and BOM-without-frontmatter unchanged!
    assert (cli_out / "wiki" / "untyped.md").read_bytes() == untyped_bytes
    assert (cli_out / "wiki" / "invalid-id.md").read_bytes() == invalid_bytes
    assert (cli_out / "wiki" / "no-fm.md").read_bytes() == no_fm_bytes
    assert (cli_out / "wiki" / "bom-no-fm.md").read_bytes() == bom_no_fm_bytes


def test_materialize_header_changed_input_between_indexing_and_export_fails_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    vault = tmp_path / "race_vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(_SCHEMA_V2, encoding="utf-8")
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n[export]\nmaterialize = "header"\n', encoding="utf-8"
    )
    page_path = vault / "wiki" / "spec.md"
    orig = '---\ntitle: "Original"\nentity_type: spec_sheet\nentity_id: SP-1\n---\nBody.\n'
    page_path.write_text(orig, encoding="utf-8")

    # Mutate the file right after build_domain_index returns (between indexing and export read).
    def _mutating_build_index(pages, schema):
        idx = build_domain_index(pages, schema)
        page_path.write_text(
            '---\ntitle: "Tampered"\nentity_type: spec_sheet\nentity_id: SP-1\n---\nBody.\n',
            encoding="utf-8",
        )
        return idx

    monkeypatch.setattr(export_mod, "build_domain_index", _mutating_build_index)

    cli_out = tmp_path / "cli_race_out"
    rc = cli_main(["export-wiki", "--vault", str(vault), "--out", str(cli_out)])
    io = capsys.readouterr()
    assert rc == 2
    assert "export_input_changed" in io.err
    assert not cli_out.exists()

    # Restore original & test MCP path raises ValidateInputError (tool error) without creating out_dir
    page_path.write_text(orig, encoding="utf-8")
    mcp_out = tmp_path / "mcp_race_out"
    with pytest.raises(ValidateInputError, match="export_input_changed"):
        mcp_tools.export_wiki(vault, mcp_out)
    assert not mcp_out.exists()


def test_wheel_packages_all_phase2_schemas_and_config_mirror(tmp_path: Path):
    src_copy = tmp_path / "src_tree"
    src_copy.mkdir()
    shutil.copytree(
        REPO_ROOT / "src",
        src_copy / "src",
        ignore=shutil.ignore_patterns("*.egg-info", "__pycache__", "*.pyc"),
    )
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        candidate = REPO_ROOT / name
        if candidate.exists():
            shutil.copy2(candidate, src_copy / name)
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--no-cache-dir",
            "-w",
            str(dist_dir),
            str(src_copy),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    wheels = list(dist_dir.glob("octopus_kb-*.whl"))
    assert len(wheels) == 1
    expected_mirrors = {
        "octopus_kb_compound/_schemas/domain-schema/v1.json": REPO_ROOT / "schemas" / "domain-schema" / "v1.json",
        "octopus_kb_compound/_schemas/domain-schema/v2.json": REPO_ROOT / "schemas" / "domain-schema" / "v2.json",
        "octopus_kb_compound/_schemas/cli/graph-resolve.json": REPO_ROOT / "schemas" / "cli" / "graph-resolve.json",
        "octopus_kb_compound/_schemas/cli/graph-traverse.json": REPO_ROOT / "schemas" / "cli" / "graph-traverse.json",
        "octopus_kb_compound/_schemas/cli/graph-step-tree.json": REPO_ROOT / "schemas" / "cli" / "graph-step-tree.json",
        "octopus_kb_compound/_schemas/config/v1.json": REPO_ROOT / "schemas" / "config" / "v1.json",
    }
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        for target, repo_path in expected_mirrors.items():
            assert target in names
            assert zf.read(target) == repo_path.read_bytes(), f"wheel diverged for {target}"


def test_materialize_header_cr_only_line_endings_bom_eof_and_image_rewriting(
    tmp_path: Path, capsys
):
    """Review B6 regression: CR-only pages preserve frontmatter, CR header endings, BOM, EOF, and image rewriting."""
    from octopus_kb_compound.frontmatter import parse_document

    vault = tmp_path / "cr_vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw" / "assets").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(_SCHEMA_V2, encoding="utf-8")
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\nmaterialize = "header"\n',
        encoding="utf-8",
    )
    (vault / "raw" / "assets" / "seal.png").write_bytes(_MINIMAL_PNG)

    # 1. CR-only without BOM, with image rewriting in body (and image-like summary in frontmatter untouched!)
    cr_plain = (
        "---\r"
        'title: "CR Plain"\r'
        'summary: "![DoNotTouch](../raw/assets/seal.png)"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-CR1\r"
        "---\r"
        "CR body ![Diagram](../raw/assets/seal.png)\r"
    ).encode("utf-8")
    (vault / "wiki" / "cr-plain.md").write_bytes(cr_plain)

    # 2. CR-only with UTF-8 BOM + frontmatter
    cr_bom = (
        "\ufeff---\r"
        'title: "CR BOM"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-CR2\r"
        "---\r"
        "BOM CR body.\r"
    ).encode("utf-8")
    (vault / "wiki" / "cr-bom.md").write_bytes(cr_bom)

    # 3. CR-only with closing delimiter at EOF (no trailing CR)
    cr_eof = (
        "---\r"
        'title: "CR EOF"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-CR3\r"
        "---"
    ).encode("utf-8")
    (vault / "wiki" / "cr-eof.md").write_bytes(cr_eof)

    out_dir = tmp_path / "cr_out"
    rc = cli_main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
    io = capsys.readouterr()
    assert rc == 0
    # Only the body image is rewritten, NOT the frontmatter summary!
    assert "links_rewritten: 1" in io.out

    expected_plain = (
        "---\r"
        'title: "CR Plain"\r'
        'summary: "![DoNotTouch](../raw/assets/seal.png)"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-CR1\r"
        "---\r"
        "> entity_type: spec\\_sheet\r"
        "> entity_id: SP-CR1\r"
        "\r"
        "CR body ![Diagram](https://cdn.example.com/kb/raw/assets/seal.png)\r"
    ).encode("utf-8")
    actual_plain = (out_dir / "wiki" / "cr-plain.md").read_bytes()
    assert actual_plain == expected_plain
    fm1, body1 = parse_document(actual_plain.decode("utf-8"), strict=True)
    assert fm1["entity_id"] == "SP-CR1"
    assert "https://cdn.example.com/kb/raw/assets/seal.png" in body1

    expected_bom = (
        "\ufeff---\r"
        'title: "CR BOM"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-CR2\r"
        "---\r"
        "> entity_type: spec\\_sheet\r"
        "> entity_id: SP-CR2\r"
        "\r"
        "BOM CR body.\r"
    ).encode("utf-8")
    actual_bom = (out_dir / "wiki" / "cr-bom.md").read_bytes()
    assert actual_bom == expected_bom
    fm2, _ = parse_document(actual_bom.decode("utf-8"), strict=True)
    assert fm2["entity_id"] == "SP-CR2"

    expected_eof = (
        "---\r"
        'title: "CR EOF"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-CR3\r"
        "---\r"
        "> entity_type: spec\\_sheet\r"
        "> entity_id: SP-CR3\r"
        "\r"
    ).encode("utf-8")
    actual_eof = (out_dir / "wiki" / "cr-eof.md").read_bytes()
    assert actual_eof == expected_eof
    fm3, _ = parse_document(actual_eof.decode("utf-8"), strict=True)
    assert fm3["entity_id"] == "SP-CR3"


def test_materialize_header_unicode_splitlines_closing_delimiters_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    """Review B8 regression: closing --- followed by U+2028/U+2029/U+0085 splits cleanly; split mismatch fails closed."""
    from octopus_kb_compound.frontmatter import parse_document

    # Verify _SPLITLINES_ENDINGS matches every single-character str.splitlines() boundary in Unicode
    all_single_char_breaks = {
        chr(cp) for cp in range(0x110000) if len(f"a{chr(cp)}b".splitlines()) == 2
    }
    assert set(export_mod._SPLITLINES_ENDINGS) == all_single_char_breaks

    vault = tmp_path / "unicode_sep_vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw" / "assets").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(_SCHEMA_V2, encoding="utf-8")
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\nmaterialize = "header"\n',
        encoding="utf-8",
    )
    (vault / "raw" / "assets" / "seal.png").write_bytes(_MINIMAL_PNG)

    separators = (
        ("u2028", "\u2028", "S1", "\n"),
        ("u2029", "\u2029", "S2", "\r\n"),
        ("u0085", "\x85", "S3", "\n"),
    )
    for stem, sep_char, eid, nl in separators:
        raw_text = (
            f"---{nl}"
            f'title: "Unicode {eid}"{nl}'
            f'summary: "![FrontUntouched](../raw/assets/seal.png)"{nl}'
            f"entity_type: spec_sheet{nl}"
            f"entity_id: {eid}{nl}"
            f"---{sep_char}"
            f"Body ![Diagram](../raw/assets/seal.png){nl}"
        )
        (vault / "wiki" / f"{stem}.md").write_bytes(raw_text.encode("utf-8"))

    out_dir = tmp_path / "unicode_out"
    rc = cli_main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
    io = capsys.readouterr()
    assert rc == 0, io.err
    # Only the 3 body images are rewritten; frontmatter summary images stay untouched.
    assert "links_rewritten: 3" in io.out

    for stem, sep_char, eid, nl in separators:
        expected = (
            f"---{nl}"
            f'title: "Unicode {eid}"{nl}'
            f'summary: "![FrontUntouched](../raw/assets/seal.png)"{nl}'
            f"entity_type: spec_sheet{nl}"
            f"entity_id: {eid}{nl}"
            f"---{sep_char}"
            f"> entity_type: spec\\_sheet{nl}"
            f"> entity_id: {eid}{nl}"
            f"{nl}"
            f"Body ![Diagram](https://cdn.example.com/kb/raw/assets/seal.png){nl}"
        ).encode("utf-8")
        actual = (out_dir / "wiki" / f"{stem}.md").read_bytes()
        assert actual == expected
        assert not actual.startswith(b"> entity_type:")
        fm, body = parse_document(actual.decode("utf-8"), strict=True)
        assert fm["entity_id"] == eid
        assert fm["summary"] == "![FrontUntouched](../raw/assets/seal.png)"
        assert f"> entity_id: {eid}" in body

    # Fail-closed check: if an identity-valid page cannot be split consistently, fail before creating --out
    monkeypatch.setattr(export_mod, "_split_frontmatter_prefix_header", lambda raw: ("", raw))
    fail_cli_out = tmp_path / "fail_cli_out"
    rc_fail = cli_main(["export-wiki", "--vault", str(vault), "--out", str(fail_cli_out)])
    io_fail = capsys.readouterr()
    assert rc_fail == 2
    assert "export_frontmatter_split_mismatch" in io_fail.err
    assert not fail_cli_out.exists()

    fail_mcp_out = tmp_path / "fail_mcp_out"
    with pytest.raises(ValidateInputError, match="export_frontmatter_split_mismatch"):
        mcp_tools.export_wiki(vault, fail_mcp_out)
    assert not fail_mcp_out.exists()


def test_materialize_none_preserves_v080_cr_only_image_rewriting_default_and_explicit(
    tmp_path: Path, capsys
):
    """Review B9 regression: CR-only pages in materialize=none (default & explicit) keep exact v0.8.0 rewriting."""
    from octopus_kb_compound.frontmatter import parse_document

    vault = tmp_path / "b9_vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw" / "assets").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    # Use v1 schema to match the review repro ("The difference also occurs with a v1 schema")
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(
        (REPO_ROOT / "examples" / "domain-schemas" / "pump-service.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\n',
        encoding="utf-8",
    )
    (vault / "raw" / "assets" / "seal.png").write_bytes(_MINIMAL_PNG)

    cr_md_raw = (
        "---\r"
        'title: "CR Markdown"\r'
        'summary: "![FrontMd](../raw/assets/seal.png)"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-B9-MD\r"
        "---\r"
        "Body ![BodyMd](../raw/assets/seal.png)\r"
    ).encode("utf-8")
    cr_embed_raw = (
        "---\r"
        'title: "CR Embed"\r'
        'summary: "![[seal.png]]"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-B9-EMB\r"
        "---\r"
        "Body ![[seal.png]]\r"
    ).encode("utf-8")
    (vault / "wiki" / "cr-md.md").write_bytes(cr_md_raw)
    (vault / "wiki" / "cr-embed.md").write_bytes(cr_embed_raw)

    # Exact v0.8.0 expected output for materialize=none: both summary and body image rewritten (2 + 2 = 4)
    expected_v080_md = (
        "---\r"
        'title: "CR Markdown"\r'
        'summary: "![FrontMd](https://cdn.example.com/kb/raw/assets/seal.png)"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-B9-MD\r"
        "---\r"
        "Body ![BodyMd](https://cdn.example.com/kb/raw/assets/seal.png)\r"
    ).encode("utf-8")
    expected_v080_embed = (
        "---\r"
        'title: "CR Embed"\r'
        'summary: "![seal.png](https://cdn.example.com/kb/raw/assets/seal.png)"\r'
        "entity_type: spec_sheet\r"
        "entity_id: SP-B9-EMB\r"
        "---\r"
        "Body ![seal.png](https://cdn.example.com/kb/raw/assets/seal.png)\r"
    ).encode("utf-8")

    # 1. Default mode (no --materialize flag)
    out_default = tmp_path / "out_default"
    assert cli_main(["export-wiki", "--vault", str(vault), "--out", str(out_default)]) == 0
    assert "links_rewritten: 4" in capsys.readouterr().out
    assert (out_default / "wiki" / "cr-md.md").read_bytes() == expected_v080_md
    assert (out_default / "wiki" / "cr-embed.md").read_bytes() == expected_v080_embed

    # 2. Explicit --materialize none
    out_explicit = tmp_path / "out_explicit_none"
    assert (
        cli_main(
            ["export-wiki", "--vault", str(vault), "--out", str(out_explicit), "--materialize", "none"]
        )
        == 0
    )
    assert "links_rewritten: 4" in capsys.readouterr().out
    assert (out_explicit / "wiki" / "cr-md.md").read_bytes() == expected_v080_md
    assert (out_explicit / "wiki" / "cr-embed.md").read_bytes() == expected_v080_embed

    # 3. MCP export_wiki with default (none) config matches v0.8.0
    out_mcp = tmp_path / "out_mcp_none"
    mcp_res = mcp_tools.export_wiki(vault, out_mcp)
    assert mcp_res["links_rewritten"] == 4
    assert (out_mcp / "wiki" / "cr-md.md").read_bytes() == expected_v080_md
    assert (out_mcp / "wiki" / "cr-embed.md").read_bytes() == expected_v080_embed

    # 4. Contrast: --materialize header protects frontmatter summary images (only 2 body rewrites)
    out_header = tmp_path / "out_header"
    assert (
        cli_main(
            ["export-wiki", "--vault", str(vault), "--out", str(out_header), "--materialize", "header"]
        )
        == 0
    )
    assert "links_rewritten: 2" in capsys.readouterr().out
    hdr_md = (out_header / "wiki" / "cr-md.md").read_bytes()
    hdr_emb = (out_header / "wiki" / "cr-embed.md").read_bytes()
    fm_md, _ = parse_document(hdr_md.decode("utf-8"), strict=True)
    fm_emb, _ = parse_document(hdr_emb.decode("utf-8"), strict=True)
    assert fm_md["summary"] == "![FrontMd](../raw/assets/seal.png)"
    assert fm_emb["summary"] == "![[seal.png]]"
    assert b"> entity_id: SP-B9-MD\r\rBody ![BodyMd](https://cdn.example.com/kb/raw/assets/seal.png)\r" in hdr_md
    assert b"> entity_id: SP-B9-EMB\r\rBody ![seal.png](https://cdn.example.com/kb/raw/assets/seal.png)\r" in hdr_emb


def test_materialize_header_filters_unencodable_aliases_and_falls_back_relation_titles(
    tmp_path: Path, capsys
):
    """Review N7 regression: lone-surrogate aliases are filtered and unencodable target titles fall back to path."""
    from octopus_kb_compound.frontmatter import parse_document

    vault = tmp_path / "n7_vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(_SCHEMA_V2, encoding="utf-8")
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nmaterialize = "header"\n',
        encoding="utf-8",
    )

    # Target page with a YAML-escaped lone surrogate in its title
    (vault / "wiki" / "surrogate-target.md").write_text(
        "---\n"
        'title: "Bad \\ud800 Spec Title"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-SURR\n"
        "---\n"
        "Target body.\n",
        encoding="utf-8",
    )
    # Source page with mixed valid + lone-surrogate aliases and outgoing relation to the surrogate-titled target
    (vault / "wiki" / "mixed-aliases.md").write_text(
        "---\n"
        'title: "Mixed Aliases Guide"\n'
        "entity_type: repair_guide\n"
        "entity_id: RG-SURR\n"
        'aliases: ["Good Alias", "Bad \\ud800 Alias"]\n'
        "relations:\n"
        "  - type: references_spec\n"
        "    target: SP-SURR\n"
        "---\n"
        "Guide body.\n",
        encoding="utf-8",
    )
    # Page whose ONLY alias is a lone surrogate -> aliases line omitted cleanly
    (vault / "wiki" / "only-bad-alias.md").write_text(
        "---\n"
        'title: "Only Bad Alias"\n'
        "entity_type: spec_sheet\n"
        "entity_id: SP-ONLYBAD\n"
        'aliases: ["\\ud800"]\n'
        "---\n"
        "Only bad alias body.\n",
        encoding="utf-8",
    )

    # 1. CLI export-wiki --materialize header succeeds with exit 0
    cli_out = tmp_path / "n7_cli_out"
    rc = cli_main(["export-wiki", "--vault", str(vault), "--out", str(cli_out)])
    io = capsys.readouterr()
    assert rc == 0, io.err

    # 2. MCP export_wiki also succeeds without UnicodeEncodeError
    mcp_out = tmp_path / "n7_mcp_out"
    mcp_res = mcp_tools.export_wiki(vault, mcp_out)
    assert mcp_res["pages_exported"] == 3

    for out_dir in (cli_out, mcp_out):
        mixed_text = (out_dir / "wiki" / "mixed-aliases.md").read_bytes().decode("utf-8", errors="strict")
        assert "> aliases: Good Alias\n" in mixed_text
        assert "> references_spec: wiki/surrogate-target.md\n" in mixed_text
        fm_mixed, _ = parse_document(mixed_text, strict=True)
        assert fm_mixed["entity_id"] == "RG-SURR"

        only_bad_text = (out_dir / "wiki" / "only-bad-alias.md").read_bytes().decode("utf-8", errors="strict")
        assert "> aliases:" not in only_bad_text
        assert "> entity_id: SP-ONLYBAD\n" in only_bad_text
        fm_only, _ = parse_document(only_bad_text, strict=True)
        assert fm_only["entity_id"] == "SP-ONLYBAD"

        target_text = (out_dir / "wiki" / "surrogate-target.md").read_bytes().decode("utf-8", errors="strict")
        assert "> entity_id: SP-SURR\n" in target_text
        fm_target, _ = parse_document(target_text, strict=True)
        assert fm_target["entity_id"] == "SP-SURR"
