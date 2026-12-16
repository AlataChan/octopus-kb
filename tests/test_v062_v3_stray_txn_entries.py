"""v0.6.2 V3 regression tests: OS metadata files and stray non-directory entries under txn/."""

from __future__ import annotations

import os
import re

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit
from tests.test_apply import _append_log_proposal, _seed


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


@pytest.mark.parametrize(
    "meta_name",
    [".DS_Store", "Thumbs.db", "desktop.ini", "._p1.a1", "._.DS_Store"],
)
def test_v3_inverted_metadata_orphan_ignores_os_metadata_and_never_deletes(tmp_path, meta_name):
    """Inverted test_metadata_orphan: known OS metadata regular files under txn/ are ignored and kept."""
    v, k, p = _start(tmp_path)
    txn_root = k / "txn"
    txn_root.mkdir(parents=True)
    meta = txn_root / meta_name
    meta.write_bytes(b"os-metadata")

    assert audit.find_open_transaction(v) is None
    res = a.apply_proposal(v, p)
    assert res.status == "applied"
    assert res.cleanup_pending is False
    assert meta.read_bytes() == b"os-metadata"
    assert (v / "wiki" / "LOG.md").read_text(encoding="utf-8").count("hello") == 1


@pytest.mark.parametrize("stray_name", ["notes.txt", "README.md", "p1", "p1.a1"])
def test_v3_other_stray_file_under_txn_refuses_unexpected_txn_entry_and_never_deletes(tmp_path, stray_name):
    """Non-metadata regular files directly under txn/ refuse with unexpected_txn_entry:<name> (never orphan)."""
    v, k, p = _start(tmp_path)
    txn_root = k / "txn"
    txn_root.mkdir(parents=True)
    stray = txn_root / stray_name
    stray.write_bytes(b"stray-content")

    with pytest.raises(a.ValidateInputError) as exc_open:
        audit.find_open_transaction(v)
    msg_open = str(exc_open.value)
    assert f"unexpected_txn_entry:{stray_name}" in msg_open
    assert "remove" in msg_open.lower()
    assert "orphan_transaction" not in msg_open

    with pytest.raises(a.ValidateInputError) as exc_apply:
        a.apply_proposal(v, p)
    msg_apply = str(exc_apply.value)
    assert f"unexpected_txn_entry:{stray_name}" in msg_apply
    assert "remove" in msg_apply.lower()
    assert "orphan_transaction" not in msg_apply

    # Recovering p1 when p1 or p1.a1 is a stray regular file must also not misreport as orphan
    if stray_name in ("p1", "p1.a1"):
        with pytest.raises(a.ValidateInputError, match=rf"unexpected_txn_entry:{re.escape(stray_name)}"):
            a.recover_proposal("p1", v)

    assert stray.read_bytes() == b"stray-content"
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


@pytest.mark.parametrize("link_name", [".DS_Store", "Thumbs.db", "._p1.a1", "stray.txt"])
def test_v3_symlink_under_txn_is_still_refused_even_with_metadata_name(tmp_path, link_name):
    """Symlinks directly under txn/ remain refused as control_tree_unsafe even if named like OS metadata."""
    v, k, p = _start(tmp_path)
    txn_root = k / "txn"
    txn_root.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep-outside")
    link = txn_root / link_name
    link.symlink_to(outside)

    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe"):
        audit.find_open_transaction(v)
    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe"):
        a.apply_proposal(v, p)

    assert link.is_symlink()
    assert outside.read_bytes() == b"keep-outside"
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_v3_stray_fifo_under_txn_gets_unexpected_txn_entry_with_hint_on_lock_walk(tmp_path):
    """Inverted test_stray_fifo: a FIFO directly under txn/ gets unexpected_txn_entry + hint on lock walk too."""
    v, k, p = _start(tmp_path)
    txn_root = k / "txn"
    txn_root.mkdir(parents=True)
    fifo = txn_root / "._p1.a1"
    os.mkfifo(fifo)

    for call in (
        lambda: audit.find_open_transaction(v),
        lambda: a.apply_proposal(v, p),
        lambda: a.recover_proposal("p1", v),
    ):
        with pytest.raises(a.ValidateInputError) as exc_info:
            call()
        msg = str(exc_info.value)
        assert "unexpected_txn_entry:._p1.a1" in msg
        assert "remove" in msg.lower()
        assert "control_tree_unsafe" not in msg

    assert fifo.is_fifo()
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
