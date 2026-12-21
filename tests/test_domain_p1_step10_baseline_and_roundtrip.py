"""Step 1.0: v0.7.0 compatibility baseline matrix (no domain schema) & relations add_alias round-trip."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import shutil
import sys
from pathlib import Path

from octopus_kb_compound.adapters.obsidian.store import (
    ObsidianStore,
    _typed_equal,
    safe_add_alias_render,
)
from octopus_kb_compound.ckr.models import StorageRef
from octopus_kb_compound.ckr.operations import AddAliasOp
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.frontmatter import parse_document

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO_ROOT / "mcp"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "domain_p1"
LEGACY_VAULT = FIXTURE_DIR / "legacy_vault"
BASELINE_FILE = FIXTURE_DIR / "v070_baseline.json"
TARGET_PAGE = "wiki/guides/pump-seal-legacy.md"
ROOT_TOKEN = "__CONTROLLED_ROOT__"


def _import_mcp():
    mcp_path = str(MCP_ROOT)
    if mcp_path not in sys.path:
        sys.path.insert(0, mcp_path)
    from octopus_kb_mcp import cli as mcp_cli
    from octopus_kb_mcp import tools as mcp_tools

    return mcp_cli, mcp_tools


def _run_cli(fn, argv: list[str]) -> tuple[int, bytes, bytes]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = fn(argv)
    return rc, out_buf.getvalue().encode("utf-8"), err_buf.getvalue().encode("utf-8")


def _encode_bytes(data: bytes, root_bytes: bytes) -> str:
    normalized = data.replace(root_bytes, ROOT_TOKEN.encode("utf-8"))
    return base64.b64encode(normalized).decode("ascii")


def _decode_bytes(encoded: str, root_bytes: bytes) -> bytes:
    return base64.b64decode(encoded).replace(ROOT_TOKEN.encode("utf-8"), root_bytes)


def _snapshot_dir_bytes(directory: Path, root_bytes: bytes) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            rel = path.relative_to(directory).as_posix()
            files[rel] = _encode_bytes(path.read_bytes(), root_bytes)
    return files


def _scrub_obj(value, root_str: str):
    if isinstance(value, str):
        return value.replace(root_str, ROOT_TOKEN)
    if isinstance(value, list):
        return [_scrub_obj(item, root_str) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_obj(val, root_str) for key, val in value.items()}
    return value


def capture_matrix(tmp_path: Path) -> dict:
    """Run every command in the §4.5 compatibility matrix under controlled paths."""
    mcp_cli, mcp_tools = _import_mcp()
    run_root = (tmp_path / "run").resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    root_str = str(run_root)
    root_bytes = root_str.encode("utf-8")

    vault_plain = run_root / "vault_plain"
    shutil.copytree(LEGACY_VAULT, vault_plain)
    assert not (vault_plain / ".octopus-kb" / "domain-schema.yaml").exists()

    vault_rewrite = run_root / "vault_rewrite"
    shutil.copytree(LEGACY_VAULT, vault_rewrite)
    (vault_rewrite / ".octopus-kb").mkdir(exist_ok=True)
    (vault_rewrite / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\n',
        encoding="utf-8",
    )

    # 1. CLI lint (text and --json)
    lint_text_rc, lint_text_out, lint_text_err = _run_cli(
        cli_main, ["lint", str(vault_plain)]
    )
    lint_json_rc, lint_json_out, lint_json_err = _run_cli(
        cli_main, ["lint", str(vault_plain), "--json"]
    )

    # 2. CLI neighbors (text and --json)
    nb_text_rc, nb_text_out, nb_text_err = _run_cli(
        cli_main, ["neighbors", TARGET_PAGE, "--vault", str(vault_plain)]
    )
    nb_json_rc, nb_json_out, nb_json_err = _run_cli(
        cli_main, ["neighbors", TARGET_PAGE, "--vault", str(vault_plain), "--json"]
    )

    # 3. CLI export-graph
    graph_out = run_root / "cli_graph_out"
    eg_rc, eg_out, eg_err = _run_cli(
        cli_main, ["export-graph", str(vault_plain), "--out", str(graph_out)]
    )
    graph_files = _snapshot_dir_bytes(graph_out, root_bytes)

    # 4. CLI export-wiki (rewrite OFF and ON, each into fresh directory)
    wiki_off_dir = run_root / "cli_wiki_off"
    ew_off_rc, ew_off_out, ew_off_err = _run_cli(
        cli_main, ["export-wiki", "--vault", str(vault_plain), "--out", str(wiki_off_dir)]
    )
    wiki_off_files = _snapshot_dir_bytes(wiki_off_dir, root_bytes)

    wiki_on_dir = run_root / "cli_wiki_on"
    ew_on_rc, ew_on_out, ew_on_err = _run_cli(
        cli_main, ["export-wiki", "--vault", str(vault_rewrite), "--out", str(wiki_on_dir)]
    )
    wiki_on_files = _snapshot_dir_bytes(wiki_on_dir, root_bytes)

    # 5. MCP kb_export_graph, kb_neighbors, kb_export_wiki (rewrite OFF & ON)
    mcp_graph_dict = mcp_tools.export_graph(vault_plain)
    mcp_graph_json = json.dumps(
        mcp_graph_dict, ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    mcp_eg_rc, mcp_eg_out, mcp_eg_err = _run_cli(
        mcp_cli.main, ["export-graph", "--vault", str(vault_plain)]
    )

    mcp_nb_dict = mcp_tools.neighbors(vault_plain, TARGET_PAGE)
    mcp_nb_json = json.dumps(
        mcp_nb_dict, ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    mcp_nb_rc, mcp_nb_out, mcp_nb_err = _run_cli(
        mcp_cli.main, ["neighbors", "--vault", str(vault_plain), "--page", TARGET_PAGE]
    )

    mcp_wiki_off_dir = run_root / "mcp_wiki_off"
    mcp_wiki_off_dict = mcp_tools.export_wiki(vault_plain, mcp_wiki_off_dir)
    mcp_wiki_off_json = json.dumps(
        mcp_wiki_off_dict, ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    mcp_wiki_off_files = _snapshot_dir_bytes(mcp_wiki_off_dir, root_bytes)

    mcp_cli_wiki_off_dir = run_root / "mcp_cli_wiki_off"
    mcp_ew_off_rc, mcp_ew_off_out, mcp_ew_off_err = _run_cli(
        mcp_cli.main,
        ["export-wiki", "--vault", str(vault_plain), "--out", str(mcp_cli_wiki_off_dir)],
    )
    mcp_cli_wiki_off_files = _snapshot_dir_bytes(mcp_cli_wiki_off_dir, root_bytes)

    mcp_wiki_on_dir = run_root / "mcp_wiki_on"
    mcp_wiki_on_dict = mcp_tools.export_wiki(vault_rewrite, mcp_wiki_on_dir)
    mcp_wiki_on_json = json.dumps(
        mcp_wiki_on_dict, ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    mcp_wiki_on_files = _snapshot_dir_bytes(mcp_wiki_on_dir, root_bytes)

    mcp_cli_wiki_on_dir = run_root / "mcp_cli_wiki_on"
    mcp_ew_on_rc, mcp_ew_on_out, mcp_ew_on_err = _run_cli(
        mcp_cli.main,
        ["export-wiki", "--vault", str(vault_rewrite), "--out", str(mcp_cli_wiki_on_dir)],
    )
    mcp_cli_wiki_on_files = _snapshot_dir_bytes(mcp_cli_wiki_on_dir, root_bytes)

    # 6. CLI vs MCP graph parity check (live invariant)
    cli_nodes = json.loads((graph_out / "nodes.json").read_text(encoding="utf-8"))
    cli_edges = json.loads((graph_out / "edges.json").read_text(encoding="utf-8"))
    cli_manifest = json.loads((graph_out / "manifest.json").read_text(encoding="utf-8"))
    assert cli_nodes == mcp_graph_dict["nodes"]
    assert cli_edges == mcp_graph_dict["edges"]
    assert cli_manifest["provenance"] == mcp_graph_dict["provenance"]
    assert json.loads(nb_json_out.decode("utf-8")) == mcp_nb_dict

    return {
        "cli_lint_text": {
            "rc": lint_text_rc,
            "stdout": _encode_bytes(lint_text_out, root_bytes),
            "stderr": _encode_bytes(lint_text_err, root_bytes),
        },
        "cli_lint_json": {
            "rc": lint_json_rc,
            "stdout": _encode_bytes(lint_json_out, root_bytes),
            "stderr": _encode_bytes(lint_json_err, root_bytes),
        },
        "cli_neighbors_text": {
            "rc": nb_text_rc,
            "stdout": _encode_bytes(nb_text_out, root_bytes),
            "stderr": _encode_bytes(nb_text_err, root_bytes),
        },
        "cli_neighbors_json": {
            "rc": nb_json_rc,
            "stdout": _encode_bytes(nb_json_out, root_bytes),
            "stderr": _encode_bytes(nb_json_err, root_bytes),
        },
        "cli_export_graph": {
            "rc": eg_rc,
            "stdout": _encode_bytes(eg_out, root_bytes),
            "stderr": _encode_bytes(eg_err, root_bytes),
            "files": graph_files,
        },
        "cli_export_wiki_off": {
            "rc": ew_off_rc,
            "stdout": _encode_bytes(ew_off_out, root_bytes),
            "stderr": _encode_bytes(ew_off_err, root_bytes),
            "files": wiki_off_files,
        },
        "cli_export_wiki_on": {
            "rc": ew_on_rc,
            "stdout": _encode_bytes(ew_on_out, root_bytes),
            "stderr": _encode_bytes(ew_on_err, root_bytes),
            "files": wiki_on_files,
        },
        "mcp_export_graph": {
            "result": _scrub_obj(mcp_graph_dict, root_str),
            "json_bytes": _encode_bytes(mcp_graph_json, root_bytes),
            "cli_rc": mcp_eg_rc,
            "cli_stdout": _encode_bytes(mcp_eg_out, root_bytes),
            "cli_stderr": _encode_bytes(mcp_eg_err, root_bytes),
        },
        "mcp_neighbors": {
            "result": _scrub_obj(mcp_nb_dict, root_str),
            "json_bytes": _encode_bytes(mcp_nb_json, root_bytes),
            "cli_rc": mcp_nb_rc,
            "cli_stdout": _encode_bytes(mcp_nb_out, root_bytes),
            "cli_stderr": _encode_bytes(mcp_nb_err, root_bytes),
        },
        "mcp_export_wiki_off": {
            "result": _scrub_obj(mcp_wiki_off_dict, root_str),
            "json_bytes": _encode_bytes(mcp_wiki_off_json, root_bytes),
            "files": mcp_wiki_off_files,
            "cli_rc": mcp_ew_off_rc,
            "cli_stdout": _encode_bytes(mcp_ew_off_out, root_bytes),
            "cli_stderr": _encode_bytes(mcp_ew_off_err, root_bytes),
            "cli_files": mcp_cli_wiki_off_files,
        },
        "mcp_export_wiki_on": {
            "result": _scrub_obj(mcp_wiki_on_dict, root_str),
            "json_bytes": _encode_bytes(mcp_wiki_on_json, root_bytes),
            "files": mcp_wiki_on_files,
            "cli_rc": mcp_ew_on_rc,
            "cli_stdout": _encode_bytes(mcp_ew_on_out, root_bytes),
            "cli_stderr": _encode_bytes(mcp_ew_on_err, root_bytes),
            "cli_files": mcp_cli_wiki_on_files,
        },
    }


def test_without_schema_matches_v070_baseline_byte_for_byte(tmp_path: Path):
    assert BASELINE_FILE.is_file(), f"missing v0.7.0 baseline: {BASELINE_FILE}"
    expected = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    actual = capture_matrix(tmp_path)

    assert sorted(actual.keys()) == sorted(expected.keys())
    for section in expected:
        assert actual[section] == expected[section], f"v0.7.0 baseline mismatch in {section}"

    # Verify all 4 graph artifacts exist and rewrite ON actually rewrote image URLs
    assert sorted(actual["cli_export_graph"]["files"]) == [
        "aliases.json",
        "edges.json",
        "manifest.json",
        "nodes.json",
    ]
    run_root = (tmp_path / "run").resolve()
    root_bytes = str(run_root).encode("utf-8")
    rewritten_page = _decode_bytes(
        actual["cli_export_wiki_on"]["files"][TARGET_PAGE], root_bytes
    ).decode("utf-8")
    plain_page = _decode_bytes(
        actual["cli_export_wiki_off"]["files"][TARGET_PAGE], root_bytes
    ).decode("utf-8")
    assert "https://cdn.example.com/kb/raw/assets/seal/diagram.png" in rewritten_page
    assert "https://cdn.example.com/kb/" not in plain_page


def test_relations_roundtrip_via_add_alias_preserves_nested_structures(tmp_path: Path):
    """Structured relations (list of mappings) survive safe_add_alias_render and ObsidianStore.apply_ops."""
    vault = tmp_path / "vault"
    shutil.copytree(LEGACY_VAULT, vault)

    # 1. Existing block-style aliases + structured relations (block mappings)
    seal_path = vault / TARGET_PAGE
    orig_text = seal_path.read_text(encoding="utf-8")
    orig_fm, orig_body = parse_document(orig_text, strict=True)
    rendered = safe_add_alias_render(orig_text, "Mechanical Seal Guide")
    new_fm, new_body = parse_document(rendered, strict=True)
    assert new_body == orig_body
    assert _typed_equal(new_fm["relations"], orig_fm["relations"])
    assert new_fm["aliases"] == ["Seal Guide Legacy", "Mechanical Seal Guide"]
    assert "condition: \"bearing play exceeds 0.1 mm\"" in rendered

    # 2. Absent aliases + structured relations (applied through ObsidianStore.apply_ops)
    bearing_rel = "wiki/guides/pump-bearing-legacy.md"
    bearing_orig_fm, _ = parse_document(
        (vault / bearing_rel).read_text(encoding="utf-8"), strict=True
    )
    store = ObsidianStore(vault)
    store.apply_ops(
        [
            AddAliasOp(
                target=StorageRef(adapter="obsidian", locator=bearing_rel),
                alias="Bearing Check Legacy",
                rationale="round-trip test",
                confidence=1.0,
            )
        ]
    )
    bearing_after_fm, _ = parse_document(
        (vault / bearing_rel).read_text(encoding="utf-8"), strict=True
    )
    assert bearing_after_fm["aliases"] == ["Bearing Check Legacy"]
    assert _typed_equal(bearing_after_fm["relations"], bearing_orig_fm["relations"])

    # 3. Flow-style list of mappings + empty aliases key
    flow_doc = (
        "---\n"
        'title: "Flow Relations"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Flow test."\n'
        "aliases:\n"
        "entity_type: repair_guide\n"
        "entity_id: RG-FLOW-1\n"
        "relations:\n"
        '  - { type: sub_guide, target: RG-LEG-02, note: "inline map" }\n'
        "---\n"
        "Body text.\n"
    )
    flow_orig_fm, _ = parse_document(flow_doc, strict=True)
    flow_after = safe_add_alias_render(flow_doc, "Flow Alias")
    flow_after_fm, _ = parse_document(flow_after, strict=True)
    assert flow_after_fm["aliases"] == ["Flow Alias"]
    assert _typed_equal(flow_after_fm["relations"], flow_orig_fm["relations"])


def test_symlink_control_dir_without_schema_matches_absent_control_dir_byte_for_byte(
    tmp_path: Path,
):
    """F1 regression: symlinked .octopus-kb without domain-schema.yaml is treated as absent
    and produces byte-identical outputs to a vault with no .octopus-kb."""
    from octopus_kb_compound.domain_index import load_domain_schema

    _, mcp_tools = _import_mcp()
    empty_target = (tmp_path / "empty_ctrl_target").resolve()
    empty_target.mkdir()

    def _run_all(slot_name: str, *, add_symlink_ctrl: bool) -> dict:
        run_root = (tmp_path / slot_name).resolve()
        run_root.mkdir()
        root_bytes = str(run_root).encode("utf-8")
        vault = run_root / "vault"
        shutil.copytree(LEGACY_VAULT, vault)
        if add_symlink_ctrl:
            (vault / ".octopus-kb").symlink_to(empty_target)
        assert load_domain_schema(vault) is None

        lint_txt = _run_cli(cli_main, ["lint", str(vault)])
        lint_json = _run_cli(cli_main, ["lint", str(vault), "--json"])
        nb_txt = _run_cli(cli_main, ["neighbors", TARGET_PAGE, "--vault", str(vault)])
        nb_json = _run_cli(cli_main, ["neighbors", TARGET_PAGE, "--vault", str(vault), "--json"])
        graph_out = run_root / "graph_out"
        eg = _run_cli(cli_main, ["export-graph", str(vault), "--out", str(graph_out)])
        mcp_graph = json.dumps(
            mcp_tools.export_graph(vault), ensure_ascii=False, sort_keys=True
        ).encode("utf-8")

        return {
            "lint_txt": (lint_txt[0], _encode_bytes(lint_txt[1], root_bytes), _encode_bytes(lint_txt[2], root_bytes)),
            "lint_json": (lint_json[0], _encode_bytes(lint_json[1], root_bytes), _encode_bytes(lint_json[2], root_bytes)),
            "nb_txt": (nb_txt[0], _encode_bytes(nb_txt[1], root_bytes), _encode_bytes(nb_txt[2], root_bytes)),
            "nb_json": (nb_json[0], _encode_bytes(nb_json[1], root_bytes), _encode_bytes(nb_json[2], root_bytes)),
            "eg": (eg[0], _encode_bytes(eg[1], root_bytes), _encode_bytes(eg[2], root_bytes)),
            "graph_files": _snapshot_dir_bytes(graph_out, root_bytes),
            "mcp_graph": _encode_bytes(mcp_graph, root_bytes),
        }

    plain = _run_all("no_ctrl", add_symlink_ctrl=False)
    symlinked = _run_all("symlink_ctrl", add_symlink_ctrl=True)
    assert symlinked == plain
    assert symlinked["lint_txt"][0] == 0
    assert symlinked["eg"][0] == 0
    assert symlinked["nb_txt"][0] == 0
