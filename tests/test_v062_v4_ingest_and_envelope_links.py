"""v0.6.2 V4 regression tests: refuse pre-planted symlinks and hard links in ingest and envelope writes (S3)."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from octopus_kb_compound import cli, envelope as envelope_mod, ingest, txn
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
        lambda _path, *, max_file_bytes=None: ("# Demo\n\nBody.\n", {"title": "demo", "ingest_method": "markitdown"}),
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
    """Inverted test_nested_raw_ancestor: nested raw/ without vault= requires vault; explicit vault refuses symlink."""
    v = _seed(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (v / "raw" / "link").symlink_to(outside)
    dest = v / "raw" / "link" / "child" / "grandchild"
    kwargs = {"vault": v} if explicit else {}
    expected = r"control_tree_unsafe" if explicit else r"ingest_vault_required"

    with pytest.raises(ValidateInputError, match=expected):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, dest, **kwargs)
    assert list(outside.iterdir()) == []


def test_w3_nested_ingest_derives_octopus_kb_root_and_defeats_decoy_marker(tmp_path):
    """Nested destination without vault= raises ingest_vault_required; explicit vault= defeats decoy .octopus-kb/."""
    v = _seed(tmp_path)
    (v / ".octopus-kb").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    (outside / "child" / ".octopus-kb").mkdir(parents=True)
    (v / "custom").mkdir()
    (v / "custom" / "link").symlink_to(outside)
    dest = v / "custom" / "link" / "child" / "grandchild"

    with pytest.raises(ValidateInputError, match=r"ingest_vault_required"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, dest)
    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, dest, vault=v)
    assert not (outside / "child" / "grandchild").exists()


def test_w3_nested_without_trusted_root_fails_closed_while_single_level_and_valid_nested_work(tmp_path):
    """L5: without vault=, only single-level <parent>/raw is accepted; nested requires explicit vault=."""
    orphan_nested = tmp_path / "plain" / "child" / "grandchild"
    with pytest.raises(ValidateInputError, match=r"ingest_vault_required"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, orphan_nested)
    assert not (tmp_path / "plain").exists()

    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "link").symlink_to(outside)
    with pytest.raises(ValidateInputError, match=r"ingest_vault_required"):
        ingest.generate_raw_page("test", {"title": "demo", "ingest_method": "test"}, tmp_path / "link" / "a" / "b")
    assert list(outside.iterdir()) == []

    # Non-raw single-level destination without vault= is also rejected
    with pytest.raises(ValidateInputError, match=r"ingest_vault_required"):
        ingest.generate_raw_page("hello", {"title": "single", "ingest_method": "test"}, tmp_path / "notes")
    assert not (tmp_path / "notes").exists()

    # Single-level call directly inside raw/ without vault= keeps working
    v = _seed(tmp_path / "vault")
    single = ingest.generate_raw_page("hello", {"title": "single", "ingest_method": "test"}, v / "raw")
    assert single == v / "raw" / "single.md"
    assert single.is_file()

    # Nested destination under vault/raw/ without vault= raises ingest_vault_required, while explicit vault= succeeds
    with pytest.raises(ValidateInputError, match=r"ingest_vault_required"):
        ingest.generate_raw_page(
            "nested body", {"title": "nested", "ingest_method": "test"}, v / "raw" / "sub" / "deep"
        )
    assert not (v / "raw" / "sub").exists()

    nested_ok = ingest.generate_raw_page(
        "nested body", {"title": "nested", "ingest_method": "test"}, v / "raw" / "sub" / "deep", vault=v
    )
    assert nested_ok == v / "raw" / "sub" / "deep" / "nested.md"
    assert nested_ok.is_file()


@pytest.mark.parametrize("kind", ["nomarker", "decoy", "raw_alias", "raw", "outer_marker", "explicit", "lstat_eio"])
def test_l5_inverted_root_inference_all_variants(tmp_path, kind, monkeypatch):
    """Inverted test_root_inference (all variants): nested without vault= raises ingest_vault_required."""
    v = _seed(tmp_path)
    outside = tmp_path / "outside"
    child = outside / "existing"
    child.mkdir(parents=True)
    if kind in ("decoy", "outer_marker", "lstat_eio", "raw", "raw_alias"):
        (child / ".octopus-kb").mkdir()
    if kind in ("outer_marker", "lstat_eio"):
        (v / ".octopus-kb").mkdir()
    parent = v / ("raw" if kind in ("raw", "raw_alias") else "custom")
    parent.mkdir(exist_ok=True)
    link = parent / "jump"
    link.symlink_to(outside)
    if kind == "raw_alias":
        if not (v / "RAW").exists():
            pytest.skip("case-sensitive disk")
        link = v / "RAW" / "jump"
    dest = link / "existing" / "nested"

    if kind == "lstat_eio":
        orig = os.lstat

        def error(path, *args, **kw):
            if Path(path) == link:
                raise OSError(errno.EIO, "read failed")
            return orig(path, *args, **kw)

        monkeypatch.setattr(os, "lstat", error)

    expected = r"control_tree_unsafe" if kind == "explicit" else r"ingest_vault_required"
    kwargs = {"vault": v} if kind == "explicit" else {}
    with pytest.raises(ValidateInputError, match=expected):
        ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, dest, **kwargs)
    assert not (child / "nested").exists()


def test_l5_nested_trailing_raw_and_symlinked_raw_without_vault_refused(tmp_path):
    """L5: nested destinations ending in /raw under a vault or raw/, and symlinked raw/, refuse without vault=."""
    v = _seed(tmp_path)
    (v / ".octopus-kb").mkdir(exist_ok=True)
    outside = tmp_path / "outside"
    (outside / "existing").mkdir(parents=True)
    (v / "custom").mkdir()
    (v / "custom" / "jump").symlink_to(outside)
    (v / "raw" / "jump").symlink_to(outside)

    with pytest.raises(ValidateInputError, match=r"ingest_vault_required"):
        ingest.generate_raw_page(
            "note", {"title": "demo", "ingest_method": "test"}, v / "custom" / "jump" / "existing" / "raw"
        )
    with pytest.raises(ValidateInputError, match=r"ingest_vault_required"):
        ingest.generate_raw_page(
            "note", {"title": "demo", "ingest_method": "test"}, v / "raw" / "jump" / "existing" / "raw"
        )
    assert not (outside / "existing" / "raw").exists()

    # Symlinked single-level raw/ without vault= refuses with ingest_vault_required (and control_tree_unsafe with vault=)
    v2 = _seed(tmp_path / "symraw")
    (v2 / "raw").rename(v2 / "raw_orig")
    (v2 / "raw").symlink_to(outside)
    with pytest.raises(ValidateInputError, match=r"ingest_vault_required") as exc_info:
        ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, v2 / "raw")
    assert "vault=" in str(exc_info.value)
    with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
        ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, v2 / "raw", vault=v2)
    assert not (outside / "demo.md").exists()


def test_l7_inverted_no_umask_call_and_kernel_masked_temp_create(tmp_path, monkeypatch):
    """Inverted test_process_umask_change: ingest never calls os.umask and opens temp with O_EXCL|O_NOFOLLOW 0666."""
    assert not hasattr(txn, "default_create_mode")
    v = _seed(tmp_path)
    prior = os.umask(0o022)
    ordinary = tmp_path / "other"
    seen_opens: list[tuple[int, int]] = []
    real_open = os.open

    def spy_open(path, flags, *args, **kwargs):
        p = Path(path)
        if p.parent == (v / "raw").resolve() and p.name.endswith(".tmp"):
            mode_arg = args[0] if args else kwargs.get("mode", 0o777)
            seen_opens.append((flags, mode_arg))
            ordinary.write_bytes(b"test")
        return real_open(path, flags, *args, **kwargs)

    try:
        monkeypatch.setattr(os, "umask", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("os.umask called")))
        monkeypatch.setattr(os, "open", spy_open)
        out = ingest.generate_raw_page("body", {"title": "demo", "ingest_method": "test"}, v / "raw", vault=v)
        assert stat.S_IMODE(out.stat().st_mode) == 0o644
        assert stat.S_IMODE(ordinary.stat().st_mode) == 0o644
    finally:
        monkeypatch.undo()
        os.umask(prior)

    assert len(seen_opens) == 1
    flags, mode_arg = seen_opens[0]
    assert flags & os.O_CREAT
    assert flags & os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        assert flags & os.O_NOFOLLOW
    assert mode_arg == 0o666


@pytest.mark.parametrize("mask", [0, 0o002, 0o022, 0o027, 0o077, 0o177])
@pytest.mark.parametrize("fallback", [False, True])
def test_l7_mode_and_limit_all_masks_and_fallback(tmp_path, mask, fallback, monkeypatch):
    """Keep test_mode_and_limit passing across all 6 masks and both hardlink and O_EXCL fallback paths."""
    v = _seed(tmp_path)
    raw = v / "raw"
    if fallback:
        monkeypatch.setattr(
            os,
            "link",
            lambda *a, **kw: (_ for _ in ()).throw(OSError(errno.EOPNOTSUPP, "no link")),
        )
    oldmask = os.umask(mask)
    try:
        for n in (248, 252):
            title = "a" * n
            p = ingest.generate_raw_page("test", {"title": title, "ingest_method": "test"}, raw, vault=v)
            expected_digest = hashlib.sha256(title.encode("utf-8")).hexdigest()[:8]
            assert len(p.name.encode("utf-8")) == 120
            assert p.name.endswith(f"-{expected_digest}.md")
            assert stat.S_IMODE(p.stat().st_mode) == (0o666 & ~mask)
        assert not list(raw.glob("*.tmp"))
    finally:
        os.umask(oldmask)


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
    expected_digest = hashlib.sha256(long_title.encode("utf-8")).hexdigest()[:8]
    assert len(out.name.encode("utf-8")) == 120
    assert out.name.endswith(f"-{expected_digest}.md")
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


@pytest.mark.parametrize("kind", ["bare", "marked", "explicit", "flat", "nested", "vault_under_raw"])
def test_n4_inverted_implicit_raw_all_cases(tmp_path, kind):
    """N4 (inverted test_implicit_raw): unmarked vault trailing /raw beyond symlink refuses with ingest_vault_required."""
    v = _seed(tmp_path)
    sub = tmp_path / "notes"
    (sub / "existing").mkdir(parents=True)
    (v / "custom").mkdir()
    (v / "custom" / "jump").symlink_to(sub)
    dest = v / "custom" / "jump" / "existing" / "raw"
    if kind == "marked":
        (v / ".octopus-kb").mkdir()

    if kind == "flat":
        out = ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, v / "raw")
        assert out.is_file()
    elif kind == "explicit":
        with pytest.raises(ValidateInputError, match=r"control_tree_unsafe"):
            ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, dest, vault=v)
        assert not (sub / "existing" / "raw").exists()
    else:
        if kind == "nested":
            dest = v / "raw" / "nested"
        if kind == "vault_under_raw":
            v = _seed(tmp_path / "raw")
            (v / ".octopus-kb").mkdir()
            dest = v / "raw"
        with pytest.raises(ValidateInputError, match=r"ingest_vault_required") as exc_info:
            ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, dest)
        assert "vault=" in str(exc_info.value)
        if kind == "bare":
            assert not (sub / "existing" / "raw").exists()
        if kind == "vault_under_raw":
            assert ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, dest, vault=v).is_file()


@pytest.mark.parametrize(
    "case",
    [
        "real_octopus_kb_dir",
        "real_wiki_dir",
        "missing_raw_dir",
        "missing_vault_markers",
        "symlink_vault_dir",
        "symlink_raw_dir",
        "symlink_wiki_marker",
        "symlink_octopus_kb_marker",
        "nested_vault_under_unmarked_wiki",
        "dotdot_escape",
    ],
)
def test_n4_implicit_raw_requires_real_vault_raw_and_marker_dirs(tmp_path, case):
    """N4: without vault=, accept ONLY lexical <vault>/raw where <vault>, raw/, and (.octopus-kb/ or wiki/) are real dirs."""
    outside = tmp_path / "outside"
    outside.mkdir()
    v = tmp_path / "vault"

    if case == "real_octopus_kb_dir":
        (v / "raw").mkdir(parents=True)
        (v / ".octopus-kb").mkdir()
        out = ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, v / "raw")
        assert out == (v / "raw" / "demo.md").resolve() and out.is_file()
        return
    if case == "real_wiki_dir":
        (v / "raw").mkdir(parents=True)
        (v / "wiki").mkdir()
        out = ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, v / "raw")
        assert out == (v / "raw" / "demo.md").resolve() and out.is_file()
        return

    if case == "missing_raw_dir":
        (v / "wiki").mkdir(parents=True)
        dest = v / "raw"
    elif case == "missing_vault_markers":
        (v / "raw").mkdir(parents=True)
        dest = v / "raw"
    elif case == "symlink_vault_dir":
        (outside / "raw").mkdir()
        (outside / "wiki").mkdir()
        v.symlink_to(outside)
        dest = v / "raw"
    elif case == "symlink_raw_dir":
        (v / "wiki").mkdir(parents=True)
        (v / "raw").symlink_to(outside)
        dest = v / "raw"
    elif case == "symlink_wiki_marker":
        (v / "raw").mkdir(parents=True)
        (v / "wiki").symlink_to(outside)
        dest = v / "raw"
    elif case == "symlink_octopus_kb_marker":
        (v / "raw").mkdir(parents=True)
        (v / ".octopus-kb").symlink_to(outside)
        dest = v / "raw"
    elif case == "nested_vault_under_unmarked_wiki":
        (v / "wiki").mkdir(parents=True)
        (outside / "inner" / "raw").mkdir(parents=True)
        (outside / "inner" / "wiki").mkdir(parents=True)
        (v / "custom").mkdir()
        (v / "custom" / "jump").symlink_to(outside)
        dest = v / "custom" / "jump" / "inner" / "raw"
    else:
        (v / "raw").mkdir(parents=True)
        (v / "wiki").mkdir()
        dest = v / "wiki" / ".." / "raw"

    with pytest.raises(ValidateInputError, match=r"ingest_vault_required") as exc_info:
        ingest.generate_raw_page("note", {"title": "demo", "ingest_method": "test"}, dest)
    assert "vault=" in str(exc_info.value)
    assert not (outside / "demo.md").exists()
    assert not (outside / "inner" / "raw" / "demo.md").exists()
