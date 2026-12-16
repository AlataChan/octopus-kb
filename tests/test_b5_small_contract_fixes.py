"""B5 regression tests: CLI provenance schemas, bootstrap_vault, page resolution/not_found, MCP H1 ingest, strict _b64decode."""

from __future__ import annotations

import base64
import importlib.resources as resources
import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import jsonschema
import pytest

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.approvals import (
    _b64decode,
    manifest_digest,
    part_digest,
    parse_private_key,
    public_key_b64,
)
from octopus_kb_compound.ckr.models import StorageRef
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.envelope import ingest_envelope
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.planner import plan_maintenance
from octopus_kb_compound.resolver import VaultRootError, contained_leaf
from octopus_kb_mcp import tools as mcp_tools
from tests.test_phase1c_envelope import FIXTURE, LABEL, NOW, TENANT, VAULT_ID, _bundle, _sign


REPO_ROOT = Path(__file__).resolve().parents[1]
PROVENANCE_SCHEMAS = ("lint.json", "lookup.json", "neighbors.json", "retrieve-bundle.json")


def _load_bootstrap_module():
    script_path = REPO_ROOT / "scripts" / "bootstrap_vault.py"
    spec = spec_from_file_location("bootstrap_vault_b5", script_path)
    assert spec and spec.loader
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- R10.1: optional authority in the 4 CLI provenance schemas + packaged mirror sync ---


def test_r10_1_packaged_cli_schemas_match_repo_mirrors():
    pkg_cli = resources.files("octopus_kb_compound").joinpath("_schemas", "cli")
    for name in PROVENANCE_SCHEMAS:
        repo_file = REPO_ROOT / "schemas" / "cli" / name
        pkg_file = pkg_cli.joinpath(name)
        assert repo_file.is_file()
        assert pkg_file.is_file(), f"missing packaged CLI schema: _schemas/cli/{name}"
        assert pkg_file.read_bytes() == repo_file.read_bytes(), f"packaged _schemas/cli/{name} diverged from schemas/cli/{name}"


def test_r10_1_active_revision_cli_outputs_validate_against_all_four_schemas(tmp_path, monkeypatch, capsys):
    vault = tmp_path / "vault"
    vault.mkdir()
    private = parse_private_key(FIXTURE["private_key_pem"])
    monkeypatch.setenv("OCTOPUS_KB_TENANT", TENANT)
    monkeypatch.setenv("OCTOPUS_KB_APPROVAL_KEYS", json.dumps({FIXTURE["key_id"]: public_key_b64(private)}))
    monkeypatch.setenv(
        "OCTOPUS_KB_VAULTS",
        json.dumps({VAULT_ID: {"root": str(vault), "allowed_access_labels": [LABEL]}}),
    )

    built = _bundle(vault, private, ["needle [[MissingLink]]"], placement="docs/sample.docx")
    part = built["parts"][0]
    part["part_id"] = "part-0"
    part["part_digest"] = part_digest(part)
    manifest = built["manifest"]
    manifest["parts"][0].update(part_id="part-0", part_digest=part["part_digest"])
    manifest["revision_id"] = manifest_digest(manifest)
    approval = _sign(manifest, private, "full")
    res = ingest_envelope(VAULT_ID, manifest, [part], approval, now=NOW)
    assert res["status"] == "activated"
    page = f".octopus-kb/revisions/{manifest['revision_id']}/0000.md"

    commands = [
        ("lint.json", ["lint", str(vault), "--json"]),
        ("lookup.json", ["lookup", "part-0", "--vault", str(vault), "--json"]),
        ("neighbors.json", ["neighbors", page, "--vault", str(vault), "--json"]),
        ("retrieve-bundle.json", ["retrieve-bundle", "needle", "--vault", str(vault), "--json"]),
    ]
    pkg_cli = resources.files("octopus_kb_compound").joinpath("_schemas", "cli")
    for schema_name, argv in commands:
        capsys.readouterr()
        cli_main(argv)
        payload = json.loads(capsys.readouterr().out)
        repo_schema = json.loads((REPO_ROOT / "schemas" / "cli" / schema_name).read_text(encoding="utf-8"))
        pkg_schema = json.loads(pkg_cli.joinpath(schema_name).read_text(encoding="utf-8"))
        for label, schema in (("repo", repo_schema), ("packaged", pkg_schema)):
            errors = list(jsonschema.Draft202012Validator(schema).iter_errors(payload))
            assert not errors, (schema_name, label, [e.message for e in errors])


# --- R13.1-2: bootstrap_vault writes valid PageMeta and creates wiki/INDEX.md so lint passes ---


