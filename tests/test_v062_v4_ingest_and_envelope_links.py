"""v0.6.2 V4 regression tests: refuse pre-planted symlinks and hard links in ingest and envelope writes (S3)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from octopus_kb_compound import cli, envelope as envelope_mod, ingest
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


@pytest.mark.parametrize("explicit", [False, True])
def test_w3_inverted_nested_raw_ancestor(tmp_path, explicit):
    """Inverted test_nested_raw_ancestor: nested raw/ ancestor symlink is refused even without vault=."""
    v = _seed(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (v / "raw" / "link").symlink_to(outside)
    dest = v / "raw" / "link" / "child" / "grandchild"
    kwargs = {"vault": v} if explicit else {}

    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, dest, **kwargs)
    assert list(outside.iterdir()) == []


def test_w3_nested_ingest_derives_octopus_kb_root_and_defeats_decoy_marker(tmp_path):
    """Without vault=, derive nearest .octopus-kb/ ancestor and reject symlinks even if target has .octopus-kb/."""
    v = _seed(tmp_path)
    (v / ".octopus-kb").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    (outside / "child" / ".octopus-kb").mkdir(parents=True)
    (v / "custom").mkdir()
    (v / "custom" / "link").symlink_to(outside)
    dest = v / "custom" / "link" / "child" / "grandchild"

    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, dest)
    assert not (outside / "child" / "grandchild").exists()


def test_w3_nested_without_trusted_root_fails_closed_while_single_level_and_valid_nested_work(tmp_path):
    """Nested destinations without any trusted vault root fail closed; single-level and real in-vault nested work."""
    # Nested destination with no .octopus-kb/ and no raw/ fails closed before creating anything
    orphan_nested = tmp_path / "plain" / "child" / "grandchild"
    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, orphan_nested)
    assert not (tmp_path / "plain").exists()

    # Nested through symlink with no vault marker also fails closed
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "link").symlink_to(outside)
    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, tmp_path / "link" / "a" / "b")
    assert list(outside.iterdir()) == []

    # Existing single-level call keeps working (both non-raw existing parent and raw/)
    single = ingest.generate_raw_page("hello", {"title": "single", "ingest_method": "test"}, tmp_path / "notes")
    assert single == tmp_path / "notes" / "single.md"
    assert single.is_file()

    # Valid real nested destination under vault/raw/ without vault= works cleanly
    v = _seed(tmp_path / "vault")
    nested_ok = ingest.generate_raw_page(
        "nested body", {"title": "nested", "ingest_method": "test"}, v / "raw" / "sub" / "deep"
    )
    assert nested_ok == v / "raw" / "sub" / "deep" / "nested.md"
    assert nested_ok.is_file()


@pytest.mark.parametrize("mask", [0o022, 0o077, 0o002])
def test_w4_inverted_ingest_mode(tmp_path, mask):
    """Inverted test_ingest_mode: ingested file gets 0666 & ~umask just like an ordinary create."""
    v = _seed(tmp_path)
    prior = os.umask(mask)
    try:
        normal = v / "raw" / "ordinary.md"
        normal.write_bytes(b"ordinary")
        new = ingest.generate_raw_page("test", {"title": "review", "ingest_method": "test"}, v / "raw", vault=v)
        expected_mode = 0o666 & ~mask
        assert stat.S_IMODE(normal.stat().st_mode) == expected_mode
        assert stat.S_IMODE(new.stat().st_mode) == expected_mode
    finally:
        os.umask(prior)


def test_w4_long_248_letter_title_succeeds(tmp_path):
    """A 248-letter title produces a legal 251-char filename without ENAMETOOLONG from temp naming."""
    v = _seed(tmp_path)
    long_title = "a" * 248
    seen_tmp_names: list[str] = []
    real_open = os.open

    def spy_open(path, flags, *args, **kwargs):
        p = Path(path)
        if p.parent == (v / "raw").resolve() and p.name.endswith(".tmp"):
            seen_tmp_names.append(p.name)
        return real_open(path, flags, *args, **kwargs)

    with patch.object(os, "open", spy_open):
        out = ingest.generate_raw_page(
            "long title body",
            {"title": long_title, "ingest_method": "test"},
            v / "raw",
            vault=v,
        )
    assert out.name == f"{long_title}.md"
    assert len(out.name) == 251
    assert out.is_file()
    assert "long title body" in out.read_text(encoding="utf-8")
    assert len(seen_tmp_names) == 1
    assert seen_tmp_names[0].startswith(".okb-") and seen_tmp_names[0].endswith(".tmp")
    assert len(seen_tmp_names[0]) == len(".okb-12345678.tmp")


@pytest.mark.parametrize(
    "link_kind",
    ["hardlink", "symlink_live", "symlink_broken", "parent_symlink", "pointer_symlink_broken", "pointer_hardlink_empty"],
)
def test_w5_inverted_active_pointer_refuses_links(world, link_kind):  # noqa: F811
    """Inverted test_active_pointer_outside_d10: active/ temp and pointer refuse links under D10."""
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
    logical = manifest["logical_document_id"]
    active_dir = v / ".octopus-kb" / "active"
    temp_path = active_dir / f".{logical}.tmp"
    pointer_path = active_dir / logical

    outside_dir = v.parent / f"outside-active-{link_kind}"
    outside_dir.mkdir(parents=True, exist_ok=True)
    target = outside_dir / "canary.dat"

    if link_kind == "parent_symlink":
        active_dir.parent.mkdir(parents=True, exist_ok=True)
        active_dir.symlink_to(outside_dir)
    elif link_kind == "hardlink":
        active_dir.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"keep")
        os.link(target, temp_path)
    elif link_kind == "symlink_live":
        active_dir.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"keep")
        temp_path.symlink_to(target)
    elif link_kind == "symlink_broken":
        active_dir.mkdir(parents=True, exist_ok=True)
        temp_path.symlink_to(target)
    elif link_kind == "pointer_symlink_broken":
        active_dir.mkdir(parents=True, exist_ok=True)
        pointer_path.symlink_to(target)
    elif link_kind == "pointer_hardlink_empty":
        active_dir.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"")
        os.link(target, pointer_path)

    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest_envelope(VAULT_ID, manifest, bundle["parts"], bundle["approval"], now=NOW)

    if link_kind in ("hardlink", "symlink_live"):
        assert target.read_bytes() == b"keep"
    elif link_kind == "pointer_hardlink_empty":
        assert target.read_bytes() == b""
    elif link_kind in ("symlink_broken", "pointer_symlink_broken"):
        assert not target.exists()
    else:
        assert list(outside_dir.iterdir()) == []
    if link_kind not in ("pointer_symlink_broken", "pointer_hardlink_empty"):
        assert not pointer_path.exists()


def test_w5_active_pointer_temp_uses_o_excl_nofollow_and_recovers_after_interrupt(world):  # noqa: F811
    """Active pointer temp open uses O_EXCL | O_NOFOLLOW and still recovers a safe interrupted temp file."""
    v, key, _ = world
    bundle = _bundle(
        v,
        key,
        ["ledger_status: succeeded"],
        placement="manuals/excl.docx",
        statuses=["completed_partial"],
        manifest_status="completed_partial",
    )
    manifest = bundle["manifest"]
    logical = manifest["logical_document_id"]
    expected_tmp = v / ".octopus-kb" / "active" / f".{logical}.tmp"

    seen_flags: list[int] = []
    real_open = os.open

    def spy_open(path, flags, *args, **kwargs):
        if Path(path) == expected_tmp:
            seen_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    with patch.object(os, "open", spy_open):
        envelope_mod.FAULT = "before_rename"
        try:
            with pytest.raises(envelope_mod.ActivationInterrupted):
                ingest_envelope(VAULT_ID, manifest, bundle["parts"], bundle["approval"], now=NOW)
        finally:
            envelope_mod.FAULT = None
        assert expected_tmp.is_file()
        res = ingest_envelope(VAULT_ID, manifest, bundle["parts"], bundle["approval"], now=NOW)
        assert res["status"] == "activated"

    assert len(seen_flags) == 2
    for fl in seen_flags:
        assert fl & os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            assert fl & os.O_NOFOLLOW
