"""v0.6.2 V1 regression tests: attempt-scoped transaction folders and legacy txn/<id> handling."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, txn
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


def test_v1_attempt_scoped_txn_folder_and_audit_recording(tmp_path):
    """Each attempt stages under .octopus-kb/txn/<id>.a<N>/ and records it in audit/<id>.a<N>.json."""
    v, k, p = _start(tmp_path)

    # Attempt 1 interrupted -> txn/p1.a1/
    f1 = _fail(v, p)
    assert f1.name == "p1.a1.json"
    d1 = _load(f1)
    assert d1["attempt"] == 1
    assert d1["staging_path"] == ".octopus-kb/txn/p1.a1"
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert not (k / "txn" / "p1").exists()

    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert not (k / "txn" / "p1.a1").exists()
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"

    # Attempt 2 interrupted -> txn/p1.a2/
    f2 = _fail(v, p)
    assert f2.name == "p1.a2.json"
    d2 = _load(f2)
    assert d2["attempt"] == 2
    assert d2["staging_path"] == ".octopus-kb/txn/p1.a2"
    assert (k / "txn" / "p1.a2" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert not (k / "txn" / "p1.a1").exists()
    assert not (k / "txn" / "p1").exists()

    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert not (k / "txn" / "p1.a2").exists()
    assert a.apply_proposal(v, p).status == "applied"
    f3 = audit.find_entry(v, "p1")
    assert f3 is not None and f3.name == "p1.a3.json"
    assert _load(f3)["staging_path"] == ".octopus-kb/txn/p1.a3"
    assert not (k / "txn" / "p1.a3").exists()


def test_v1_inverted_f1_missing_retry_audit_refuses_as_orphan(tmp_path):
    """Inverted test_f1_missing_retry_audit: missing a2 audit leaves txn/p1.a2/ as orphan_transaction:p1.a2."""
    v, k, p = _start(tmp_path)
    _fail(v, p)
    assert a.recover_proposal("p1", v).status == "rolled_back"

    f2 = _fail(v, p)
    assert f2.name == "p1.a2.json"
    backup = k / "txn" / "p1.a2" / "backup" / "wiki" / "LOG.md"
    assert backup.read_bytes() == b"# Log\n"
    held = f2.read_bytes()
    f2.unlink()  # synced copy with only older a1 audit, attempt 2 txn tree intact

    open_txn = audit.find_open_transaction(v)
    assert open_txn is not None
    assert open_txn["status"] == "orphan"
    assert open_txn["proposal_id"] == "p1.a2"
    assert open_txn["txn_path"] == ".octopus-kb/txn/p1.a2"

    # Recovering p1 and applying either p1 or p2 must refuse with orphan_transaction:p1.a2
    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a2"):
        a.recover_proposal("p1", v)
    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a2"):
        a.apply_proposal(v, dict(p, id="p2"))
    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a2"):
        a.apply_proposal(v, p)

    # Evidence and page remain untouched
    assert backup.read_bytes() == b"# Log\n"
    assert (v / "wiki" / "LOG.md").read_text(encoding="utf-8").count("hello") == 1

    # Once a2 audit arrives, recovery rolls back attempt 2 cleanly
    f2.write_bytes(held)
    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back"
    assert rec.cleanup_pending is False
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert not (k / "txn" / "p1.a2").exists()
    assert audit.find_open_transaction(v) is None


def test_v1_inverted_synced_retry_stale_cleanup_marker_preserves_attempt2_backup(tmp_path):
    """Inverted test_synced_retry_stale_cleanup_marker: a1 cleanup never touches a2's backup."""
    v, k, p = _start(tmp_path)
    f1 = _fail(v, p)
    with patch.object(txn, "_cleanup_rollback_txn_dir", side_effect=OSError("pause")):
        assert a.recover_proposal("p1", v).cleanup_pending is True
    previous = f1.read_bytes()
    assert a.recover_proposal("p1", v).cleanup_pending is False

    log = v / "wiki" / "LOG.md"
    log.write_bytes(b"# Log\nUser addition\n")
    f2 = _fail(v, p)
    assert f2.name == "p1.a2.json"
    backup = k / "txn" / "p1.a2" / "backup" / "wiki" / "LOG.md"
    assert backup.read_bytes() == b"# Log\nUser addition\n"

    # Partially synced replica: older a1 audit with cleanup_pending=True, a2 audit missing, txn/p1.a2 present
    held = f2.read_bytes()
    f2.unlink()
    current = f1.read_bytes()
    f1.write_bytes(previous)

    open_txn = audit.find_open_transaction(v)
    assert open_txn is not None and open_txn["attempt"] == 1

    # Cleaning up attempt 1 touches ONLY txn/p1.a1/ and NEVER deletes txn/p1.a2/
    r1 = a.recover_proposal("p1", v)
    assert r1.status == "already_rolled_back" and r1.cleanup_pending is False
    assert backup.read_bytes() == b"# Log\nUser addition\n"
    assert log.read_bytes() == b"# Log\nUser addition\n2026-04-18: hello\n"

    # Attempt 2's folder is still detected as an orphan blocking further applies or no-op recovers
    open_after = audit.find_open_transaction(v)
    assert open_after is not None and open_after["status"] == "orphan" and open_after["proposal_id"] == "p1.a2"
    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a2"):
        a.apply_proposal(v, dict(p, id="p2"))
    with pytest.raises(a.ValidateInputError, match=r"orphan_transaction:p1\.a2"):
        a.recover_proposal("p1", v)
    assert backup.read_bytes() == b"# Log\nUser addition\n"

    # Once sync completes, attempt 2 recovers cleanly to user's bytes
    f1.write_bytes(current)
    f2.write_bytes(held)
    r2 = a.recover_proposal("p1", v)
    assert r2.status == "rolled_back" and r2.cleanup_pending is False
    assert log.read_bytes() == b"# Log\nUser addition\n"
    assert not (k / "txn" / "p1.a2").exists()
    assert audit.find_open_transaction(v) is None


