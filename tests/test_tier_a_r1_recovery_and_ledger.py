"""Tier A round-1 regression tests for B1–B5:
- B1: control-dir symlinks and atomic decision writes
- B2: restore correctness (skip unchanged, verify used backups, atomic replace, recheck)
- B3: create ownership via recorded (st_dev, st_ino) and safe O_EXCL fallback cleanup
- B4: --force-legacy scope and legacy backup preflight
- B5: case-folded proposal ID collision and structurally invalid audit fail-closed
"""

from __future__ import annotations

import errno
import json
import os
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit
from octopus_kb_compound.adapters.obsidian import store
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _pending_audit_entry, _seed, _write_proposal


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


def _fail(v, p, stop):
    with patch.object(*stop, side_effect=OSError("injected")), pytest.raises(a.ValidateRuntimeError):
        a.apply_proposal(v, p)


# --- B1: control-dir symlinks & atomic decision writes ---


def test_txn_alias_deletes(tmp_path):
    v, k, p = _start(tmp_path)
    outside = tmp_path / "other"
    (outside / "p1").mkdir(parents=True)
    canary = outside / "p1" / "canary"
    canary.write_bytes(b"outside")
    log_before = (v / "wiki" / "LOG.md").read_bytes()
    k.mkdir()
    (k / "txn").symlink_to(outside)

    with pytest.raises(a.ValidateInputError, match=r"control_dir_symlink:\.octopus-kb/txn"):
        a.apply_proposal(v, p)

    assert canary.exists()
    assert canary.read_bytes() == b"outside"
    assert (v / "wiki" / "LOG.md").read_bytes() == log_before
    assert not (k / "audit").exists() or list((k / "audit").glob("*.json")) == []


def test_legacy_parent_alias(tmp_path):
    v, k, p = _start(tmp_path)
    canary = tmp_path / "other" / "p1" / "new" / "file"
    canary.parent.mkdir(parents=True)
    canary.write_bytes(b"outside")
    k.mkdir()
    (k / "staging").symlink_to(tmp_path / "other")
    audit_dir = k / "audit"
    audit_dir.mkdir(parents=True)
    audit_file = audit_dir / "20260418000000-p1.json"
    audit_file.write_text(
        json.dumps(_pending_audit_entry("p1", modified=[], created=[])),
        encoding="utf-8",
    )

    with pytest.raises(a.ValidateInputError, match=r"control_dir_symlink:\.octopus-kb/staging"):
        a.recover_proposal("p1", v, force_legacy=True)

    assert canary.exists()
    assert canary.read_bytes() == b"outside"
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "pending"


def test_legacy_backup_alias(tmp_path):
    v, k, p = _start(tmp_path)
    log_before = (v / "wiki" / "LOG.md").read_bytes()
    parent = k / "staging" / "p1"
    parent.mkdir(parents=True)
    outside_log = tmp_path / "other" / "wiki" / "LOG.md"
    outside_log.parent.mkdir(parents=True)
    outside_log.write_bytes(b"outside")
    (parent / "backup").symlink_to(tmp_path / "other")
    audit_dir = k / "audit"
    audit_dir.mkdir(parents=True)
    audit_file = audit_dir / "20260418000000-p1.json"
    audit_file.write_text(
        json.dumps(_pending_audit_entry("p1", modified=["wiki/LOG.md"], created=[])),
        encoding="utf-8",
    )

    with pytest.raises(
        a.ValidateInputError, match=r"control_dir_symlink:\.octopus-kb/staging/p1/backup"
    ):
        a.recover_proposal("p1", v, force_legacy=True)

    assert (v / "wiki" / "LOG.md").read_bytes() == log_before
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "pending"


def test_decision_leaf(tmp_path):
    v, k, p = _start(tmp_path)
    outside = tmp_path / "other"
    outside.write_bytes(b"user")
    (k / "rejections").mkdir(parents=True)
    leaf = k / "rejections" / "p1.json"
    leaf.symlink_to(outside)
    p["operations"] = []

    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe:\.octopus-kb/rejections/p1\.json"):
        a.validate_proposal_file(_write_proposal(v, p), v)
    assert outside.read_bytes() == b"user"
    assert leaf.is_symlink()


# --- B2: restore correctness ---


