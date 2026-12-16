"""A1 regression tests: proposal ID validation, txn isolation, hash-guarded recovery, fail-closed audit."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from octopus_kb_compound import audit
from octopus_kb_compound.apply import (
    ValidateInputError,
    ValidateRuntimeError,
    _write_decision,
    apply_proposal,
    recover_proposal,
    validate_proposal_file,
)
from octopus_kb_compound.approvals import manifest_digest, parse_private_key, part_digest, public_key_b64
from octopus_kb_compound.cli import main
from octopus_kb_compound.envelope import ingest_envelope
from octopus_kb_compound.inbox import accept_inbox, reject_inbox, review_inbox
from octopus_kb_compound.lineage import assess_lineage, resolve_source, write_lineage
from octopus_kb_compound.proposals import validate_proposal_dict
from tests.test_apply import _append_log_proposal, _pending_audit_entry, _seed
from tests.test_phase1c_envelope import FIXTURE, LABEL, NOW, TENANT, VAULT_ID, _bundle, _sign


def _write_json(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _seed_with_raw(tmp_path: Path, name: str = "vault") -> Path:
    vault = _seed(tmp_path / name)
    (vault / "raw").mkdir(exist_ok=True)
    (vault / "raw" / "x.md").write_text("actual source\n", encoding="utf-8")
    return vault


def _proposal_with_real_raw(vault: Path, proposal_id: str, operations: list[dict] | None = None) -> dict:
    proposal = _append_log_proposal(proposal_id)
    proposal["source"]["sha256"] = hashlib.sha256((vault / "raw" / "x.md").read_bytes()).hexdigest()
    if operations is not None:
        proposal["operations"] = operations
    return proposal


def test_safe_proposal_id_accepts_valid_and_rejects_traversal_and_newline():
    from octopus_kb_compound.proposals import safe_proposal_id

    for good in ("p1", "2026-04-18T10-05-33-abc", "a" * 64, "A_z-0_9", "x" * 128):
        assert safe_proposal_id(good) == good

    for bad in ("", "../../decoy", "../..", "a/b", "a\\b", "foo.bar", "abc\n", "x" * 129, None, 123):
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            safe_proposal_id(bad)

    for bad_id in ("../../decoy", "../..", "abc\n", ""):
        bad_prop = _append_log_proposal(bad_id)
        assert validate_proposal_dict(bad_prop), f"schema should reject id={bad_id!r}"


def test_v_probe_c1_traversal_id_leaves_decoy_and_vault_intact(tmp_path):
    for idx, bad_id in enumerate(("../../decoy", "../..")):
        vault = _seed_with_raw(tmp_path, f"c1_{idx}")
        (vault / ".octopus-kb" / "staging").mkdir(parents=True, exist_ok=True)
        decoy_file = vault / "decoy" / "canary"
        decoy_file.parent.mkdir(parents=True, exist_ok=True)
        decoy_file.write_text("ok", encoding="utf-8")
        log_before = (vault / "wiki" / "LOG.md").read_bytes()

        p_path = _write_json(vault / "input.json", _proposal_with_real_raw(vault, bad_id))
        expected_hash = hashlib.sha256(p_path.read_bytes()).hexdigest()[:16]

        with patch.object(shutil, "rmtree", wraps=shutil.rmtree) as spy:
            with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
                validate_proposal_file(p_path, vault, apply=True)
            assert spy.call_count == 0

        assert decoy_file.read_text(encoding="utf-8") == "ok"
        assert (vault / "wiki" / "LOG.md").read_bytes() == log_before
        rejection = vault / ".octopus-kb" / "rejections" / f"invalid-{expected_hash}.json"
        assert rejection.is_file()

        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            apply_proposal(vault, _proposal_with_real_raw(vault, bad_id))
        assert decoy_file.read_text(encoding="utf-8") == "ok"


def test_v_probe_c1_inbox_lineage_audit_and_recover_reject_invalid_ids(tmp_path):
    vault = _seed_with_raw(tmp_path, "c1_boundaries")
    (vault / ".octopus-kb" / "inbox").mkdir(parents=True, exist_ok=True)
    outside = _write_json(vault.parent / "candidate.json", _append_log_proposal("candidate"))
    outside_before = outside.read_bytes()

    for bad_id in ("../../../candidate", "../../bad", "ok\n", ""):
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            reject_inbox(vault, bad_id, "test")
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            review_inbox(vault, bad_id)
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            accept_inbox(vault, bad_id)
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            recover_proposal(bad_id, vault)
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            audit.find_entry(vault, bad_id)
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            audit.write_pending(
                vault,
                bad_id,
                {"created": [], "modified": [], "staging_path": f".octopus-kb/txn/{bad_id}"},
                {"kind": "raw_file", "path": "raw/x.md", "sha256": "a" * 64},
            )
        bad_prop = _proposal_with_real_raw(vault, bad_id)
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            write_lineage(vault, bad_prop)
        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            assess_lineage(vault, bad_prop, approval=None)

    assert outside.read_bytes() == outside_before


def test_v_probe_r3_dry_validate_invalid_id_writes_hashed_rejection_sink(tmp_path):
    for i, bad_id in enumerate(("../../decision", "../../../decision")):
        vault = _seed_with_raw(tmp_path, f"r3b_{i}")
        dest = (vault if i == 0 else vault.parent) / "decision.json"
        dest.write_text("old", encoding="utf-8")

        p_path = _write_json(vault / "input.json", _proposal_with_real_raw(vault, bad_id, operations=[]))
        raw_bytes = p_path.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()[:16]

        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            validate_proposal_file(p_path, vault, apply=False)

        assert dest.read_text(encoding="utf-8") == "old"
        rejection = vault / ".octopus-kb" / "rejections" / f"invalid-{digest}.json"
        # D7: dry validate writes nothing; apply=True writes the hashed rejection sink
        assert not rejection.exists()

        with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
            validate_proposal_file(p_path, vault, apply=True)

        assert dest.read_text(encoding="utf-8") == "old"
        assert rejection.is_file()

    # Also test deferred path probe (../../../defer with confidence 0.5)
    vault_d = _seed_with_raw(tmp_path, "r3_defer")
    defer_canary = vault_d.parent / "defer.json"
    defer_canary.write_text("before", encoding="utf-8")
    q = _proposal_with_real_raw(vault_d, "../../../defer")
    q["operations"][0]["confidence"] = 0.5
    p_defer = _write_json(vault_d / "p.json", q)

    with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
        validate_proposal_file(p_defer, vault_d, apply=False)
    assert defer_canary.read_text(encoding="utf-8") == "before"

    # Direct _write_decision sink safety
    out = _write_decision(
        vault_d,
        "rejections",
        q,
        [],
        status="rejected",
        raw_bytes=p_defer.read_bytes(),
    )
    assert out.parent == vault_d / ".octopus-kb" / "rejections"
    assert out.name == f"invalid-{hashlib.sha256(p_defer.read_bytes()).hexdigest()[:16]}.json"
    assert defer_canary.read_text(encoding="utf-8") == "before"

    with pytest.raises(ValidateInputError, match="invalid_proposal_id"):
        _write_decision(vault_d, "inbox", q, [], status="deferred")
    assert defer_canary.read_text(encoding="utf-8") == "before"


def test_v_probe_r3_malformed_staging_path_leaves_vault_intact(tmp_path):
    for idx, stage in enumerate(("", ".", None, "../outside", ".octopus-kb/staging/other")):
        vault = _seed_with_raw(tmp_path, f"r3_stage_{idx}")
        entry = _pending_audit_entry("a", [], [])
        if stage is None:
            entry.pop("staging_path")
        else:
            entry["staging_path"] = stage
        audit_file = _write_json(vault / ".octopus-kb" / "audit" / "20260418000000-a.json", entry)
        audit_before = audit_file.read_bytes()
        log_before = (vault / "wiki" / "LOG.md").read_bytes()

        with pytest.raises(ValidateInputError):
            recover_proposal("a", vault)
        with pytest.raises(ValidateInputError):
            recover_proposal("a", vault, force_legacy=True)

        assert vault.is_dir()
        assert audit_file.read_bytes() == audit_before
        assert (vault / "wiki" / "LOG.md").read_bytes() == log_before


def test_v_probe_r3_crafted_modified_and_created_paths_rejected(tmp_path):
    vault = _seed_with_raw(tmp_path, "r3_ledger")
    entry = _pending_audit_entry("a", ["../modified.txt"], ["../created.txt"])
    entry["staging_path"] = ".octopus-kb/txn/a"
    entry["file_hashes"] = {
        "../modified.txt": {
            "before_sha256": hashlib.sha256(b"backup").hexdigest(),
            "after_sha256": hashlib.sha256(b"original").hexdigest(),
        },
        "../created.txt": {
            "before_sha256": None,
            "after_sha256": hashlib.sha256(b"canary").hexdigest(),
        },
    }
    txn = vault / ".octopus-kb" / "txn" / "a"
    (txn / "backup").mkdir(parents=True, exist_ok=True)
    (txn / "modified.txt").write_text("backup", encoding="utf-8")
    created_canary = vault.parent / "created.txt"
    modified_canary = vault.parent / "modified.txt"
    created_canary.write_text("canary", encoding="utf-8")
    modified_canary.write_text("original", encoding="utf-8")
    entry["attempt"] = 1
    audit_file = _write_json(vault / ".octopus-kb" / "audit" / "a.a1.json", entry)

    with pytest.raises(ValidateInputError):
        recover_proposal("a", vault)

    assert created_canary.read_text(encoding="utf-8") == "canary"
    assert modified_canary.read_text(encoding="utf-8") == "original"
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "pending"


def test_v_probe_m2_64hex_id_equal_to_logical_doc_id_preserves_envelope_staging(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "wiki").mkdir()
    (vault / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")
    (vault / "wiki" / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")
    (vault / "raw").mkdir()
    (vault / "raw" / "x.md").write_text("actual source\n", encoding="utf-8")

    private = parse_private_key(FIXTURE["private_key_pem"])
    monkeypatch.setenv("OCTOPUS_KB_TENANT", TENANT)
    monkeypatch.setenv(
        "OCTOPUS_KB_VAULTS",
        json.dumps({VAULT_ID: {"root": str(vault), "allowed_access_labels": [LABEL]}}),
    )
    monkeypatch.setenv(
        "OCTOPUS_KB_APPROVAL_KEYS",
        json.dumps({FIXTURE["key_id"]: public_key_b64(private)}),
    )

    built = _bundle(vault, private, ["body"], placement="docs/d.docx")
    part = built["parts"][0]
    part["part_id"] = "part-0"
    part["part_digest"] = part_digest(part)
    manifest = built["manifest"]
    manifest["parts"][0].update(part_id="part-0", part_digest=part["part_digest"])
    manifest["revision_id"] = manifest_digest(manifest)
    approval = _sign(manifest, private, "full")
    res = ingest_envelope(VAULT_ID, manifest, [part], approval, now=NOW)
    assert res["status"] == "activated"

    logical_id = manifest["logical_document_id"]
    page = f".octopus-kb/revisions/{manifest['revision_id']}/0000.md"
    staged_dir = vault / ".octopus-kb" / "staging" / logical_id
    staged_files_before = {
        p.relative_to(staged_dir).as_posix(): p.read_bytes()
        for p in sorted(staged_dir.rglob("*"))
        if p.is_file()
    }
    assert staged_files_before
    assert resolve_source(vault, page) is not None

    p_path = _write_json(vault / "input.json", _proposal_with_real_raw(vault, logical_id))
    result = validate_proposal_file(p_path, vault, apply=True)
    assert result.status == "applied"
    assert not (vault / ".octopus-kb" / "txn" / logical_id).exists()

    staged_files_after = {
        p.relative_to(staged_dir).as_posix(): p.read_bytes()
        for p in sorted(staged_dir.rglob("*"))
        if p.is_file()
    }
    assert staged_files_after == staged_files_before
    assert (vault / page).is_file()
    assert resolve_source(vault, page) is not None


def test_legacy_staging_recovery_requires_force_legacy_and_preserves_staging_dir(tmp_path):
    vault = _seed_with_raw(tmp_path, "legacy")
    pid = "a" * 64
    legacy_dir = vault / ".octopus-kb" / "staging" / pid
    envelope_file = legacy_dir / "rev123" / "part.json"
    envelope_file.parent.mkdir(parents=True, exist_ok=True)
    envelope_file.write_text('{"evidence": true}\n', encoding="utf-8")

    backup_log = legacy_dir / "backup" / "wiki" / "LOG.md"
    backup_log.parent.mkdir(parents=True, exist_ok=True)
    backup_log.write_text("# Log\n", encoding="utf-8")
    new_log = legacy_dir / "new" / "wiki" / "LOG.md"
    new_log.parent.mkdir(parents=True, exist_ok=True)
    new_log.write_text("# Log\npartial\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("# Log\npartial\n", encoding="utf-8")

    audit_file = _write_json(
        vault / ".octopus-kb" / "audit" / f"20260418000000-{pid}.json",
        _pending_audit_entry(pid, modified=["wiki/LOG.md"], created=[]),
    )

    # Without --force-legacy, refused and untouched
    refused = recover_proposal(pid, vault)
    assert refused.status == "recovery_refused"
    assert (vault / "wiki" / "LOG.md").read_text(encoding="utf-8") == "# Log\npartial\n"
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "pending"

    # CLI without --force-legacy exits non-zero
    assert main(["recover", pid, "--vault", str(vault)]) != 0

    # CLI with --force-legacy recovers, removes backup/ and new/, keeps staging/<id> & envelope evidence
    rc = main(["recover", pid, "--vault", str(vault), "--force-legacy"])
    assert rc == 0
    assert (vault / "wiki" / "LOG.md").read_text(encoding="utf-8") == "# Log\n"
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "rolled_back"
    assert not (legacy_dir / "backup").exists()
    assert not (legacy_dir / "new").exists()
    assert legacy_dir.is_dir()
    assert envelope_file.read_text(encoding="utf-8") == '{"evidence": true}\n'


def test_f1_hash_guarded_recovery_refuses_user_created_file_at_created_path(tmp_path):
    vault = _seed_with_raw(tmp_path, "f1_created")
    pid = "p-f1-create"
    rel = "wiki/concepts/NewPage.md"
    staged_bytes = b"---\ntitle: Staged\n---\nfrom txn\n"
    user_bytes = b"---\ntitle: User\n---\nwritten by user after crash\n"

    txn = vault / ".octopus-kb" / "txn" / pid
    (txn / "backup").mkdir(parents=True, exist_ok=True)
    (txn / "new" / "wiki" / "concepts").mkdir(parents=True, exist_ok=True)
    (txn / "new" / rel).write_bytes(staged_bytes)

    target = vault / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(user_bytes)

    entry = _pending_audit_entry(pid, modified=[], created=[rel])
    entry["staging_path"] = f".octopus-kb/txn/{pid}"
    entry["file_hashes"] = {
        rel: {
            "before_sha256": None,
            "after_sha256": hashlib.sha256(staged_bytes).hexdigest(),
        }
    }
    audit_file = _write_json(vault / ".octopus-kb" / "audit" / f"20260418000000-{pid}.json", entry)

    res = recover_proposal(pid, vault)
    assert res.status == "rolled_back_with_conflicts"
    assert any(c["path"] == rel for c in res.conflicts)
    assert target.read_bytes() == user_bytes
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "rolled_back_with_conflicts"

    # Control: if file actually matches recorded (st_dev, st_ino) and after_sha256, recovery deletes it and marks rolled_back
    vault2 = _seed_with_raw(tmp_path, "f1_created_ok")
    txn2 = vault2 / ".octopus-kb" / "txn" / pid
    (txn2 / "backup").mkdir(parents=True, exist_ok=True)
    (txn2 / "new" / "wiki" / "concepts").mkdir(parents=True, exist_ok=True)
    (txn2 / "new" / rel).write_bytes(staged_bytes)
    target2 = vault2 / rel
    target2.parent.mkdir(parents=True, exist_ok=True)
    target2.write_bytes(staged_bytes)
    st = target2.stat()
    entry2 = dict(entry)
    entry2["created_inodes"] = {rel: {"st_dev": st.st_dev, "st_ino": st.st_ino}}
    audit_file2 = _write_json(vault2 / ".octopus-kb" / "audit" / f"20260418000000-{pid}.json", entry2)
    ok = recover_proposal(pid, vault2)
    assert ok.status == "rolled_back"
    assert not target2.exists()
    assert not txn2.exists()
    assert json.loads(audit_file2.read_text(encoding="utf-8"))["status"] == "rolled_back"


def test_f1_hash_guarded_recovery_refuses_user_edit_to_modified_file(tmp_path):
    vault = _seed_with_raw(tmp_path, "f1_modified")
    pid = "p-f1-mod"
    rel = "wiki/LOG.md"
    before_bytes = b"# Log\n"
    after_bytes = b"# Log\n- 2026-04-18: txn entry\n"
    user_edited_bytes = b"# Log\n- 2026-04-18: txn entry\n- user note after crash\n"

    txn = vault / ".octopus-kb" / "txn" / pid
    (txn / "backup" / "wiki").mkdir(parents=True, exist_ok=True)
    (txn / "backup" / rel).write_bytes(before_bytes)
    (txn / "new" / "wiki").mkdir(parents=True, exist_ok=True)
    (txn / "new" / rel).write_bytes(after_bytes)

    target = vault / rel
    target.write_bytes(user_edited_bytes)

    entry = _pending_audit_entry(pid, modified=[rel], created=[])
    entry["staging_path"] = f".octopus-kb/txn/{pid}"
    entry["file_hashes"] = {
        rel: {
            "before_sha256": hashlib.sha256(before_bytes).hexdigest(),
            "after_sha256": hashlib.sha256(after_bytes).hexdigest(),
        }
    }
    audit_file = _write_json(vault / ".octopus-kb" / "audit" / f"20260418000000-{pid}.json", entry)

    res = recover_proposal(pid, vault)
    assert res.status == "rolled_back_with_conflicts"
    assert any(c["path"] == rel for c in res.conflicts)
    assert target.read_bytes() == user_edited_bytes
    assert not txn.exists()
    quarantined = vault / ".octopus-kb" / "legacy-quarantine" / f"{pid}.1"
    assert (quarantined / "backup" / rel).read_bytes() == before_bytes
    assert (quarantined / "new" / rel).read_bytes() == after_bytes
    assert json.loads(audit_file.read_text(encoding="utf-8"))["status"] == "rolled_back_with_conflicts"

    # Control: when target has after_bytes, recovery restores before_bytes
    vault2 = _seed_with_raw(tmp_path, "f1_modified_ok")
    txn2 = vault2 / ".octopus-kb" / "txn" / pid
    (txn2 / "backup" / "wiki").mkdir(parents=True, exist_ok=True)
    (txn2 / "backup" / rel).write_bytes(before_bytes)
    (txn2 / "new" / "wiki").mkdir(parents=True, exist_ok=True)
    (txn2 / "new" / rel).write_bytes(after_bytes)
    target2 = vault2 / rel
    target2.write_bytes(after_bytes)
    audit_file2 = _write_json(vault2 / ".octopus-kb" / "audit" / f"20260418000000-{pid}.json", entry)
    ok = recover_proposal(pid, vault2)
    assert ok.status == "rolled_back"
    assert target2.read_bytes() == before_bytes
    assert not txn2.exists()
    assert json.loads(audit_file2.read_text(encoding="utf-8"))["status"] == "rolled_back"


def test_f7_torn_audit_json_blocks_apply_and_recovery(tmp_path):
    vault = _seed_with_raw(tmp_path, "f7_torn")
    audit_dir = vault / ".octopus-kb" / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    torn = audit_dir / "20260418000000-p1.json"
    torn.write_text('{"proposal_id": "p1", "status": "pend', encoding="utf-8")

    with pytest.raises(ValidateRuntimeError, match=r"audit_unreadable:20260418000000-p1\.json"):
        audit.find_entry(vault, "p1")

    with pytest.raises(ValidateRuntimeError, match=r"audit_unreadable:20260418000000-p1\.json"):
        recover_proposal("p1", vault)

    log_before = (vault / "wiki" / "LOG.md").read_bytes()
    p_path = _write_json(vault / "input.json", _proposal_with_real_raw(vault, "p1"))
    with pytest.raises(ValidateRuntimeError, match=r"audit_unreadable:20260418000000-p1\.json"):
        validate_proposal_file(p_path, vault, apply=True)
    assert (vault / "wiki" / "LOG.md").read_bytes() == log_before


def test_apply_writes_txn_path_and_file_hashes_used_by_recovery(tmp_path):
    vault = _seed_with_raw(tmp_path, "txn_e2e")
    log_before = (vault / "wiki" / "LOG.md").read_bytes()
    proposal = _proposal_with_real_raw(vault, "p-e2e-hashes")
    p_path = _write_json(vault / "input.json", proposal)

    with patch.object(audit, "mark_applied", side_effect=OSError("injected crash")):
        with pytest.raises(ValidateRuntimeError):
            validate_proposal_file(p_path, vault, apply=True)

    audit_file = audit.find_entry(vault, "p-e2e-hashes")
    assert audit_file is not None
    entry = json.loads(audit_file.read_text(encoding="utf-8"))
    assert entry["status"] == "pending"
    assert entry["staging_path"] == ".octopus-kb/txn/p-e2e-hashes.a1"
    after_bytes = (vault / "wiki" / "LOG.md").read_bytes()
    assert entry["file_hashes"]["wiki/LOG.md"]["before_sha256"] == hashlib.sha256(log_before).hexdigest()
    assert entry["file_hashes"]["wiki/LOG.md"]["after_sha256"] == hashlib.sha256(after_bytes).hexdigest()

    # Post-crash user edit is protected by recorded hashes and keeps backup
    user_edited = after_bytes + b"- manual note\n"
    (vault / "wiki" / "LOG.md").write_bytes(user_edited)
    conflict_res = recover_proposal("p-e2e-hashes", vault)
    assert conflict_res.status == "rolled_back_with_conflicts"
    assert any(c["path"] == "wiki/LOG.md" for c in conflict_res.conflicts)
    assert (vault / "wiki" / "LOG.md").read_bytes() == user_edited
    assert (vault / ".octopus-kb" / "txn" / "p-e2e-hashes.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == log_before

    # Control: unedited crashed apply cleanly rolls back and removes txn
    vault2 = _seed_with_raw(tmp_path, "txn_e2e_clean")
    log_before2 = (vault2 / "wiki" / "LOG.md").read_bytes()
    proposal2 = _proposal_with_real_raw(vault2, "p-e2e-clean")
    p_path2 = _write_json(vault2 / "input.json", proposal2)
    with patch.object(audit, "mark_applied", side_effect=OSError("injected crash")):
        with pytest.raises(ValidateRuntimeError):
            validate_proposal_file(p_path2, vault2, apply=True)
    ok = recover_proposal("p-e2e-clean", vault2)
    assert ok.status == "rolled_back"
    assert (vault2 / "wiki" / "LOG.md").read_bytes() == log_before2
    assert not (vault2 / ".octopus-kb" / "txn" / "p-e2e-clean.a1").exists()
