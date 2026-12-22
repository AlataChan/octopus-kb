"""Step 2.0: v0.8.0 compatibility baseline matrix WITH the v1 synthetic domain schema."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import shutil
import sys
from pathlib import Path

from octopus_kb_compound.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO_ROOT / "mcp"
DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "domain_p2"
BASELINE_FILE = FIXTURE_DIR / "v080_baseline.json"
TARGET_PAGE = "wiki/guides/rg-201-seal-overhaul.md"
IMAGE_PAGE = "wiki/specs/sp-309-seal-diagram.md"
IMAGE_ASSET = "raw/assets/pump/seal-diagram.png"
ROOT_TOKEN = "__CONTROLLED_ROOT__"

# Minimal deterministic 1x1 PNG bytes for the tmp-copy image rewriting fixture.
_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)

_IMAGE_PAGE_CONTENT = (
    "---\n"
    'title: "Seal Assembly Diagram"\n'
    "type: entity\n"
    "lang: en\n"
    "role: entity\n"
    "layer: wiki\n"
    'summary: "Universal-scope diagram reference for mechanical seal checks."\n'
    "tags: [pump, seal]\n"
    "aliases:\n"
    '  - "Seal Diagram Ref"\n'
    "entity_type: spec_sheet\n"
    "entity_id: SP-309\n"
    "---\n"
    "# Seal Assembly Diagram\n\n"
    "Reference diagram for all pump models:\n\n"
    "![Seal diagram](../../raw/assets/pump/seal-diagram.png)\n\n"
    "Embed form: ![[seal-diagram.png]]\n"
)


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


def _seed_v1_vault_with_image(dest: Path, *, enable_rewrite: bool) -> None:
    shutil.copytree(DOMAIN_VAULT, dest)
    asset_path = dest / IMAGE_ASSET
    asset_path.parent.mkdir(parents=True, exist_ok=True)
    asset_path.write_bytes(_MINIMAL_PNG)

    img_page = dest / IMAGE_PAGE
    img_page.write_text(_IMAGE_PAGE_CONTENT, encoding="utf-8")

    # Link the added page from wiki/INDEX.md so core lint remains clean.
    index_file = dest / "wiki" / "INDEX.md"
    index_text = index_file.read_text(encoding="utf-8")
    if "Seal Assembly Diagram" not in index_text:
        index_file.write_text(
            index_text.rstrip("\n") + "\n- [[Seal Assembly Diagram]]\n",
            encoding="utf-8",
        )

    if enable_rewrite:
        (dest / ".octopus-kb" / "config.toml").write_text(
            'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\n',
            encoding="utf-8",
        )


def capture_v080_matrix(tmp_path: Path) -> dict:
    """Capture the v0.8.0 compatibility matrix with the v1 synthetic domain schema."""
    mcp_cli, mcp_tools = _import_mcp()
    run_root = (tmp_path / "run_v080").resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    root_str = str(run_root)
    root_bytes = root_str.encode("utf-8")

    vault_plain = run_root / "vault_plain"
    _seed_v1_vault_with_image(vault_plain, enable_rewrite=False)
    assert (vault_plain / ".octopus-kb" / "domain-schema.yaml").is_file()

    vault_rewrite = run_root / "vault_rewrite"
    _seed_v1_vault_with_image(vault_rewrite, enable_rewrite=True)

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

    # 3. CLI export-graph (4 files)
    graph_out = run_root / "cli_graph_out"
    eg_rc, eg_out, eg_err = _run_cli(
        cli_main, ["export-graph", str(vault_plain), "--out", str(graph_out)]
    )
    graph_files = _snapshot_dir_bytes(graph_out, root_bytes)

    # 4. CLI export-wiki (rewrite OFF and ON)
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

    # 5. MCP export_graph, neighbors, export_wiki (rewrite OFF and ON) + MCP CLI wrappers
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

    # 6. Live parity checks
    cli_nodes = json.loads((graph_out / "nodes.json").read_text(encoding="utf-8"))
    cli_edges = json.loads((graph_out / "edges.json").read_text(encoding="utf-8"))
    cli_manifest = json.loads((graph_out / "manifest.json").read_text(encoding="utf-8"))
    assert cli_nodes == mcp_graph_dict["nodes"]
    assert cli_edges == mcp_graph_dict["edges"]
    assert cli_manifest["provenance"] == mcp_graph_dict["provenance"]
    assert cli_manifest["domain_schema"]["version"] == 1
    assert cli_manifest["domain_schema"]["domain"] == "pump_service"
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


def test_v1_schema_matches_v080_baseline_byte_for_byte(tmp_path: Path):
    assert BASELINE_FILE.is_file(), f"missing v0.8.0 baseline: {BASELINE_FILE}"
    expected = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    actual = capture_v080_matrix(tmp_path)

    assert sorted(actual.keys()) == sorted(expected.keys())
    for section in expected:
        assert actual[section] == expected[section], f"v0.8.0 baseline mismatch in {section}"

    # Verify all 4 graph artifacts exist and rewrite ON produced a positive rewrite count.
    assert sorted(actual["cli_export_graph"]["files"]) == [
        "aliases.json",
        "edges.json",
        "manifest.json",
        "nodes.json",
    ]
    assert actual["mcp_export_wiki_on"]["result"]["links_rewritten"] > 0
    assert actual["mcp_export_wiki_off"]["result"]["links_rewritten"] == 0

    run_root = (tmp_path / "run_v080").resolve()
    root_bytes = str(run_root).encode("utf-8")
    cli_on_stdout = _decode_bytes(
        actual["cli_export_wiki_on"]["stdout"], root_bytes
    ).decode("utf-8")
    assert f"links_rewritten: {actual['mcp_export_wiki_on']['result']['links_rewritten']}" in cli_on_stdout
    rewritten_page = _decode_bytes(
        actual["cli_export_wiki_on"]["files"][IMAGE_PAGE], root_bytes
    ).decode("utf-8")
    plain_page = _decode_bytes(
        actual["cli_export_wiki_off"]["files"][IMAGE_PAGE], root_bytes
    ).decode("utf-8")
    assert "https://cdn.example.com/kb/raw/assets/pump/seal-diagram.png" in rewritten_page
    assert "https://cdn.example.com/kb/" not in plain_page
