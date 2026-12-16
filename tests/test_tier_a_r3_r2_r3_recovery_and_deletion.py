"""Tier A round-3 regression tests for R2 (conservative recovery) and R3 (single deletion validator, S2, S4)."""

from __future__ import annotations

import errno
import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, resolver, txn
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


def _conflict_fixture(tmp_path: Path, *, legacy: bool = False):
    v, k, p = _start(tmp_path)
    if legacy:
        p["operations"].append(dict(p["operations"][0], path="wiki/INDEX.md", entry="second"))
    f = _fail(v, p)
    tree = k / "txn" / "p1.a1"
    if legacy:
        old = k / "staging" / "p1"
        old.parent.mkdir(parents=True, exist_ok=True)
        tree.rename(old)
        tree = old
        data = _load(f)
        data["staging_path"] = ".octopus-kb/staging/p1"
        f.unlink()
        f = k / "audit" / "20260418000000-p1.json"
        f.write_text(json.dumps(data), encoding="utf-8")
    (v / "wiki" / "LOG.md").write_bytes(b"editor")
    with patch.object(txn, "_cleanup_rollback_txn_dir", side_effect=OSError("pause cleanup")):
        r = a.recover_proposal("p1", v)
    assert r.status == "rolled_back_with_conflicts" and r.cleanup_pending
    return v, k, p, f, tree


def test_staging_retry_skips_link_check(tmp_path):
    """Inverted B1: resuming legacy conflict cleanup validates links and never unlinks symlink targets."""
    v, k, p, f, tree = _conflict_fixture(tmp_path, legacy=True)
    other = v / "fixture"
    other.mkdir()
    (other / "INDEX.md").write_text("keep", encoding="utf-8")
    (tree / "backup" / "wiki").rename(tree / "backup" / "original")
    (tree / "backup" / "wiki").symlink_to(other)

    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe|control_dir_symlink"):
        a.recover_proposal("p1", v)

    assert (other / "INDEX.md").read_text(encoding="utf-8") == "keep"
    assert _load(f).get("cleanup_pending") is True


