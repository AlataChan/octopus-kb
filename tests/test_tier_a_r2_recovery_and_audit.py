"""Tier A round-2 regression tests for M4 (per-path recovery & durability) and M5 (fail-closed audit)."""

from __future__ import annotations

import errno
import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


def _fail(v, p, stop=(audit, "mark_applied")):
    with patch.object(*stop, side_effect=OSError("injected")), pytest.raises(a.ValidateRuntimeError):
        a.apply_proposal(v, p)
    return audit.find_entry(v, p["id"])


def _state(f: Path) -> str:
    return json.loads(f.read_text(encoding="utf-8"))["status"]


# --- M4: Per-path recovery, durable progress, cleanup separation, root sync ---


def test_partial_commit(tmp_path):
    v, k, p = _start(tmp_path)
    first = v / "wiki" / "LOG.md"
    second = v / "wiki" / "INDEX.md"
    p["operations"].append(dict(p["operations"][0], path="wiki/INDEX.md", entry="second"))
    before_first = first.read_bytes()
    before_second = second.read_bytes()
    real_replace = os.replace

    def save_second_after_first(src, dst, *args, **kwargs):
        res = real_replace(src, dst, *args, **kwargs)
        if Path(dst) == first:
            second.write_bytes(b"user save")
        return res

    with patch.object(os, "replace", save_second_after_first), pytest.raises(
        a.ValidateRuntimeError, match="stale_pre_image"
    ):
        a.apply_proposal(v, p)

    assert first.read_bytes() != before_first
    assert second.read_bytes() == b"user save"

    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back_with_conflicts"
    assert first.read_bytes() == before_first
    assert second.read_bytes() == b"user save"
    assert any(c["path"] == "wiki/INDEX.md" for c in rec.conflicts)
    assert not any(c["path"] == "wiki/LOG.md" for c in rec.conflicts)

    entry = json.loads(audit.find_entry(v, "p1").read_text(encoding="utf-8"))
    assert entry["status"] == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/INDEX.md" for c in entry["conflicts"])
    # Backup for conflicting path is kept for the user; non-conflicting backup removed
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "INDEX.md").read_bytes() == before_second
    assert not (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").exists()


def test_create_before_inode_record(tmp_path):
    v, k, p = _start(tmp_path)
    before_log = (v / "wiki" / "LOG.md").read_bytes()
    p["operations"].append(_create_op("wiki/New.md"))
    f = _fail(v, p, (audit, "record_created_inode"))
    assert not json.loads(f.read_text(encoding="utf-8"))["created_inodes"]

    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back_with_conflicts"
    # Known committed modification IS restored, while ambiguous create is NEVER deleted
    assert (v / "wiki" / "LOG.md").read_bytes() == before_log
    assert (v / "wiki" / "New.md").exists()
    assert any(c["path"] == "wiki/New.md" for c in rec.conflicts)
    entry = json.loads(f.read_text(encoding="utf-8"))
    assert entry["status"] == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/New.md" for c in entry["conflicts"])


def test_replacement_before_recovery_preserved_with_conflict(tmp_path):
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "New.md"
    p["operations"] = [_create_op("wiki/New.md")]
    _fail(v, p)
    old_ino = dest.stat().st_ino
    tmp = dest.with_name("editor.tmp")
    tmp.write_bytes(dest.read_bytes())
    os.replace(tmp, dest)
    assert dest.stat().st_ino != old_ino

    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back_with_conflicts"
    assert dest.exists()
    assert any(c["path"] == "wiki/New.md" for c in rec.conflicts)


def test_retry_after_directory_eio(tmp_path):
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    wiki_ino = (v / "wiki").stat().st_ino
    real_fsync = os.fsync
    called: list[int] = []

    def broken_wiki_fsync(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and st.st_ino == wiki_ino:
            called.append(fd)
            raise OSError(errno.EIO, "persistent EIO")
        return real_fsync(fd)

    with patch.object(os, "fsync", broken_wiki_fsync):
        with pytest.raises(a.ValidateRuntimeError):
            a.recover_proposal("p1", v)
        assert _state(f) == "pending"
        assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()

        # Retrying while EIO persists MUST still attempt wiki/ fsync and fail closed
        with pytest.raises(a.ValidateRuntimeError):
            a.recover_proposal("p1", v)
        assert _state(f) == "pending"
        assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()
        assert len(called) >= 2

    # Once I/O recovers, recovery completes and removes backups
    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert not (k / "txn" / "p1.a1").exists()


def test_root_sync(tmp_path):
    v, k, p = _start(tmp_path)
    orig_fsync = os.fsync
    seen_dirs: list[int] = []

    def trace(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            seen_dirs.append(info.st_ino)
        return orig_fsync(fd)

    with patch.object(os, "fsync", trace):
        assert a.apply_proposal(v, p).status == "applied"

    assert k.stat().st_ino in seen_dirs
    assert v.stat().st_ino in seen_dirs


@pytest.mark.parametrize("rollback", [False, True])
def test_final_audit_sync_error(tmp_path, rollback):
    v, k, p = _start(tmp_path)
    if rollback:
        _fail(v, p)
    real_fsync_dir = audit.fsync_dir
    final = "rolled_back" if rollback else "applied"
    f = k / "audit" / "p1.a1.json"

    def broken(path):
        if f.exists() and _state(f) == final:
            raise OSError(errno.EIO, "terminal audit directory")
        real_fsync_dir(path)

    with patch.object(audit, "fsync_dir", broken):
        with pytest.raises(a.ValidateRuntimeError):
            if rollback:
                a.recover_proposal("p1", v)
            else:
                a.apply_proposal(v, p)
        # While terminal audit dir EIO persists, retry must NOT report a terminal status
        with pytest.raises(a.ValidateRuntimeError):
            a.recover_proposal("p1", v)

    # Backup evidence preserved until reconciliation succeeds
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()

    # Once audit dir fsync works again, retry reconciles cleanup and clears cleanup_pending
    res = a.recover_proposal("p1", v)
    if rollback:
        assert res.status == "already_rolled_back"
        assert a.recover_proposal("p1", v).status == "already_rolled_back"
    else:
        assert res.status == "already_applied"
    assert not (k / "txn" / "p1.a1").exists()
    data = json.loads(f.read_text(encoding="utf-8"))
    assert not data.get("cleanup_pending")


def test_post_commit_cleanup_sync_failure(tmp_path):
    v, k, p = _start(tmp_path)
    real_fsync = os.fsync

    def fail_txn_cleanup_sync(fd):
        st = os.fstat(fd)
        if (
            stat.S_ISDIR(st.st_mode)
            and (k / "txn").is_dir()
            and st.st_ino == (k / "txn").stat().st_ino
            and not (k / "txn" / "p1.a1").exists()
        ):
            raise OSError(errno.EIO, "cleanup failure")
        return real_fsync(fd)

    with patch.object(os, "fsync", fail_txn_cleanup_sync):
        res = a.apply_proposal(v, p)

    # Transition already succeeded: report applied with cleanup_pending=True (do NOT raise!)
    assert res.status == "applied"
    assert res.cleanup_pending is True
    f = audit.find_entry(v, "p1")
    assert _state(f) == "applied"
    assert json.loads(f.read_text(encoding="utf-8")).get("cleanup_pending") is True

    # Next run finishes cleanup and clears cleanup_pending
    done = a.recover_proposal("p1", v)
    assert done.status == "already_applied"
    assert done.cleanup_pending is False
    assert not json.loads(f.read_text(encoding="utf-8")).get("cleanup_pending")


# --- M5: Audit discovery fails closed ---


def test_glob_read_error(tmp_path):
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    backup = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    old_backup = backup.read_bytes()
    real_scandir = os.scandir
    errors: list[bool] = []

    def broken_scandir(path="."):
        if not isinstance(path, int) and Path(path).resolve() == f.parent.resolve():
            errors.append(True)
            raise OSError(errno.EIO, "transient directory failure")
        return real_scandir(path)

    # Direct find_entry propagates OSError
    with patch.object(os, "scandir", broken_scandir), pytest.raises(OSError):
        audit.find_entry(v, "p1")
    assert errors

    # apply_proposal fails closed before touching txn/p1/backup
    errors.clear()
    with patch.object(os, "scandir", broken_scandir), pytest.raises(a.ValidateRuntimeError):
        a.apply_proposal(v, p)
    assert errors
    assert _state(f) == "pending"
    assert backup.read_bytes() == old_backup


def test_uppercase_suffix(tmp_path):
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    upper = f.with_suffix(".JSON")
    f.rename(upper)
    before_backup = (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes()

    found = audit.find_entry(v, "p1")
    assert found is not None
    assert found.name.casefold() == "p1.a1.json"

    with pytest.raises(a.ValidateInputError, match="vault_has_open_transaction:p1"):
        a.apply_proposal(v, p)
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == before_backup


def test_missing_modified(tmp_path):
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    data = json.loads(f.read_text(encoding="utf-8"))
    del data["modified"]
    f.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(a.ValidateRuntimeError, match="audit_malformed"):
        a.recover_proposal("p1", v)
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()


def test_pending_skipped_by_newer_record(tmp_path):
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    d = json.loads(f.read_text(encoding="utf-8"))
    d.update(attempt=2, status="rolled_back")
    (k / "audit" / "p1.a2.json").write_text(json.dumps(d), encoding="utf-8")

    # Older pending attempt must NOT be hidden by newer rolled_back record
    assert audit.find_entry(v, "p1") == f
    with pytest.raises(a.ValidateInputError, match="vault_has_open_transaction:p1"):
        a.apply_proposal(v, p)
    assert _state(f) == "pending"
    assert (v / "wiki" / "LOG.md").read_bytes().count(b"hello") == 1
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()

    # Inconsistent history: pending + applied refuses with audit_history_conflict
    d_applied = dict(d, status="applied")
    (k / "audit" / "p1.a2.json").write_text(json.dumps(d_applied), encoding="utf-8")
    with pytest.raises(a.ValidateRuntimeError, match="audit_history_conflict"):
        audit.find_entry(v, "p1")

    # Inconsistent history: two pending attempts refuses with audit_history_conflict
    d_pending2 = dict(d, status="pending")
    (k / "audit" / "p1.a2.json").write_text(json.dumps(d_pending2), encoding="utf-8")
    with pytest.raises(a.ValidateRuntimeError, match="audit_history_conflict"):
        audit.find_entry(v, "p1")