def test_before_corrupt_backup(tmp_path):
    # Case 1: interrupted before commit -> target already equals before_sha256 -> skip restore
    v, k, p = _start(tmp_path / "before_commit")
    original = (v / "wiki" / "LOG.md").read_bytes()
    _fail(v, p, (store.ObsidianStore, "apply_ops"))
    (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").write_bytes(b"corrupt")

    res = a.recover_proposal("p1", v)
    assert res.status == "rolled_back"
    assert (v / "wiki" / "LOG.md").read_bytes() == original

    # Case 2: interrupted after commit -> backup WILL be used -> corrupt backup refuses recovery
    v2, k2, p2 = _start(tmp_path / "after_commit")
    _fail(v2, p2, (audit, "mark_applied"))
    after_bytes = (v2 / "wiki" / "LOG.md").read_bytes()
    (k2 / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").write_bytes(b"corrupt")

    refused = a.recover_proposal("p1", v2)
    assert refused.status == "recovery_refused"
    assert (v2 / "wiki" / "LOG.md").read_bytes() == after_bytes
    assert json.loads(audit.find_entry(v2, "p1").read_text(encoding="utf-8"))["status"] == "pending"


def test_hard_link_clobber(tmp_path):
    v, k, p = _start(tmp_path)
    original = (v / "wiki" / "LOG.md").read_bytes()
    _fail(v, p, (audit, "mark_applied"))
    other = tmp_path / "other"
    os.link(v / "wiki" / "LOG.md", other)
    old_other = other.read_bytes()

    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert (v / "wiki" / "LOG.md").read_bytes() == original
    assert other.read_bytes() == old_other


def test_concurrent_recovery_edit(tmp_path):
    from octopus_kb_compound import txn

    v, k, p = _start(tmp_path)
    _fail(v, p, (audit, "mark_applied"))
    target = v / "wiki" / "LOG.md"
    orig = txn._preflight_used_backups

    def concurrent(*args, **kwargs):
        result = orig(*args, **kwargs)
        target.write_bytes(b"edited during recovery")
        return result

    with patch.object(txn, "_preflight_used_backups", concurrent):
        res = a.recover_proposal("p1", v)

    assert res.status == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/LOG.md" for c in res.conflicts)
    assert target.read_bytes() == b"edited during recovery"
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()
    assert json.loads(audit.find_entry(v, "p1").read_text(encoding="utf-8"))["status"] == "rolled_back_with_conflicts"


# --- B3: create ownership ---


def test_raced_create_equal(tmp_path):
    v, k, p = _start(tmp_path)
    rel = "wiki/Fresh.md"
    p["operations"] = [_create_op(rel)]
    real = store.ObsidianStore.apply_ops

    def other(self, ops, *, prepared, staged_dir):
        (v / rel).write_bytes((staged_dir / rel).read_bytes())
        assert not (v / rel).samefile(staged_dir / rel)
        return real(self, ops, prepared=prepared, staged_dir=staged_dir)

    with patch.object(store.ObsidianStore, "apply_ops", other), pytest.raises(a.ValidateRuntimeError):
        a.apply_proposal(v, p)

    assert (v / rel).exists()
    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back_with_conflicts"
    assert any(c["path"] == rel for c in rec.conflicts)
    assert (v / rel).exists()


def test_fallback_cleanup(tmp_path):
    target = tmp_path / "other"

    def fail_fsync(fd):
        target.unlink()
        target.write_bytes(b"other writer")
        raise OSError(errno.EIO, "injected")

    with patch.object(os, "fsync", fail_fsync), pytest.raises(OSError):
        store._exclusive_create_bytes(target, b"created")

    assert target.exists()
    assert target.read_bytes() == b"other writer"


# --- B4: force-legacy scope & backup preflight ---


def test_invalid_hash_force(tmp_path):
    v, k, p = _start(tmp_path)
    _fail(v, p, (audit, "mark_applied"))
    entry = audit.find_entry(v, "p1")
    data = json.loads(entry.read_text(encoding="utf-8"))
    data["file_hashes"]["wiki/LOG.md"]["after_sha256"] = "bad"
    entry.write_text(json.dumps(data), encoding="utf-8")

    target = v / "wiki" / "LOG.md"
    target.write_bytes(b"user edit")

    with pytest.raises(a.ValidateRuntimeError, match="audit_malformed"):
        a.recover_proposal("p1", v, force_legacy=True)

    assert target.read_bytes() == b"user edit"
    assert json.loads(entry.read_text(encoding="utf-8"))["status"] == "pending"


def test_legacy_no_backup(tmp_path):
    v, k, p = _start(tmp_path)
    target = v / "wiki" / "LOG.md"
    target.write_bytes(b"partially applied")
    other = v / "wiki" / "INDEX.md"
    other.write_bytes(b"partially applied index")

    # Provide backup for INDEX.md but NOT for LOG.md to verify all-or-nothing preflight
    backup_idx = k / "staging" / "p1" / "backup" / "wiki" / "INDEX.md"
    backup_idx.parent.mkdir(parents=True)
    backup_idx.write_bytes(b"# Index\n")

    audit_dir = k / "audit"
    audit_dir.mkdir(parents=True)
    audit_file = audit_dir / "20260418000000-p1.json"
    audit_file.write_text(
        json.dumps(_pending_audit_entry("p1", modified=["wiki/INDEX.md", "wiki/LOG.md"], created=[])),
        encoding="utf-8",
    )

    res = a.recover_proposal("p1", v, force_legacy=True)
    assert res.status == "recovery_refused"
    assert target.read_bytes() == b"partially applied"
    assert other.read_bytes() == b"partially applied index"
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "pending"


# --- B5: ID casefold collision & structurally invalid audit ---


def test_casefold_id_collision(tmp_path):
    v, k, p = _start(tmp_path)
    _fail(v, p, (audit, "mark_applied"))
    backup = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    before = backup.read_bytes()

    p["id"] = "P1"
    with pytest.raises(a.ValidateInputError, match="vault_has_open_transaction:p1"):
        a.apply_proposal(v, p)

    assert backup.read_bytes() == before
    assert a.recover_proposal("p1", v).status == "rolled_back"

    # Once p1 is closed, case-folded ID collision is still rejected before staging
    with pytest.raises(a.ValidateInputError, match="proposal_id_casefold_collision"):
        a.apply_proposal(v, p)


def test_malformed_structured_audit(tmp_path):
    v, k, p = _start(tmp_path)
    _fail(v, p, (audit, "mark_applied"))
    entry = audit.find_entry(v, "p1")
    entry.write_text("{}", encoding="utf-8")

    with pytest.raises(a.ValidateRuntimeError, match="audit_malformed"):
        a.recover_proposal("p1", v)

    before = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    old = before.read_bytes()
    with pytest.raises(a.ValidateRuntimeError, match="audit_malformed"):
        a.apply_proposal(v, p)

    assert before.read_bytes() == old
