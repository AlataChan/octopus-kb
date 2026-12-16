"""Tier A round-5 regression tests for F3 (canonical op paths) and F2 (ledger/conflict aliases)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, inbox, txn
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


def _conflict_fixture(tmp_path: Path):
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    tree = k / "txn" / "p1.a1"
    (v / "wiki" / "LOG.md").write_bytes(b"editor")
    with patch.object(txn, "_cleanup_rollback_txn_dir", side_effect=OSError("pause cleanup")):
        r = a.recover_proposal("p1", v)
    assert r.status == "rolled_back_with_conflicts" and r.cleanup_pending
    return v, k, p, f, tree


@pytest.mark.parametrize(
    "bad_rel",
    [
        "wiki//New.md",
        "wiki/./New.md",
        "wiki/New.md/",
        "wiki\\New.md",
        "wiki/cafe\u0301.md",
    ],
)
def test_validate_apply_and_inbox_reject_noncanonical_paths(tmp_path, bad_rel):
    """F3: validate, apply, and inbox reject non-canonical op targets with noncanonical_path:<path>."""
    v, k, p = _start(tmp_path)
    p["operations"] = [_create_op(bad_rel)]
    p_file = _write_proposal(v, p)

    dry = a.validate_proposal_file(p_file, v, apply=False)
    assert dry.status == "rejected"
    assert any(
        r["reason"] == f"noncanonical_path:{bad_rel}" for r in dry.rule_results
    ), dry.rule_results

    applied = a.validate_proposal_file(p_file, v, apply=True)
    assert applied.status == "rejected"
    assert any(
        r["reason"] == f"noncanonical_path:{bad_rel}" for r in applied.rule_results
    ), applied.rule_results

    direct = a.apply_proposal(v, dict(p, id="p-direct"))
    assert direct.status in ("rejected", "rejected_write_boundary")
    assert (
        any(r["reason"] == f"noncanonical_path:{bad_rel}" for r in direct.rule_results)
        or (direct.message and f"noncanonical_path:{bad_rel}" in direct.message)
    )

    # Inbox accept also rejects non-canonical targets (never overridable)
    inbox_dir = k / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    p_inbox = dict(p, id="p-inbox")
    (inbox_dir / "p-inbox.json").write_text(json.dumps(p_inbox), encoding="utf-8")
    accepted = inbox.accept_inbox(v, "p-inbox")
    assert accepted.status == "rejected"
    assert any(
        r["reason"] == f"noncanonical_path:{bad_rel}" for r in accepted.rule_results
    ), accepted.rule_results

    assert not (v / "wiki" / "New.md").exists()
    assert audit.find_open_transaction(v) is None


@pytest.mark.parametrize("raw_rel", ["wiki/./New.md", "wiki//New.md"])
def test_create_normalization_recovery_legacy_ledger(tmp_path, raw_rel):
    """Inverted F3: already-written ledger with non-canonical create spelling recovers cleanly."""
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "New.md"
    staged = b"---\ntitle: New\n---\nBody\n"
    dest.write_bytes(staged)
    st = dest.stat()
    after_sha = hashlib.sha256(staged).hexdigest()

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup").mkdir(parents=True)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "New.md").write_bytes(staged)

    audit_dir = k / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    audit_file = audit_dir / "p1.a1.json"
    audit_file.write_text(
        json.dumps(
            {
                "proposal_id": "p1",
                "attempt": 1,
                "status": "pending",
                "created_at": "2026-04-18T00:00:00Z",
                "source": p["source"],
                "applied_pages": [raw_rel],
                "created": [raw_rel],
                "modified": [],
                "staging_path": ".octopus-kb/txn/p1",
                "file_hashes": {
                    raw_rel: {"before_sha256": None, "after_sha256": after_sha},
                },
                "created_inodes": {
                    raw_rel: {"st_dev": st.st_dev, "st_ino": st.st_ino},
                },
            }
        ),
        encoding="utf-8",
    )

    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back"
    assert rec.cleanup_pending is False
    assert not dest.exists()
    assert not txn_dir.exists()
    assert audit.find_open_transaction(v) is None

    # Attempt 2 with canonical path succeeds afterwards
    p2 = dict(p, operations=[_create_op("wiki/New.md")])
    assert a.apply_proposal(v, p2).status == "applied"
    assert dest.is_file()


def test_ledger_canonical_alias_refuses_and_keeps_evidence(tmp_path):
    """F3: two ledger entries collapsing to the same canonical path refuse with ledger_alias and keep evidence."""
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    backup = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    before_backup = backup.read_bytes()

    j = _load(f)
    j["modified"].append("wiki//LOG.md")
    j["file_hashes"]["wiki//LOG.md"] = dict(j["file_hashes"]["wiki/LOG.md"])
    f.write_text(json.dumps(j), encoding="utf-8")

    with pytest.raises(a.ValidateInputError, match=r"ledger_alias:wiki/LOG\.md"):
        a.recover_proposal("p1", v)

    assert _load(f)["status"] == "pending"
    assert backup.read_bytes() == before_backup
    assert (v / "wiki" / "LOG.md").read_bytes().count(b"hello") == 1


def test_synced_case_alias_conflict_refuses_and_preserves_backup(tmp_path):
    """Inverted F2: synced ledger with case-aliased paths refuses with ledger_alias and keeps backup."""
    v, k, p, f, tree = _conflict_fixture(tmp_path)
    backup = tree / "backup" / "wiki" / "LOG.md"
    before = backup.read_bytes()
    assert before == b"# Log\n"

    j = _load(f)
    j["modified"].append("wiki/log.md")
    j["file_hashes"]["wiki/log.md"] = dict(j["file_hashes"]["wiki/LOG.md"])
    j["applied_pages"].append("wiki/log.md")
    f.write_text(json.dumps(j), encoding="utf-8")

    with pytest.raises(a.ValidateInputError, match=r"ledger_alias:"):
        a.recover_proposal("p1", v)

    assert backup.read_bytes() == before
    assert (tree / "new").exists()
    assert _load(f).get("cleanup_pending") is True


def test_casefolded_conflict_protection_blocks_deletion(tmp_path):
    """F2: assert_deletable never allows deleting a backup whose case-folded key matches a conflict."""
    v, k, _ = _start(tmp_path)
    txn_dir = k / "txn" / "p1"
    bfile = txn_dir / "backup" / "wiki" / "LOG.md"
    bfile.parent.mkdir(parents=True)
    bfile.write_bytes(b"# Log\n")

    with pytest.raises(a.ValidateInputError, match=r"invalid_ledger_path"):
        txn.assert_deletable(
            v,
            bfile,
            txn_dir,
            ledger_modified=["wiki/LOG.md"],
            conflicting_paths={"wiki/log.md"},
        )
    assert bfile.read_bytes() == b"# Log\n"