def test_r13_1_and_r13_2_bootstrap_vault_passes_lint_and_creates_index(tmp_path, capsys):
    vault = tmp_path / "fresh-vault"
    mod = _load_bootstrap_module()
    assert mod.main([str(vault)]) == 0
    assert (vault / "AGENTS.md").is_file()
    assert (vault / "wiki" / "INDEX.md").is_file()
    assert (vault / "wiki" / "LOG.md").is_file()
    assert (vault / ".octopus-kb.yml").is_file()

    capsys.readouterr()
    rc = cli_main(["lint", str(vault), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["findings"] == []


# --- R13.3 & R13.5: all page-taking commands use _resolve_page_in_vault; not_found vs outside_root ---


def test_r13_3_all_page_taking_commands_accept_relative_paths_from_outside_cwd(tmp_path, monkeypatch, capsys):
    vault = tmp_path / "vault"
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    mod = _load_bootstrap_module()
    assert mod.main([str(vault)]) == 0

    outside_file = tmp_path / "outside.md"
    outside_file.write_text("# Outside\n", encoding="utf-8")

    monkeypatch.chdir(other_cwd)

    for cmd in ("suggest-links", "plan-maintenance", "impacted-pages", "neighbors"):
        capsys.readouterr()
        rc_rel = cli_main([cmd, "wiki/LOG.md", "--vault", str(vault)])
        assert rc_rel == 0, (cmd, capsys.readouterr())

        capsys.readouterr()
        rc_abs = cli_main([cmd, str(vault / "wiki" / "LOG.md"), "--vault", str(vault)])
        assert rc_abs == 0, (cmd, capsys.readouterr())

        capsys.readouterr()
        rc_missing = cli_main([cmd, "wiki/missing.md", "--vault", str(vault)])
        err_missing = capsys.readouterr().err
        assert rc_missing == 2, cmd
        assert "not_found" in err_missing, (cmd, err_missing)
        assert "outside_root" not in err_missing, (cmd, err_missing)

        capsys.readouterr()
        rc_out = cli_main([cmd, str(outside_file), "--vault", str(vault)])
        err_out = capsys.readouterr().err
        assert rc_out == 2, cmd
        assert "outside_root" in err_out, (cmd, err_out)


def test_r13_5_contained_leaf_distinguishes_not_found_from_outside_root(tmp_path):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("secret\n", encoding="utf-8")
    escape_link = vault / "wiki" / "escape.md"
    escape_link.symlink_to(outside)
    broken_link = vault / "wiki" / "broken.md"
    broken_link.symlink_to(vault / "wiki" / "does-not-exist.md")

    # Missing regular path inside vault -> not_found
    with pytest.raises(VaultRootError) as missing_exc:
        contained_leaf(vault, vault / "absent.md")
    assert missing_exc.value.reason == "not_found"

    with pytest.raises(VaultRootError) as planner_exc:
        plan_maintenance("absent.md", vault)
    assert planner_exc.value.reason == "not_found"

    with pytest.raises(VaultRootError) as store_exc:
        ObsidianStore(vault).read_page(StorageRef(adapter="obsidian", locator="absent.md"))
    assert store_exc.value.reason == "not_found"

    # Escaping paths, external files, and broken symlinks -> outside_root
    for bad in (outside, vault / "../outside.md", vault / "../missing-outside.md", escape_link, broken_link):
        with pytest.raises(VaultRootError) as out_exc:
            contained_leaf(vault, bad)
        assert out_exc.value.reason == "outside_root", bad


# --- R14.1: MCP kb_ingest extracts H1 as title instead of defaulting to "source" ---


def test_r14_1_mcp_ingest_uses_h1_title_when_title_omitted(tmp_path):
    vault = tmp_path / "vault"
    first = mcp_tools.ingest(vault, "# Vector Retrieval Notes\n\nBody one.\n")
    second = mcp_tools.ingest(vault, "# Hybrid Search Design\n\nBody two.\n")

    assert first["path"] == "raw/vector-retrieval-notes.md"
    assert second["path"] == "raw/hybrid-search-design.md"
    fm1, _ = parse_document((vault / first["path"]).read_text(encoding="utf-8"))
    fm2, _ = parse_document((vault / second["path"]).read_text(encoding="utf-8"))
    assert fm1["title"] == "Vector Retrieval Notes"
    assert fm2["title"] == "Hybrid Search Design"

    # Explicit title overrides H1; missing H1 falls back to "source"
    explicit = mcp_tools.ingest(vault, "# Ignored Heading\n\nBody.", title="Custom Title")
    fm_exp, _ = parse_document((vault / explicit["path"]).read_text(encoding="utf-8"))
    assert fm_exp["title"] == "Custom Title"

    untitled = mcp_tools.ingest(vault, "No heading in this document.\n")
    fm_un, _ = parse_document((vault / untitled["path"]).read_text(encoding="utf-8"))
    assert fm_un["title"] == "source"


# --- Gov-b64: strict _b64decode in approvals.py ---


def test_gov_b64_strict_decode_handles_standard_and_urlsafe_and_rejects_garbage():
    # Payload whose base64 encoding uses both + and / (standard) or - and _ (urlsafe)
    raw = bytes([0xFB, 0xEF, 0xFF, 0xFE, 0x3E, 0x3F, 0xF8, 0xFC])
    std = base64.b64encode(raw).decode("ascii")
    url = base64.urlsafe_b64encode(raw).decode("ascii")
    url_unpadded = url.rstrip("=")
    assert "+" in std and "/" in std
    assert "-" in url and "_" in url

    assert _b64decode(std) == raw
    assert _b64decode(std.rstrip("=")) == raw
    assert _b64decode(url) == raw
    assert _b64decode(url_unpadded) == raw

    for bad in ("", "   ", "AAAA!@#$", "AB CD", "AB\nCD", "+-_/", "A"):
        with pytest.raises(ValueError):
            _b64decode(bad)
