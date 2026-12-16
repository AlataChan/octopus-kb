"""Tier A round-2 regression tests for M2 (snapshot once) and M3 (guarded primitives + Rule b)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit
from octopus_kb_compound.adapters.obsidian import store
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


def _fail_mark_applied(v, p):
    with patch.object(audit, "mark_applied", side_effect=OSError("injected")), pytest.raises(
        a.ValidateRuntimeError
    ):
        a.apply_proposal(v, p)
    return audit.find_entry(v, p["id"])


def _editor(path: Path, data: bytes) -> None:
    tmp = path.with_name("editor.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# --- M2: Snapshot once ---


def test_prepare_gap(tmp_path):
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "LOG.md"
    orig_prepare = store.ObsidianStore.prepare_ops

    def edit_after_prepare(*args, **kwargs):
        prepared = orig_prepare(*args, **kwargs)
        _editor(dest, b"editor saved after preparing\n")
        return prepared

    with patch.object(store.ObsidianStore, "prepare_ops", edit_after_prepare):
        with pytest.raises(a.ValidateRuntimeError, match="stale_pre_image"):
            a.apply_proposal(v, p)

    # Editor bytes must survive untouched and backup must match the prepared pre-image
    assert dest.read_bytes() == b"editor saved after preparing\n"
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    entry = audit.find_entry(v, "p1")
    assert entry is not None
    assert json.loads(entry.read_text(encoding="utf-8"))["status"] == "pending"


def test_deleted_after_prepare(tmp_path):
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "LOG.md"
    initial = (
        b"---\ntitle: LOG\ntype: log\nlang: en\nrole: log\nlayer: wiki\nsummary: Log.\n---\n# Log\n"
    )
    dest.write_bytes(initial)
    orig_prepare = store.ObsidianStore.prepare_ops

    def delete_after_prepare(*args, **kwargs):
        prepared = orig_prepare(*args, **kwargs)
        dest.unlink()
        return prepared

    with patch.object(store.ObsidianStore, "prepare_ops", delete_after_prepare):
        with pytest.raises(a.ValidateRuntimeError, match="stale_pre_image"):
            a.apply_proposal(v, p)

    # Deleted file must NOT be silently recreated, and audit must have non-null before_sha256
    assert not dest.exists()
    entry = audit.find_entry(v, "p1")
    assert entry is not None
    data = json.loads(entry.read_text(encoding="utf-8"))
    assert "wiki/LOG.md" in data["modified"]
    assert data["file_hashes"]["wiki/LOG.md"]["before_sha256"] is not None
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == initial


# --- M3: Guarded primitives + Rule (b) ordering ---


def test_recovery_edit_during_temp_sync(tmp_path):
    v, k, p = _start(tmp_path)
    _fail_mark_applied(v, p)
    dest = v / "wiki" / "LOG.md"
    orig_fsync = os.fsync
    saved: list[bool] = []

    def edit_during_temp_fsync(fd):
        if list(dest.parent.glob(".LOG.*.tmp")) and stat.S_ISREG(os.fstat(fd).st_mode):
            _editor(dest, b"new user edit")
            saved.append(True)
        return orig_fsync(fd)

    with patch.object(os, "fsync", edit_during_temp_fsync):
        res = a.recover_proposal("p1", v)

    assert saved
    assert res.status == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/LOG.md" for c in res.conflicts)
    assert dest.read_bytes() == b"new user edit"
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_recovery_rename_during_read(tmp_path):
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "New.md"
    p["operations"] = [_create_op("wiki/New.md")]
    _fail_mark_applied(v, p)
    old_ino = dest.stat().st_ino
    orig_read = os.read
    renamed: list[bool] = []

    def rename_during_read(fd, n):
        data = orig_read(fd, n)
        try:
            if not renamed and os.fstat(fd).st_ino == old_ino:
                _editor(dest, b"new editor replacement")
                assert dest.stat().st_ino != old_ino
                renamed.append(True)
        except OSError:
            pass
        return data

    with patch.object(os, "read", rename_during_read):
        res = a.recover_proposal("p1", v)

    assert renamed
    assert res.status == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/New.md" for c in res.conflicts)
    assert dest.exists()
    assert dest.read_bytes() == b"new editor replacement"


@pytest.mark.xfail(
    reason=(
        "out of threat model: limitation (b) — write injected in the irreducible POSIX "
        "window between the final comparison and the immediate os.replace syscall"
    )
)
def test_write_in_irreducible_replace_window_xfail(tmp_path):
    v, k, p = _start(tmp_path)
    _fail_mark_applied(v, p)
    dest = v / "wiki" / "LOG.md"
    real_replace = os.replace

    def race_inside_syscall_window(src, dst, *args, **kwargs):
        if Path(dst) == dest:
            _editor(dest, b"write inside irreducible window")
        return real_replace(src, dst, *args, **kwargs)

    with patch.object(os, "replace", race_inside_syscall_window):
        a.recover_proposal("p1", v)
    assert dest.read_bytes() == b"write inside irreducible window"
