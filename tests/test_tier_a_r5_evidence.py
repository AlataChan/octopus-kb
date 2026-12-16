"""Tier A round-5 regression tests for F1 (orphan/unlisted evidence), F4 (apply-log fail-closed), F5 (created preflight)."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, txn
from octopus_kb_compound.lineage import record_apply
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed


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


def _eio():
    raise OSError(errno.EIO, "fixture read failure")


@pytest.mark.parametrize("kind", ["apply", "recover", "orphan"])
def test_tree_membership_refuses_unlisted_entry_and_orphan(tmp_path, kind):
    """Inverted F1: unlisted file inside txn tree is never deleted; orphan txn refuses apply and recover."""
    v, k, p = _start(tmp_path)
    tree = k / "txn" / ("p1" if kind == "orphan" else "p1.a1")
    f: Path | None = None
    if kind == "recover":
        f = _fail(v, p)
    elif kind == "apply":
        with patch.object(txn, "record_apply", side_effect=OSError("stop")):
            assert a.apply_proposal(v, p).cleanup_pending
        f = audit.find_entry(v, "p1")
    else:
        (tree / "backup" / "wiki").mkdir(parents=True)
        assert audit.find_entry(v, "p1") is None

    item = tree / "backup" / "wiki" / "unlisted.md"
    item.write_bytes(b"unrelated sync copy")

    if kind == "orphan":
        with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1"):
            a.apply_proposal(v, p)
        with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1"):
            a.recover_proposal("p1", v)
        assert item.read_bytes() == b"unrelated sync copy"
        assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    else:
        assert f is not None
        with pytest.raises(a.ValidateInputError, match=r"unlisted_txn_entry:.*unlisted\.md"):
            a.recover_proposal("p1", v)
        assert item.read_bytes() == b"unrelated sync copy"
        assert (tree / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
        assert _load(f).get("cleanup_pending") is True


def test_unlisted_directory_in_txn_tree_refuses_cleanup(tmp_path):
    """F1: an extra directory that is not an ancestor of any ledger path blocks tree deletion."""
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    extra_dir = k / "txn" / "p1.a1" / "backup" / "wiki" / "extra_dir"
    extra_dir.mkdir(parents=True)

    with pytest.raises(a.ValidateInputError, match=r"unlisted_txn_entry:.*extra_dir"):
        a.recover_proposal("p1", v)

    assert extra_dir.is_dir()
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert _load(f).get("cleanup_pending") is True


def test_orphan_after_audit_missing_from_sync_refuses_and_preserves_backup(tmp_path):
    """Inverted F1: txn/<id>/ without matching audit record blocks apply and recover without deleting backup."""
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    backup = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    old_backup = backup.read_bytes()
    assert old_backup == b"# Log\n"
    f.rename(tmp_path / "unsynced.json")

    open_txn = audit.find_open_transaction(v)
    assert open_txn is not None
    assert open_txn["proposal_id"] == "p1.a1"
    assert open_txn["status"] == "orphan"

    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a1"):
        a.apply_proposal(v, p)
    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a1"):
        a.apply_proposal(v, dict(p, id="p2"))
    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a1"):
        a.recover_proposal("p1", v)

    assert backup.read_bytes() == old_backup
    assert (v / "wiki" / "LOG.md").read_bytes().count(b"hello") == 1


def test_conflict_scan_order_enumerates_before_deleting_anything(tmp_path):
    """Inverted F1/#6: enumeration error during conflict cleanup deletes nothing (not even new/ or non-conflicting backups)."""
    v, k, p = _start(tmp_path)
    p["operations"].append(dict(p["operations"][0], path="wiki/INDEX.md", entry="second"))
    f = _fail(v, p)
    (v / "wiki" / "LOG.md").write_bytes(b"edit")
    tree = k / "txn" / "p1.a1"
    real = txn._walk_tree_scandir

    def read_error(root):
        if root == tree / "backup":
            _eio()
        return real(root)

    with patch.object(txn, "_walk_tree_scandir", read_error):
        result = a.recover_proposal("p1", v)

    assert result.cleanup_pending is True
    assert _load(f).get("cleanup_pending") is True
    assert (tree / "new").exists()
    assert (tree / "backup" / "wiki" / "INDEX.md").read_bytes() == b"# Index\n"
    assert (tree / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"

    done = a.recover_proposal("p1", v)
    assert done.cleanup_pending is False
    assert not (tree / "new").exists()
    assert not (tree / "backup" / "wiki" / "INDEX.md").exists()
    assert (tree / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_applied_log_read_error_fails_closed_without_duplicating_or_deleting(tmp_path):
    """Inverted F4: EIO reading apply-log.jsonl leaves cleanup_pending=True, appends nothing, deletes nothing."""
    v, k, p = _start(tmp_path)
    log = k / "apply-log.jsonl"
    with patch.object(txn, "_delete_validated_tree", side_effect=OSError("cleanup paused")):
        assert a.apply_proposal(v, p).cleanup_pending is True
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1
    backup = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    assert backup.read_bytes() == b"# Log\n"

    real = Path.read_bytes

    def broken(self, *args, **kwargs):
        if self == log:
            _eio()
        return real(self, *args, **kwargs)

    with patch.object(Path, "read_bytes", broken):
        r = a.recover_proposal("p1", v)

    assert r.cleanup_pending is True
    assert _load(audit.find_entry(v, "p1")).get("cleanup_pending") is True
    assert backup.read_bytes() == b"# Log\n"
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1

    # Retry after EIO clears succeeds without duplicating the apply-log line
    done = a.recover_proposal("p1", v)
    assert done.cleanup_pending is False
    assert not (k / "txn" / "p1.a1").exists()
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize(
    "corrupt_bytes",
    [
        b'{"attempt":',
        b'{"attempt":\n',
        b"\xff\xfe\n",
    ],
)
def test_torn_or_undecodable_apply_log_refuses_with_apply_log_torn(tmp_path, corrupt_bytes):
    """Inverted F4: torn/undecodable apply-log refuses with apply_log_torn, keeps cleanup_pending and evidence."""
    v, k, p = _start(tmp_path)
    log = k / "apply-log.jsonl"
    with patch.object(txn, "record_apply", side_effect=OSError("interrupted")):
        assert a.apply_proposal(v, p).cleanup_pending is True
    log.write_bytes(corrupt_bytes)

    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn"):
        a.recover_proposal("p1", v)

    assert log.read_bytes() == corrupt_bytes
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert _load(audit.find_entry(v, "p1")).get("cleanup_pending") is True


def test_record_apply_refuses_missing_trailing_newline(tmp_path):
    """F4: record_apply refuses apply_log_torn rather than concatenating onto a partial line."""
    v, k, _ = _start(tmp_path)
    k.mkdir(parents=True, exist_ok=True)
    log = k / "apply-log.jsonl"
    log.write_bytes(b'{"proposal_id":"p0"')

    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn"):
        record_apply(v, "p1", {"kind": "unledgered"}, "applied", attempt=1)
    assert log.read_bytes() == b'{"proposal_id":"p0"'


def test_created_open_eio_fails_in_preflight_before_any_mutation(tmp_path):
    """Inverted F5: EIO opening a created path stops recovery in preflight before restoring modified files."""
    v, k, p = _start(tmp_path)
    p["operations"].append(_create_op("wiki/New.md"))
    f = _fail(v, p)
    dest = v / "wiki" / "New.md"
    log = v / "wiki" / "LOG.md"
    log_after = log.read_bytes()
    assert b"hello" in log_after

    real = os.open

    def broken(path, *args, **kwargs):
        if Path(path) == dest:
            _eio()
        return real(path, *args, **kwargs)

    with patch.object(os, "open", broken), pytest.raises(a.ValidateRuntimeError):
        a.recover_proposal("p1", v)

    assert _load(f)["status"] == "pending"
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert log.read_bytes() == log_after
    assert dest.exists()

    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert log.read_bytes() == b"# Log\n"
    assert not dest.exists()


def test_late_created_candidate_becomes_conflict_and_is_never_deleted(tmp_path):
    """Inverted F5: a created path absent at preflight but present later is a conflict, never deleted."""
    v, k, p = _start(tmp_path)
    p["operations"].append(_create_op("wiki/New.md"))
    _fail(v, p)
    target = v / "wiki" / "New.md"
    original_new = target.read_bytes()
    parked = v / "wiki" / "parked"
    target.rename(parked)

    real = txn.guarded_replace

    def restore_first(*args, **kwargs):
        r = real(*args, **kwargs)
        assert not target.exists()
        parked.rename(target)
        return r

    with patch.object(txn, "guarded_replace", restore_first):
        result = a.recover_proposal("p1", v)

    assert result.status == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/New.md" for c in result.conflicts)
    assert target.read_bytes() == original_new
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