def test_terminal_path_validation(tmp_path):
    """Inverted B1: resuming terminal cleanup validates ledger paths before any deletion."""
    v, k, p, f, tree = _conflict_fixture(tmp_path)
    other = tree / "metadata.txt"
    other.write_text("keep", encoding="utf-8")
    j = _load(f)
    extra = "../metadata.txt"
    j["modified"].append(extra)
    j["file_hashes"][extra] = dict(j["file_hashes"]["wiki/LOG.md"])
    f.write_text(json.dumps(j), encoding="utf-8")

    with pytest.raises(a.ValidateInputError, match=r"invalid_ledger_path"):
        a.recover_proposal("p1", v)

    assert other.read_text(encoding="utf-8") == "keep"
    assert (tree / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert _load(f).get("cleanup_pending") is True


def test_conflict_scan_eio_deletes_retained_backup(tmp_path):
    """Inverted B4: scandir EIO during conflict cleanup keeps retained backup and cleanup_pending=True."""
    v, k, p, f, tree = _conflict_fixture(tmp_path)
    backup = tree / "backup" / "wiki" / "LOG.md"
    assert backup.read_bytes() == b"# Log\n"

    real_scandir = os.scandir
    hit: list[bool] = []

    def fail_backup_scan(path="."):
        if not isinstance(path, int) and Path(path).resolve() == backup.parent.resolve():
            hit.append(True)
            raise OSError(errno.EIO, "simulated scandir error")
        return real_scandir(path)

    # First check_control_tree runs under lock; inject EIO only during cleanup walk
    real_cleanup = txn._cleanup_rollback_txn_dir

    def wrapped_cleanup(*args, **kwargs):
        with patch.object(os, "scandir", fail_backup_scan):
            return real_cleanup(*args, **kwargs)

    with patch.object(txn, "_cleanup_rollback_txn_dir", wrapped_cleanup):
        r = a.recover_proposal("p1", v)

    assert hit
    assert r.status == "rolled_back_with_conflicts"
    assert r.cleanup_pending is True
    assert r.conflicts
    assert backup.read_bytes() == b"# Log\n"
    assert _load(f).get("cleanup_pending") is True


@pytest.mark.parametrize("bad_conflicts", [None, [], [{"path": "wiki/LOG.md"}]])
def test_conflict_missing_list(tmp_path, bad_conflicts):
    """Inverted B4: rolled_back_with_conflicts without a valid non-empty conflicts list never deletes backups."""
    v, k, p, f, tree = _conflict_fixture(tmp_path)
    backup = tree / "backup" / "wiki" / "LOG.md"
    assert backup.read_bytes() == b"# Log\n"
    j = _load(f)
    if bad_conflicts is None:
        del j["conflicts"]
    else:
        j["conflicts"] = bad_conflicts
    f.write_text(json.dumps(j), encoding="utf-8")

    with pytest.raises(a.ValidateRuntimeError, match=r"audit_malformed"):
        a.recover_proposal("p1", v)

    assert backup.read_bytes() == b"# Log\n"
    assert _load(f).get("cleanup_pending") is True


def test_preflight_open_eio(tmp_path):
    """Inverted B6: OSError reading a destination during preflight propagates before ANY mutation."""
    v, k, p = _start(tmp_path)
    p["operations"].append(dict(p["operations"][0], path="wiki/INDEX.md", entry="second"))
    f = _fail(v, p)
    second = v / "wiki" / "LOG.md"
    first = v / "wiki" / "INDEX.md"
    first_after = first.read_bytes()
    second_after = second.read_bytes()
    (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").write_bytes(b"corrupt")

    real_open = os.open
    hit: list[bool] = []

    def broken(path, *args, **kwargs):
        if Path(path) == second and not hit:
            hit.append(True)
            raise OSError(errno.EIO, "simulated open error")
        return real_open(path, *args, **kwargs)

    with patch.object(os, "open", broken), pytest.raises(a.ValidateRuntimeError):
        a.recover_proposal("p1", v)

    assert hit
    assert _load(f)["status"] == "pending"
    assert first.read_bytes() == first_after
    assert second.read_bytes() == second_after


def test_changed_to_after_during_preflight(tmp_path):
    """Inverted B6: restore plan is fixed in preflight; post-preflight changes become conflicts, not recovery_refused."""
    v, k, p = _start(tmp_path)
    p["operations"].append(dict(p["operations"][0], path="wiki/INDEX.md", entry="second"))
    f = _fail(v, p)
    second = v / "wiki" / "LOG.md"
    first = v / "wiki" / "INDEX.md"
    second_after = second.read_bytes()
    second.write_bytes(b"editor")
    (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").write_bytes(b"corrupt")

    real = txn._preflight_used_backups

    def change(*args, **kwargs):
        result = real(*args, **kwargs)
        second.write_bytes(second_after)
        return result

    with patch.object(txn, "_preflight_used_backups", change):
        r = a.recover_proposal("p1", v)

    assert r.status == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/LOG.md" for c in r.conflicts)
    assert _load(f)["status"] == "rolled_back_with_conflicts"
    assert first.read_bytes() == b"# Index\n"
    assert second.read_bytes() == second_after
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"corrupt"


def test_cooperating_cleanup_during_prelock_scan(tmp_path):
    """Inverted S2: pre-lock check only guards apply.lock; missing dir during unlocked walk restarts once."""
    v, k, p = _start(tmp_path)
    _fail(v, p)

    # Part 1: cooperating thread completes recovery while apply_proposal enters lock -> succeeds cleanly
    orig_flock = txn.fcntl.flock
    other_done: list[str] = []

    def recover_before_flock(fd, op):
        if op == txn.fcntl.LOCK_EX and threading.current_thread() is threading.main_thread() and not other_done:
            worker = threading.Thread(
                target=lambda: other_done.append(a.recover_proposal("p1", v).status)
            )
            worker.start()
            worker.join(5)
        return orig_flock(fd, op)

    with patch.object(txn.fcntl, "flock", recover_before_flock):
        res = a.apply_proposal(v, dict(p, id="p2"))
    assert other_done == ["rolled_back"]
    assert res.status == "applied"

    # Part 2: unlocked check_control_tree restarts once if a cooperating cleanup removes txn/<id> mid-walk
    v2, k2, p_b = _start(tmp_path / "walk")
    _fail(v2, p_b)
    orig_scandir = os.scandir
    walk_done: list[str] = []

    def vanish_during_walk(path="."):
        if (
            not isinstance(path, int)
            and Path(path) == k2 / "txn" / "p1.a1"
            and threading.current_thread() is threading.main_thread()
            and not walk_done
        ):
            worker = threading.Thread(
                target=lambda: walk_done.append(a.recover_proposal("p1", v2).status)
            )
            worker.start()
            worker.join(5)
        return orig_scandir(path)

    with patch.object(os, "scandir", vanish_during_walk):
        resolver.check_control_tree(v2)
    assert walk_done == ["rolled_back"]


@pytest.mark.parametrize("do_apply", [True, False])
def test_inbox_invalid_id_before_guard(tmp_path, do_apply):
    """Inverted S4: check_control_tree runs under lock before invalid-ID rejection sink writes."""
    v, k, _ = _start(tmp_path)
    (k / "txn").mkdir(parents=True)
    (k / "txn" / "test").symlink_to(v / "wiki")
    bad = v / "bad.json"
    bad.write_text("[]", encoding="utf-8")

    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe:\.octopus-kb/txn/test"):
        a.validate_proposal_file(bad, v, apply=do_apply)

    assert not (k / "rejections").exists() or list((k / "rejections").glob("invalid-*.json")) == []


def test_assert_deletable_enforces_containment_links_and_ledger(tmp_path):
    """R3 unit test: assert_deletable checks containment, symlinks, hard links, and ledger membership."""
    v, k, _ = _start(tmp_path)
    txn_dir = k / "txn" / "p1"
    bfile = txn_dir / "backup" / "wiki" / "LOG.md"
    bfile.parent.mkdir(parents=True)
    bfile.write_bytes(b"# Log\n")

    # Valid backup file in ledger passes
    txn.assert_deletable(v, bfile, txn_dir, ledger_modified=["wiki/LOG.md"])

    # Backup file NOT in ledger is refused
    with pytest.raises(a.ValidateInputError, match=r"invalid_ledger_path"):
        txn.assert_deletable(v, bfile, txn_dir, ledger_modified=["wiki/INDEX.md"])

    # Path escaping txn_dir is refused
    sibling = txn_dir / "metadata.txt"
    sibling.write_text("keep", encoding="utf-8")
    with pytest.raises(a.ValidateInputError, match=r"invalid_ledger_path|control_tree_unsafe"):
        txn.assert_deletable(v, sibling, txn_dir, ledger_modified=["wiki/LOG.md"])

    # Hard-linked file inside txn_dir is refused
    ext = tmp_path / "ext"
    ext.write_bytes(b"outside")
    hl = txn_dir / "backup" / "wiki" / "INDEX.md"
    os.link(ext, hl)
    with pytest.raises(a.ValidateInputError, match=r"hardlink"):
        txn.assert_deletable(v, hl, txn_dir, ledger_modified=["wiki/LOG.md", "wiki/INDEX.md"])
    with pytest.raises(a.ValidateInputError, match=r"hardlink"):
        txn.assert_deletable(v, txn_dir, txn_dir)

    # Legacy staging/<id> itself is never deletable (only backup/ and new/)
    legacy_dir = k / "staging" / "p1"
    (legacy_dir / "backup").mkdir(parents=True)
    with pytest.raises(a.ValidateInputError, match=r"invalid_staging_path|control_tree_unsafe"):
        txn.assert_deletable(v, legacy_dir, legacy_dir, is_legacy_dir=True)
    txn.assert_deletable(v, legacy_dir / "backup", legacy_dir, is_legacy_dir=True)
