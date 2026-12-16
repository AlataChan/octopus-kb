"""v0.6.2 V4 regression tests: refuse pre-planted symlinks and hard links in ingest and envelope writes (S3)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from octopus_kb_compound import cli, ingest
from octopus_kb_compound.proposals import ValidateInputError
from tests.test_apply import _seed
from tests.test_phase2a_lineage import NOW, VAULT_ID, _bundle, ingest_envelope, world  # noqa: F401

MCP_SRC = Path(__file__).resolve().parents[1] / "mcp"
if str(MCP_SRC) not in sys.path:
    sys.path.insert(0, str(MCP_SRC))
from octopus_kb_mcp import tools as mcp_tools  # noqa: E402


@pytest.mark.parametrize("mode", ["leaf_broken", "leaf_live", "leaf_hardlink", "parent", "nested_parent"])
def test_v4_inverted_raw_ingest_refuses_links_and_preserves_target(tmp_path, mode):
    """Inverted test_raw_ingest_destination[leaf,parent] + hardlink leaf + nested symlink parent."""
    v = _seed(tmp_path)
    other = tmp_path / "fixture"
    other.mkdir()
    decoy = other / "demo.md"

    if mode == "parent":
        (v / "raw").rename(v / "raw_original")
        (v / "raw").symlink_to(other)
    elif mode == "nested_parent":
        (v / "raw" / "nested").symlink_to(other)
    elif mode == "leaf_broken":
        (v / "raw" / "demo.md").symlink_to(decoy)
    elif mode == "leaf_live":
        decoy.write_bytes(b"original-live-target\n")
        (v / "raw" / "demo.md").symlink_to(decoy)
    elif mode == "leaf_hardlink":
        decoy.write_bytes(b"original-hardlink-target\n")
        os.link(decoy, v / "raw" / "demo.md")

    if mode == "nested_parent":
        with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
            ingest.generate_raw_page(
                "demo",
                {"title": "demo", "ingest_method": "test"},
                v / "raw" / "nested",
                vault=v,
            )
    else:
        with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
            mcp_tools.ingest(v, "demo", title="demo")

    if mode in ("parent", "nested_parent", "leaf_broken"):
        assert not decoy.exists()
    elif mode == "leaf_live":
        assert decoy.read_bytes() == b"original-live-target\n"
    elif mode == "leaf_hardlink":
        assert decoy.read_bytes() == b"original-hardlink-target\n"
    assert not (v / "raw" / "demo-2.md").exists()


def test_v4_cli_ingest_file_refuses_symlinked_raw_dir(tmp_path, monkeypatch, capsys):
    """CLI ingest-file exits 2 without writing through a symlinked raw/ directory."""
    v = _seed(tmp_path)
    other = tmp_path / "outside"
    other.mkdir()
    (v / "raw").rename(v / "raw_original")
    (v / "raw").symlink_to(other)

    src_file = tmp_path / "note.txt"
    src_file.write_text("# Demo\n\nBody.\n", encoding="utf-8")
    monkeypatch.setattr(
        ingest,
        "convert_file_to_markdown",
        lambda _path: ("# Demo\n\nBody.\n", {"title": "demo", "ingest_method": "markitdown"}),
    )

    rc = cli.main(["ingest-file", str(src_file), "--vault", str(v)])
    assert rc == 2
    assert "control_tree_unsafe" in capsys.readouterr().err
    assert not (other / "demo.md").exists()


@pytest.mark.parametrize("target_kind", ["revisions_bindings", "revisions_page", "activations", "staging"])
@pytest.mark.parametrize("link_kind", ["hardlink", "symlink_broken", "symlink_live", "parent_symlink"])
def test_v4_inverted_envelope_writes_refuse_preexisting_links(world, target_kind, link_kind):  # noqa: F811
    """Inverted test_frozen_ingestion_preexisting_link[revisions,activations] + staging/ coverage."""
    v, key, _ = world
    bundle = _bundle(
        v,
        key,
        ["ledger_status: succeeded"],
        placement="manuals/partial.docx",
        statuses=["completed_partial"],
        manifest_status="completed_partial",
    )
    manifest = bundle["manifest"]
    part = bundle["parts"][0]
    root = v / ".octopus-kb"
    rev = manifest["revision_id"]
    logical = manifest["logical_document_id"]
    digest = part["part_digest"]

    if target_kind == "revisions_bindings":
        target = root / "revisions" / rev / "bindings.json"
        parent_to_link = root / "revisions"
    elif target_kind == "revisions_page":
        target = root / "revisions" / rev / "0000.md"
        parent_to_link = root / "revisions" / rev
    elif target_kind == "activations":
        target = root / "activations" / f"{logical}.jsonl"
        parent_to_link = root / "activations"
    else:
        target = root / "staging" / logical / rev / f"{digest}.json"
        parent_to_link = root / "staging" / logical

    outside = v.parent / f"outside-{target_kind}-{link_kind}"
    outside.mkdir(parents=True, exist_ok=True)
    dummy = outside / "canary.dat"

    if link_kind == "parent_symlink":
        parent_to_link.parent.mkdir(parents=True, exist_ok=True)
        parent_to_link.symlink_to(outside)
    elif link_kind == "hardlink":
        target.parent.mkdir(parents=True, exist_ok=True)
        dummy.write_bytes(b"original bytes\n")
        os.link(dummy, target)
    elif link_kind == "symlink_live":
        target.parent.mkdir(parents=True, exist_ok=True)
        dummy.write_bytes(b"original bytes\n")
        target.symlink_to(dummy)
    elif link_kind == "symlink_broken":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(dummy)

    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest_envelope(VAULT_ID, manifest, bundle["parts"], bundle["approval"], now=NOW)

    if link_kind in ("hardlink", "symlink_live"):
        assert dummy.read_bytes() == b"original bytes\n"
    elif link_kind == "symlink_broken":
        assert not dummy.exists()
    else:
        assert list(outside.iterdir()) == []
    assert not (root / "active" / logical).exists()
