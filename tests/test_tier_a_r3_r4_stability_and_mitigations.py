"""Tier A round-3 regression tests for R4 (guarded read stability) and B3/B7/S5 mitigations."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, inbox, txn
from octopus_kb_compound.adapters.base import PreparedWrite
from octopus_kb_compound.adapters.obsidian import store
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed, _write_proposal


def _start(tmp_path: Path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


def _fail(v: Path, p: dict, stop=(audit, "mark_applied")) -> Path:
    with patch.object(*stop, side_effect=OSError("simulated stop")), pytest.raises(
        a.ValidateRuntimeError
    ):
        a.apply_proposal(v, p)
    entry = audit.find_entry(v, p["id"])
    assert entry is not None
    return entry


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("phase", ["commit", "restore", "unlink"])
def test_inplace_save_before_final_comparison(tmp_path, phase):
    """Inverted B2/R4: same-length in-place save during guarded read is detected and preserved."""
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "LOG.md"
    if phase == "unlink":
        dest = v / "wiki" / "New.md"
        p["operations"] = [_create_op("wiki/New.md")]
    if phase != "commit":
        _fail(v, p)

    old = dest.read_bytes()
    new = b"X" * len(old)
    ino = dest.stat().st_ino
    real_read = os.read
    saved: list[bool] = []
    orig_read_all = txn._read_fd_all

    def inside(fd):
        def during_read(desc, n):
            data = real_read(desc, n)
            if desc == fd and os.fstat(desc).st_ino == ino and data and not saved:
                if phase == "unlink" or list(dest.parent.glob(".LOG.*.tmp")):
                    dest.write_bytes(new)
                    assert dest.read_bytes() == new and dest.stat().st_ino == ino
                    saved.append(True)
            return data

        with patch.object(os, "read", during_read):
            return orig_read_all(fd)

    with patch.object(txn, "_read_fd_all", inside):
        if phase == "commit":
            with pytest.raises(a.ValidateRuntimeError, match=r"stale_pre_image"):
                a.apply_proposal(v, p)
            assert saved
            assert dest.read_bytes() == new
            assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == old
            assert _load(audit.find_entry(v, "p1"))["status"] == "pending"
        else:
            res = a.recover_proposal("p1", v)
            assert saved
            assert res.status == "rolled_back_with_conflicts"
            assert any(c["path"] == dest.relative_to(v).as_posix() for c in res.conflicts)
            assert dest.exists() and dest.read_bytes() == new
            if phase == "restore":
                assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_prepare_ops_snapshot_detects_inplace_save(tmp_path):
    """R4: prepare_ops snapshot detects a same-length in-place save during its read and refuses mutation."""
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "LOG.md"
    old = dest.read_bytes()
    new = b"Y" * len(old)
    ino = dest.stat().st_ino
    real_read = os.read
    saved: list[bool] = []

    def during_snapshot_read(fd, n):
        data = real_read(fd, n)
        if not saved and data:
            try:
                if os.fstat(fd).st_ino == ino:
                    dest.write_bytes(new)
                    saved.append(True)
            except OSError:
                pass
        return data

    with patch.object(os, "read", during_snapshot_read), pytest.raises(
        a.ValidateRuntimeError, match=r"unstable_read"
    ):
        a.apply_proposal(v, p)

    assert saved
    assert dest.read_bytes() == new
    assert audit.find_entry(v, "p1") is None


def test_partial_fallback_save(tmp_path):
    """B3 minimal mitigation: O_EXCL fallback does not unlink after R4 stability mismatch."""
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "New.md"
    p["operations"] = [_create_op("wiki/New.md")]
    real_link = os.link
    real_fsync = os.fsync

    def no_link(src, dst, *args, **kwargs):
        if Path(dst) == dest:
            raise OSError(errno.ENOTSUP, "no link")
        return real_link(src, dst, *args, **kwargs)

    edits: list[bool] = []

    def save_during_fsync(fd):
        if dest.exists() and os.fstat(fd).st_ino == dest.stat().st_ino:
            dest.write_bytes(b"user save during failed sync")
            edits.append(True)
            raise OSError(errno.EIO, "simulated sync error")
        return real_fsync(fd)

    with (
        patch.object(os, "link", no_link),
        patch.object(os, "fsync", save_during_fsync),
        pytest.raises(a.ValidateRuntimeError),
    ):
        a.apply_proposal(v, p)

    assert edits
    assert dest.read_bytes() == b"user save during failed sync"
    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back_with_conflicts"
    assert dest.read_bytes() == b"user save during failed sync"


def test_persistent_apply_log_sync_failure(tmp_path):
    """B7 minimal mitigation: retry re-fsyncs apply-log.jsonl before dropping evidence."""
    v, k, p = _start(tmp_path)
    log = k / "apply-log.jsonl"
    real_fsync = os.fsync
    hits: list[bool] = []

    def broken(fd):
        if log.exists() and os.fstat(fd).st_ino == log.stat().st_ino:
            hits.append(True)
            raise OSError(errno.EIO, "simulated sync error")
        return real_fsync(fd)

    with patch.object(os, "fsync", broken):
        first = a.apply_proposal(v, p)
        assert first.cleanup_pending is True
        retry = a.recover_proposal("p1", v)
        assert retry.status == "already_applied"
        assert retry.cleanup_pending is True
        assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()
        assert _load(audit.find_entry(v, "p1")).get("cleanup_pending") is True
    assert len(hits) >= 2

    done = a.recover_proposal("p1", v)
    assert done.status == "already_applied"
    assert done.cleanup_pending is False
    assert not (k / "txn" / "p1.a1").exists()


def test_persistent_root_sync_failure(tmp_path):
    """B7 minimal mitigation: retry re-fsyncs vault root before committing."""
    v, k, p = _start(tmp_path)
    real_fsync = os.fsync
    hits: list[bool] = []

    def broken(fd):
        if os.fstat(fd).st_ino == v.stat().st_ino:
            hits.append(True)
            raise OSError(errno.EIO, "simulated sync error")
        return real_fsync(fd)

    with patch.object(os, "fsync", broken):
        with pytest.raises(a.ValidateRuntimeError):
            a.apply_proposal(v, p)
        with pytest.raises(a.ValidateRuntimeError):
            a.apply_proposal(v, p)
    assert len(hits) >= 2
    assert a.apply_proposal(v, p).status == "applied"


def test_inbox_rejection_after_parent_eio(tmp_path):
    """B7 minimal mitigation: reject_inbox re-fsyncs .octopus-kb/ before unlinking inbox item."""
    v, k, p = _start(tmp_path)
    p["operations"][0]["confidence"] = 0.5
    assert a.validate_proposal_file(_write_proposal(v, p), v, apply=True).status == "deferred"
    real_fsync = os.fsync
    hits: list[bool] = []

    def broken(fd):
        if os.fstat(fd).st_ino == k.stat().st_ino:
            hits.append(True)
            raise OSError(errno.EIO, "simulated sync error")
        return real_fsync(fd)

    with patch.object(os, "fsync", broken):
        with pytest.raises(OSError):
            inbox.reject_inbox(v, "p1", "no")
        assert (k / "inbox" / "p1.json").is_file()
        with pytest.raises(OSError):
            inbox.reject_inbox(v, "p1", "no")
        assert (k / "inbox" / "p1.json").is_file()
    assert len(hits) >= 2
    assert inbox.reject_inbox(v, "p1", "no")["status"] == "rejected"
    assert not (k / "inbox" / "p1.json").exists()


def test_missing_snapshot_adapter(tmp_path):
    """Inverted S5: direct ObsidianStore.apply_ops rejects PreparedWrite with missing snapshot."""
    v, k, _ = _start(tmp_path)
    dest = v / "wiki" / "LOG.md"
    dest.write_bytes(b"editor")
    plan = PreparedWrite(content_by_path={"wiki/LOG.md": "stale"})

    with pytest.raises(ValueError, match=r"missing_snapshot:wiki/LOG\.md"):
        store.ObsidianStore(v).apply_ops([], prepared=plan)

    assert dest.read_bytes() == b"editor"