def test_v1_legacy_v061_layout_pending_transaction_recovers(tmp_path):
    """A v0.6.1-layout pending transaction (txn/<id>/ + single pending audit) still recovers cleanly."""
    v, k, p = _start(tmp_path)
    before = (v / "wiki" / "LOG.md").read_bytes()
    after = before + b"2026-04-18: hello\n"
    (v / "wiki" / "LOG.md").write_bytes(after)

    legacy_txn = k / "txn" / "p1"
    (legacy_txn / "backup" / "wiki").mkdir(parents=True)
    (legacy_txn / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (legacy_txn / "new" / "wiki").mkdir(parents=True)
    (legacy_txn / "new" / "wiki" / "LOG.md").write_bytes(after)

    audit_dir = k / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    audit_file = audit_dir / "p1.a1.json"
    audit_file.write_text(
        json.dumps(
            {
                "proposal_id": "p1",
                "attempt": 1,
                "status": "pending",
                "created_at": "2026-12-16T00:00:00Z",
                "source": p["source"],
                "applied_pages": ["wiki/LOG.md"],
                "created": [],
                "modified": ["wiki/LOG.md"],
                "staging_path": ".octopus-kb/txn/p1",
                "file_hashes": {
                    "wiki/LOG.md": {
                        "before_sha256": hashlib.sha256(before).hexdigest(),
                        "after_sha256": hashlib.sha256(after).hexdigest(),
                    }
                },
                "created_inodes": {},
            }
        ),
        encoding="utf-8",
    )

    open_txn = audit.find_open_transaction(v)
    assert open_txn is not None
    assert open_txn["proposal_id"] == "p1"
    assert open_txn["status"] == "pending"

    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back"
    assert rec.cleanup_pending is False
    assert (v / "wiki" / "LOG.md").read_bytes() == before
    assert not legacy_txn.exists()
    assert audit.find_open_transaction(v) is None

    # Follow-up retry stages under the new attempt-scoped folder txn/p1.a2/
    applied = a.apply_proposal(v, p)
    assert applied.status == "applied"
    assert _load(audit.find_entry(v, "p1"))["staging_path"] == ".octopus-kb/txn/p1.a2"


def test_v1_legacy_txn_ambiguous_zero_or_multiple_non_terminal_audits(tmp_path):
    """Legacy txn/<id>/ without a unique matching non-terminal audit refuses with legacy_txn_ambiguous:<id>."""
    # Case 1: 0 non-terminal audits (only terminal rolled_back a1 audit) + legacy txn/p1/
    v1, k1, p1 = _start(tmp_path / "zero")
    _fail(v1, p1)
    assert a.recover_proposal("p1", v1).status == "rolled_back"
    legacy1 = k1 / "txn" / "p1"
    (legacy1 / "backup" / "wiki").mkdir(parents=True)
    (legacy1 / "backup" / "wiki" / "LOG.md").write_bytes(b"keep-legacy-zero")

    open1 = audit.find_open_transaction(v1)
    assert open1 is not None and open1["status"] == "legacy_txn_ambiguous" and open1["proposal_id"] == "p1"
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ambiguous:p1"):
        a.apply_proposal(v1, dict(p1, id="p2"))
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ambiguous:p1"):
        a.recover_proposal("p1", v1)
    assert (legacy1 / "backup" / "wiki" / "LOG.md").read_bytes() == b"keep-legacy-zero"

    # Case 2: 2 non-terminal audits (a1 cleanup_pending=True + a2 pending) + legacy txn/p1/
    v2, k2, p2 = _start(tmp_path / "two")
    before = (v2 / "wiki" / "LOG.md").read_bytes()
    after = before + b"2026-04-18: hello\n"
    (v2 / "wiki" / "LOG.md").write_bytes(after)
    legacy2 = k2 / "txn" / "p1"
    (legacy2 / "backup" / "wiki").mkdir(parents=True)
    (legacy2 / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (legacy2 / "new" / "wiki").mkdir(parents=True)
    (legacy2 / "new" / "wiki" / "LOG.md").write_bytes(after)
    audit_dir = k2 / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    hashes = {
        "wiki/LOG.md": {
            "before_sha256": hashlib.sha256(before).hexdigest(),
            "after_sha256": hashlib.sha256(after).hexdigest(),
        }
    }
    (audit_dir / "p1.a1.json").write_text(
        json.dumps(
            {
                "proposal_id": "p1",
                "attempt": 1,
                "status": "rolled_back",
                "cleanup_pending": True,
                "created_at": "2026-12-16T00:00:00Z",
                "source": p2["source"],
                "applied_pages": ["wiki/LOG.md"],
                "created": [],
                "modified": ["wiki/LOG.md"],
                "staging_path": ".octopus-kb/txn/p1",
                "file_hashes": hashes,
                "created_inodes": {},
            }
        ),
        encoding="utf-8",
    )
    (audit_dir / "p1.a2.json").write_text(
        json.dumps(
            {
                "proposal_id": "p1",
                "attempt": 2,
                "status": "pending",
                "created_at": "2026-12-16T00:01:00Z",
                "source": p2["source"],
                "applied_pages": ["wiki/LOG.md"],
                "created": [],
                "modified": ["wiki/LOG.md"],
                "staging_path": ".octopus-kb/txn/p1",
                "file_hashes": hashes,
                "created_inodes": {},
            }
        ),
        encoding="utf-8",
    )

    open2 = audit.find_open_transaction(v2)
    assert open2 is not None and open2["status"] == "legacy_txn_ambiguous" and open2["proposal_id"] == "p1"
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ambiguous:p1"):
        a.apply_proposal(v2, dict(p2, id="p2"))
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ambiguous:p1"):
        a.recover_proposal("p1", v2)
    assert (legacy2 / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert (v2 / "wiki" / "LOG.md").read_bytes() == after


def test_v1_attempt_mismatch_staging_path_refused(tmp_path):
    """Attempt 2 audit pointing to attempt 1's txn folder is refused without touching attempt 1's folder."""
    v, k, p = _start(tmp_path)
    _fail(v, p)
    assert a.recover_proposal("p1", v).status == "rolled_back"
    f2 = _fail(v, p)

    # Plant a separate folder txn/p1.a1 and corrupt f2's staging_path to point at it
    decoy = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    decoy.parent.mkdir(parents=True)
    decoy.write_bytes(b"decoy")
    j = _load(f2)
    j["staging_path"] = ".octopus-kb/txn/p1.a1"
    f2.write_text(json.dumps(j), encoding="utf-8")

    with pytest.raises(a.ValidateInputError, match=r"invalid_staging_path"):
        a.recover_proposal("p1", v)
    assert decoy.read_bytes() == b"decoy"
    assert (k / "txn" / "p1.a2" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
