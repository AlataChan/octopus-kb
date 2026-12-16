"""Tier A round-1 regression tests for S1–S4:
- S1: propose_from_part publishes part file as a new inode (temp + os.replace)
- S2: A5 rejects duplicate YAML mapping keys and compares body on unnormalized bytes (CRLF preserved)
- S3: reject_inbox acquires the vault lock; inbox filename stem must match record id (case-folded)
- S4: mcp/pyproject.toml pins mcp>=1,<2
"""

from __future__ import annotations

import concurrent.futures
import fcntl
import json
import os
import threading
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
import octopus_kb_compound.inbox as inbox
from octopus_kb_compound import audit
from octopus_kb_compound.propose import propose_from_part
from tests.test_apply import _append_log_proposal, _seed, _write_proposal


REPO_ROOT = Path(__file__).resolve().parents[1]


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


# --- S1: A4 part file hard-link safety ---


def test_part_hardlink(tmp_path):
    v, k, _ = _start(tmp_path)
    part_dir = k / "part-propose"
    part_dir.mkdir(parents=True)
    outside = tmp_path / "other"
    outside.write_bytes(b"outside")
    part_file = part_dir / ("a" * 64 + ".md")
    os.link(outside, part_file)

    with patch("octopus_kb_compound.propose.propose_from_raw", return_value=None):
        propose_from_part({"part_digest": "a" * 64, "body": "changed"}, v)

    assert outside.read_bytes() == b"outside"
    assert part_file.read_bytes() == b"changed"
    assert not os.path.samefile(outside, part_file)


# --- S2: A5 duplicate mapping keys and unnormalized CRLF body ---


def test_add_alias_loss(tmp_path):
    v, k, p = _start(tmp_path)
    dup = v / "wiki" / "LOG.md"
    raw_dup = b"---\ntitle: First\ntitle: Last\n---\nline1\r\nline2\r\n"
    dup.write_bytes(raw_dup)
    p["operations"] = [
        {
            "op": "add_alias",
            "target_page": "wiki/LOG.md",
            "alias": "alt",
            "confidence": 1,
            "rationale": "test",
        }
    ]
    res = a.validate_proposal_file(_write_proposal(v, p), v, apply=True)
    assert res.status == "deferred"
    assert res.message == "frontmatter_not_round_trippable"
    assert dup.read_bytes() == raw_dup

    # Unique keys with CRLF body: CRLF must survive intact (never silently converted to LF)
    crlf_page = v / "wiki" / "crlf.md"
    crlf_page.write_bytes(
        b"---\ntitle: Only\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\nsummary: s\n---\n"
        b"line1\r\nline2\r\n"
    )
    p2 = _append_log_proposal("p-crlf")
    p2["operations"] = [
        {
            "op": "add_alias",
            "target_page": "wiki/crlf.md",
            "alias": "alt-crlf",
            "confidence": 1,
            "rationale": "test",
        }
    ]
    res2 = a.validate_proposal_file(_write_proposal(v, p2), v, apply=True)
    assert res2.status == "applied"
    assert crlf_page.read_bytes().endswith(b"---\nline1\r\nline2\r\n")


# --- S3: inbox reject lock and filename/id identity ---


def test_unlocked_reject(tmp_path):
    # 1. reject_inbox acquires real OS flock on apply.lock
    v0, k0, p0 = _start(tmp_path / "lock_check")
    p0["operations"][0]["confidence"] = 0.5
    assert a.validate_proposal_file(_write_proposal(v0, p0), v0, apply=True).status == "deferred"
    real_write_rej = inbox._write_rejection
    lock_held = {"blocked": False}

    def check_lock(*args, **kwargs):
        lock_file = k0 / "locks" / "apply.lock"
        assert lock_file.exists()
        fd = os.open(lock_file, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_held["blocked"] = True
        finally:
            os.close(fd)
        return real_write_rej(*args, **kwargs)

    with patch.object(inbox, "_write_rejection", check_lock):
        assert inbox.reject_inbox(v0, "p1", "no")["status"] == "rejected"
    assert lock_held["blocked"] is True

    # 2. Same-thread reentrant reject_inbox during accept_inbox is refused (never both applied & rejected)
    v1, k1, p1 = _start(tmp_path / "same_thread")
    p1["operations"][0]["confidence"] = 0.5
    assert a.validate_proposal_file(_write_proposal(v1, p1), v1, apply=True).status == "deferred"
    real_apply = inbox._apply_locked

    def nested_reject(*args, **kwargs):
        with pytest.raises(a.ValidateRuntimeError, match="vault_lock"):
            inbox.reject_inbox(v1, "p1", "no")
        return real_apply(*args, **kwargs)

    with patch.object(inbox, "_apply_locked", nested_reject):
        assert inbox.accept_inbox(v1, "p1").status == "applied"
    assert not (k1 / "rejections" / "p1.json").exists()
    assert audit.find_entry(v1, "p1") is not None

    # 3. Cross-thread reject_inbox waits for accept_inbox lock, then sees item already consumed
    v2, k2, p2 = _start(tmp_path / "cross_thread")
    p2["operations"][0]["confidence"] = 0.5
    assert a.validate_proposal_file(_write_proposal(v2, p2), v2, apply=True).status == "deferred"
    entered = threading.Event()
    release = threading.Event()

    def slow_apply(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return real_apply(*args, **kwargs)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        with patch.object(inbox, "_apply_locked", slow_apply):
            acc_fut = pool.submit(inbox.accept_inbox, v2, "p1")
            assert entered.wait(timeout=5)
            rej_fut = pool.submit(inbox.reject_inbox, v2, "p1", "no")
            # Reject thread must still be blocked on flock while accept holds it
            done, _ = concurrent.futures.wait([rej_fut], timeout=0.1)
            assert not done
            release.set()
            assert acc_fut.result(timeout=5).status == "applied"
            with pytest.raises(a.ValidateInputError, match="does not exist"):
                rej_fut.result(timeout=5)

    assert not (k2 / "rejections" / "p1.json").exists()
    assert audit.find_entry(v2, "p1") is not None


def test_mismatched_id(tmp_path):
    v, k, p = _start(tmp_path)
    (k / "inbox").mkdir(parents=True)
    (k / "inbox" / "shown.json").write_text(json.dumps(p), encoding="utf-8")

    with pytest.raises(a.ValidateInputError, match="inbox_id_mismatch"):
        inbox.accept_inbox(v, "shown")
    with pytest.raises(a.ValidateInputError, match="inbox_id_mismatch"):
        inbox.reject_inbox(v, "shown", "no")
    with pytest.raises(a.ValidateInputError, match="inbox_id_mismatch"):
        inbox.review_inbox(v, "shown")

    assert audit.find_entry(v, "p1") is None
    assert audit.find_entry(v, "shown") is None


# --- S4: MCP dependency upper bound ---


def test_mcp_pyproject_pins_mcp_v1():
    data = tomllib.loads((REPO_ROOT / "mcp" / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert "mcp>=1,<2" in deps, deps
