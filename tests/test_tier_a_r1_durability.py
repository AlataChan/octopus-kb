"""Tier A round-1 regression tests for B12:
- Required fsync EIO fails closed (aborts before commit or leaves pending after commit, never removes backups)
- EINVAL/ENOTSUP/EOPNOTSUPP on directory fsync remain tolerated
- Creating audit/txn directories fsyncs their parent directory (.octopus-kb)
- Recovery fsyncs restored files and target directories before removing backups
- Non-hardlink audit publication writes full temp file, fsyncs, checks absent, and renames atomically
"""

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
from tests.test_apply import _append_log_proposal, _seed


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


def test_fsync_errors(tmp_path):
    # 1. Pre-commit dir fsync EIO aborts BEFORE commit; target untouched
    v1, k1, p1 = _start(tmp_path / "pre_eio")
    log_before = (v1 / "wiki" / "LOG.md").read_bytes()
    real_fsync = os.fsync
    errors: list[int] = []

    def broken_dir_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            errors.append(fd)
            raise OSError(errno.EIO, "injected")
        real_fsync(fd)

    with patch.object(os, "fsync", broken_dir_fsync), pytest.raises(a.ValidateRuntimeError):
        a.apply_proposal(v1, p1)

    assert errors
    assert (v1 / "wiki" / "LOG.md").read_bytes() == log_before

    # 2. Post-commit target dir fsync EIO leaves pending and preserves backup
    v2, k2, p2 = _start(tmp_path / "post_eio")
    log_before2 = (v2 / "wiki" / "LOG.md").read_bytes()
    wiki_resolved = (v2 / "wiki").resolve().as_posix()
    real_open = os.open
    fd_paths: dict[int, str] = {}

    def tracked_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        try:
            fd_paths[fd] = Path(path).resolve().as_posix()
        except OSError:
            pass
        return fd

    def fail_wiki_dir_fsync(fd):
        if fd_paths.get(fd) == wiki_resolved and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "injected wiki dir eio")
        real_fsync(fd)

    with (
        patch.object(os, "open", side_effect=tracked_open),
        patch.object(os, "fsync", side_effect=fail_wiki_dir_fsync),
        pytest.raises(a.ValidateRuntimeError),
    ):
        a.apply_proposal(v2, p2)

    entry_path = audit.find_entry(v2, "p1")
    assert entry_path is not None
    assert json.loads(entry_path.read_text(encoding="utf-8"))["status"] == "pending"
    assert (k2 / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()

    # 3. Recovery dir fsync EIO keeps backup intact and leaves audit pending
    fd_paths.clear()
    with (
        patch.object(os, "open", side_effect=tracked_open),
        patch.object(os, "fsync", side_effect=fail_wiki_dir_fsync),
        pytest.raises(a.ValidateRuntimeError),
    ):
        a.recover_proposal("p1", v2)

    assert (k2 / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()
    assert json.loads(entry_path.read_text(encoding="utf-8"))["status"] == "pending"

    # Once I/O recovers, recovery succeeds and restores original bytes
    assert a.recover_proposal("p1", v2).status == "rolled_back"
    assert (v2 / "wiki" / "LOG.md").read_bytes() == log_before2

    # 4. EINVAL/ENOTSUP on directory fsync remain tolerated
    v3, _, p3 = _start(tmp_path / "einval")

    def einval_dir_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not supported")
        real_fsync(fd)

    with patch.object(os, "fsync", einval_dir_fsync):
        assert a.apply_proposal(v3, p3).status == "applied"

    # 5. Creating txn/ and audit/ fsyncs parent .octopus-kb directory too
    v4, k4, p4 = _start(tmp_path / "parent_sync")
    synced_paths: list[str] = []
    fd_map: dict[int, str] = {}

    def record_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        try:
            fd_map[fd] = Path(path).resolve().as_posix()
        except OSError:
            pass
        return fd

    def record_fsync(fd):
        if fd in fd_map:
            synced_paths.append(fd_map[fd])
        real_fsync(fd)

    with (
        patch.object(os, "open", side_effect=record_open),
        patch.object(os, "fsync", side_effect=record_fsync),
    ):
        assert a.apply_proposal(v4, p4).status == "applied"

    assert k4.resolve().as_posix() in synced_paths


def test_fallback_partial_audit(tmp_path):
    v, k, p = _start(tmp_path)
    target = k / "audit" / "p1.a1.json"
    orig_fdopen = os.fdopen
    observed: list[bytes] = []

    def inspect(fd, *args, **kwargs):
        if target.exists():
            observed.append(target.read_bytes())
        return orig_fdopen(fd, *args, **kwargs)

    with (
        patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "disabled")),
        patch.object(os, "fdopen", inspect),
    ):
        written = audit.write_pending(
            v,
            "p1",
            dict(created=[], modified=[], staging_path=".octopus-kb/txn/p1", file_hashes={}),
            p["source"],
        )

    assert written == target
    assert b"" not in observed
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["proposal_id"] == "p1"
    assert data["status"] == "pending"
    assert data["attempt"] == 1

    # Fallback refuses if final target already exists, leaving it intact
    existing_bytes = target.read_bytes()
    with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "disabled")):
        with pytest.raises(ValueError, match="audit entry already exists"):
            audit._exclusive_write_json(target, {"proposal_id": "p1"}, proposal_id="p1", attempt=1)
    assert target.read_bytes() == existing_bytes
