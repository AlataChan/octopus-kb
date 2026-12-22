"""Step 1.4 & 1.5 tests: synthetic pump-service corpus e2e, CLI/MCP parity, wheel packaging,
example schema validation, and doc hygiene/redaction checks."""

from __future__ import annotations

import importlib.resources as resources
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import jsonschema

from octopus_kb_compound import controls
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.domain_index import load_domain_schema
from octopus_kb_compound.lint import lint_pages

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO_ROOT / "mcp"
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from octopus_kb_mcp import tools as mcp_tools  # noqa: E402

DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"
EXAMPLE_SCHEMA = REPO_ROOT / "examples" / "domain-schemas" / "pump-service.yaml"
PROTOCOL_DOC = REPO_ROOT / "docs" / "plans" / "v0.8-dify-measurement-protocol.md"


def _load_cli_schema(name: str) -> dict:
    repo_bytes = (REPO_ROOT / "schemas" / "cli" / name).read_bytes()
    pkg_bytes = resources.files("octopus_kb_compound").joinpath("_schemas", "cli", name).read_bytes()
    assert repo_bytes == pkg_bytes
    return json.loads(repo_bytes.decode("utf-8"))


def test_example_schema_matches_corpus_schema_and_loads_cleanly():
    assert EXAMPLE_SCHEMA.is_file()
    corpus_schema = DOMAIN_VAULT / ".octopus-kb" / "domain-schema.yaml"
    assert corpus_schema.read_bytes() == EXAMPLE_SCHEMA.read_bytes()
    loaded = load_domain_schema(DOMAIN_VAULT)
    assert loaded is not None
    assert loaded.version == 1
    assert loaded.domain == "pump_service"


def test_synthetic_corpus_end_to_end_lint_graph_neighbors_and_mcp_parity(tmp_path: Path, capsys):
    # 1. Core lint_pages MUST be completely clean on the synthetic corpus
    pages = ObsidianStore(DOMAIN_VAULT).view().pages
    assert len(pages) >= 30
    assert lint_pages(pages, vault_root=DOMAIN_VAULT) == []

    # 2. CLI lint --json matches exact expected deliberate domain findings and validates against lint.json
    rc_lint = cli_main(["lint", str(DOMAIN_VAULT), "--json"])
    lint_io = capsys.readouterr()
    assert rc_lint == 1
    assert lint_io.err == ""
    lint_payload = json.loads(lint_io.out)
    lint_schema = _load_cli_schema("lint.json")
    assert not list(jsonschema.Draft202012Validator(lint_schema).iter_errors(lint_payload))

    expected_findings = [
        ("wiki/fault-codes/fc-107-low-discharge.md", "DOMAIN_DANGLING_RELATION", "error"),
        ("wiki/fault-codes/fc-108-shaft-vibration.md", "DOMAIN_RELATION_ENDPOINT_MISMATCH", "error"),
        ("wiki/guides/rg-205-seal-weeping-a.md", "DOMAIN_UNDIFFERENTIATED_VARIANT", "warning"),
        ("wiki/guides/rg-206-seal-weeping-b.md", "DOMAIN_UNDIFFERENTIATED_VARIANT", "warning"),
        ("wiki/guides/rg-207-impeller-balance.md", "DOMAIN_DANGLING_RELATION", "warning"),
        ("wiki/specs/sp-307-gasket-kit-a.md", "DOMAIN_DUPLICATE_ENTITY_ID", "error"),
        ("wiki/specs/sp-308-gasket-kit-b.md", "DOMAIN_DUPLICATE_ENTITY_ID", "error"),
    ]
    actual_findings = [
        (row["path"], row["code"], row["severity"]) for row in lint_payload["findings"]
    ]
    assert actual_findings == expected_findings

    # Text mode runs cleanly without error
    rc_lint_txt = cli_main(["lint", str(DOMAIN_VAULT)])
    txt_io = capsys.readouterr()
    assert rc_lint_txt == 1
    assert len(txt_io.out.splitlines()) == len(expected_findings)

    # 3. export-graph vs MCP kb_export_graph parity & exact typed edge set (incl. 3-level sub_guide chain)
    out_dir = tmp_path / "graph_out"
    rc_eg = cli_main(["export-graph", str(DOMAIN_VAULT), "--out", str(out_dir)])
    assert rc_eg == 0, capsys.readouterr()
    capsys.readouterr()

    cli_nodes = json.loads((out_dir / "nodes.json").read_text(encoding="utf-8"))
    cli_edges = json.loads((out_dir / "edges.json").read_text(encoding="utf-8"))
    cli_manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    mcp_graph = mcp_tools.export_graph(DOMAIN_VAULT)

    assert mcp_graph["nodes"] == cli_nodes
    assert mcp_graph["edges"] == cli_edges
    assert mcp_graph["provenance"] == cli_manifest["provenance"]
    assert cli_manifest["domain_schema"]["domain"] == "pump_service"

    typed_edge_triples = {
        (e["source"], e["target"], e["relation_type"])
        for e in cli_edges
        if e["relation_type"] not in ("wikilink", "alias")
    }
    expected_typed_triples = {
        # maps_to (6 valid fault codes)
        ("page:wiki/fault-codes/fc-101-seal-leakage.md", "page:wiki/guides/rg-201-seal-overhaul.md", "maps_to"),
        ("page:wiki/fault-codes/fc-102-bearing-overheat.md", "page:wiki/guides/rg-203-bearing-replacement.md", "maps_to"),
        ("page:wiki/fault-codes/fc-103-cavitation-noise.md", "page:wiki/guides/rg-209-px100-impeller-swap.md", "maps_to"),
        ("page:wiki/fault-codes/fc-104-high-flow-cavitation.md", "page:wiki/guides/rg-210-px200-impeller-swap.md", "maps_to"),
        ("page:wiki/fault-codes/fc-105-motor-thermal-trip.md", "page:wiki/guides/rg-211-thermal-trip-standard.md", "maps_to"),
        ("page:wiki/fault-codes/fc-106-priming-failure.md", "page:wiki/guides/rg-208-suction-priming.md", "maps_to"),
        # 3-level sub_guide chain: RG-201 -> RG-202 -> RG-203 -> RG-204
        ("page:wiki/guides/rg-201-seal-overhaul.md", "page:wiki/guides/rg-202-shaft-alignment.md", "sub_guide"),
        ("page:wiki/guides/rg-202-shaft-alignment.md", "page:wiki/guides/rg-203-bearing-replacement.md", "sub_guide"),
        ("page:wiki/guides/rg-203-bearing-replacement.md", "page:wiki/guides/rg-204-coupling-calibration.md", "sub_guide"),
        # references_spec (14 valid references)
        ("page:wiki/guides/rg-201-seal-overhaul.md", "page:wiki/specs/sp-301-flange-torque.md", "references_spec"),
        ("page:wiki/guides/rg-201-seal-overhaul.md", "page:wiki/specs/sp-302-seal-dimensions.md", "references_spec"),
        ("page:wiki/guides/rg-202-shaft-alignment.md", "page:wiki/specs/sp-303-shaft-runout.md", "references_spec"),
        ("page:wiki/guides/rg-203-bearing-replacement.md", "page:wiki/specs/sp-304-bearing-fit.md", "references_spec"),
        ("page:wiki/guides/rg-204-coupling-calibration.md", "page:wiki/specs/sp-305-coupling-gap.md", "references_spec"),
        ("page:wiki/guides/rg-205-seal-weeping-a.md", "page:wiki/specs/sp-302-seal-dimensions.md", "references_spec"),
        ("page:wiki/guides/rg-206-seal-weeping-b.md", "page:wiki/specs/sp-302-seal-dimensions.md", "references_spec"),
        ("page:wiki/guides/rg-208-suction-priming.md", "page:wiki/specs/sp-306-electrical-suction.md", "references_spec"),
        ("page:wiki/guides/rg-209-px100-impeller-swap.md", "page:wiki/specs/sp-301-flange-torque.md", "references_spec"),
        ("page:wiki/guides/rg-210-px200-impeller-swap.md", "page:wiki/specs/sp-301-flange-torque.md", "references_spec"),
        ("page:wiki/guides/rg-211-thermal-trip-standard.md", "page:wiki/specs/sp-306-electrical-suction.md", "references_spec"),
        ("page:wiki/guides/rg-212-thermal-trip-highhead.md", "page:wiki/specs/sp-306-electrical-suction.md", "references_spec"),
        ("page:wiki/guides/rg-213-casing-gasket-service.md", "page:wiki/specs/sp-301-flange-torque.md", "references_spec"),
        ("page:wiki/guides/rg-214-wear-ring-clearance.md", "page:wiki/specs/sp-303-shaft-runout.md", "references_spec"),
    }
    assert typed_edge_triples == expected_typed_triples

    # Cross-model negative_constraints projected onto PX-100 / PX-200 guide nodes
    nodes_by_id = {n["id"]: n for n in cli_nodes}
    assert nodes_by_id["page:wiki/guides/rg-209-px100-impeller-swap.md"]["negative_constraints"]
    assert nodes_by_id["page:wiki/guides/rg-210-px200-impeller-swap.md"]["negative_constraints"]

    # 4. CLI neighbors (--json & text) vs MCP kb_neighbors parity & schema validation
    nb_schema = _load_cli_schema("neighbors.json")
    for page_rel, exp_in_rel, exp_out_rel in (
        (
            "wiki/guides/rg-201-seal-overhaul.md",
            [{"path": "wiki/fault-codes/fc-101-seal-leakage.md", "via": "relation", "relation_type": "maps_to", "count": 1}],
            [
                {"path": "wiki/guides/rg-202-shaft-alignment.md", "via": "relation", "relation_type": "sub_guide"},
                {"path": "wiki/specs/sp-301-flange-torque.md", "via": "relation", "relation_type": "references_spec"},
                {"path": "wiki/specs/sp-302-seal-dimensions.md", "via": "relation", "relation_type": "references_spec"},
            ],
        ),
        (
            "wiki/guides/rg-203-bearing-replacement.md",
            [
                {"path": "wiki/fault-codes/fc-102-bearing-overheat.md", "via": "relation", "relation_type": "maps_to", "count": 1},
                {"path": "wiki/guides/rg-202-shaft-alignment.md", "via": "relation", "relation_type": "sub_guide", "count": 1},
            ],
            [
                {"path": "wiki/guides/rg-204-coupling-calibration.md", "via": "relation", "relation_type": "sub_guide"},
                {"path": "wiki/specs/sp-304-bearing-fit.md", "via": "relation", "relation_type": "references_spec"},
            ],
        ),
    ):
        rc_nb = cli_main(["neighbors", page_rel, "--vault", str(DOMAIN_VAULT), "--json"])
        assert rc_nb == 0
        cli_nb = json.loads(capsys.readouterr().out)
        assert not list(jsonschema.Draft202012Validator(nb_schema).iter_errors(cli_nb))
        assert cli_nb == mcp_tools.neighbors(DOMAIN_VAULT, page_rel)
        assert [r for r in cli_nb["inbound"] if r["via"] == "relation"] == exp_in_rel
        assert [r for r in cli_nb["outbound"] if r["via"] == "relation"] == exp_out_rel

        rc_nb_txt = cli_main(["neighbors", page_rel, "--vault", str(DOMAIN_VAULT)])
        assert rc_nb_txt == 0
        txt_nb = capsys.readouterr().out
        assert "relation:" in txt_nb


def test_wheel_includes_domain_schema_v1_and_updated_cli_schemas(tmp_path: Path):
    """§4.5 item 8: built wheel ships _schemas/domain-schema/v1.json and matches repo mirror byte-for-byte."""
    repo_domain_schema = REPO_ROOT / "schemas" / "domain-schema" / "v1.json"
    pkg_domain_schema = resources.files("octopus_kb_compound").joinpath(
        "_schemas", "domain-schema", "v1.json"
    )
    assert pkg_domain_schema.read_bytes() == repo_domain_schema.read_bytes()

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
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        expected_mirrors = {
            "octopus_kb_compound/_schemas/domain-schema/v1.json": REPO_ROOT / "schemas" / "domain-schema" / "v1.json",
            "octopus_kb_compound/_schemas/cli/lint.json": REPO_ROOT / "schemas" / "cli" / "lint.json",
            "octopus_kb_compound/_schemas/cli/neighbors.json": REPO_ROOT / "schemas" / "cli" / "neighbors.json",
        }
        for target, repo_path in expected_mirrors.items():
            assert target in names, sorted(n for n in names if "_schemas" in n)
            assert zf.read(target) == repo_path.read_bytes(), f"wheel diverged for {target}"

        # Extract wheel outside checkout and verify installed domain loader/lint/export-graph/neighbors run cleanly
        installed_dir = tmp_path / "installed_site"
        installed_dir.mkdir()
        zf.extractall(installed_dir)

    smoke_out = tmp_path / "wheel_smoke_graph"
    smoke_script = (
        "import json, pathlib, sys\n"
        "import octopus_kb_compound\n"
        "pkg_file = pathlib.Path(octopus_kb_compound.__file__).resolve()\n"
        "assert str(pkg_file).startswith(sys.argv[1]), pkg_file\n"
        "from octopus_kb_compound.domain_index import load_domain_schema\n"
        "from octopus_kb_compound.cli import main\n"
        "vault = sys.argv[2]\n"
        "out_dir = sys.argv[3]\n"
        "schema = load_domain_schema(vault)\n"
        "assert schema is not None and schema.domain == 'pump_service'\n"
        "assert main(['lint', vault, '--domain-only', '--json']) == 1\n"
        "assert main(['export-graph', vault, '--out', out_dir]) == 0\n"
        "assert main(['neighbors', 'wiki/guides/rg-201-seal-overhaul.md', '--vault', vault, '--json']) == 0\n"
        "manifest = json.loads((pathlib.Path(out_dir) / 'manifest.json').read_text(encoding='utf-8'))\n"
        "assert manifest['domain_schema']['domain'] == 'pump_service'\n"
    )
    import os as _os

    env = dict(_os.environ)
    env["PYTHONPATH"] = str(installed_dir)
    smoke_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            smoke_script,
            str(installed_dir.resolve()),
            str(DOMAIN_VAULT.resolve()),
            str(smoke_out.resolve()),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert smoke_proc.returncode == 0, (smoke_proc.stdout, smoke_proc.stderr)


def test_docs_and_protocol_template_pass_redaction_and_document_phase1():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    protocol = PROTOCOL_DOC.read_text(encoding="utf-8")

    for text in (readme, changelog, protocol):
        assert controls.scan_text(text, "enforce") == (text, 0)

    assert "domain-schema.yaml" in readme
    assert "ORPHAN_PAGE" in readme
    assert "symlink" in readme.lower()
    assert "frontmatter" in readme.lower()
    assert "regular file named `.octopus-kb`" in readme
    assert "## [0.8.0] - 2026-12-21" in changelog
    assert "octopus-kb>=0.8.0" in changelog
    assert "regular file named `.octopus-kb`" in changelog
    assert "insufficient evidence" in protocol.lower()
    assert "PX-100" in protocol
