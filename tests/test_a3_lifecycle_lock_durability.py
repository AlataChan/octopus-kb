"""A3 regression tests: M1 audit-first guard, D8 attempt retries, F2 flock, F3 inbox retention, F4 durability, R5.1 deferred dir."""

from __future__ import annotations

import concurrent.futures
import fcntl
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from octopus_kb_compound import audit
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.apply import (
    ValidateInputError,
    ValidateRuntimeError,
    apply_proposal,
    recover_proposal,
    validate_proposal_file,
)
from octopus_kb_compound.approvals import parse_private_key, public_key_b64
from octopus_kb_compound.envelope import ingest_envelope
from octopus_kb_compound.inbox import accept_inbox, list_inbox, review_inbox
from octopus_kb_compound.propose import ProposeDeferred, propose_from_raw
from tests.test_apply import _append_log_proposal, _pending_audit_entry, _seed
from tests.test_phase1c_controls import _install_transport, _proposal
from tests.test_phase1c_envelope import FIXTURE, LABEL, NOW, TENANT, VAULT_ID, _bundle
from tests.test_phase1c_r3_budget_attempts import _allow_default_endpoint


def _seed_with_raw(tmp_path: Path, name: str = "vault") -> Path:
    vault = _seed(tmp_path / name)
    (vault / "raw").mkdir(exist_ok=True)
    (vault / "raw" / "x.md").write_text("actual source\n", encoding="utf-8")
    return vault


def _write_prop(vault: Path, proposal: dict) -> Path:
    dest = vault / ".octopus-kb" / "proposals" / f"{proposal['id']}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(proposal), encoding="utf-8")
    return dest


def _prop_for(vault: Path, proposal_id: str, confidence: float = 1.0) -> dict:
    proposal = _append_log_proposal(proposal_id)
    proposal["source"]["sha256"] = hashlib.sha256((vault / "raw" / "x.md").read_bytes()).hexdigest()
    proposal["operations"][0]["confidence"] = confidence
    return proposal


def test_v_probe_m1_inbox_retry_after_interrupted_write_preserves_backup_and_restores_bytes(tmp_path):
    vault = _seed_with_raw(tmp_path, "m1")
    p_path = _write_prop(vault, _prop_for(vault, "p-m1", confidence=0.5))
    assert validate_proposal_file(p_path, vault, apply=True).status == "deferred"

    log = vault / "wiki" / "LOG.md"
    original_bytes = log.read_bytes()

    with patch.object(audit, "mark_applied", side_effect=OSError("injected post-write failure")):
        with pytest.raises(ValidateRuntimeError):
            accept_inbox(vault, "p-m1")

    audit_file = audit.find_entry(vault, "p-m1")
    assert audit_file is not None
    entry = json.loads(audit_file.read_text(encoding="utf-8"))
    assert entry["status"] == "pending"
    assert log.read_bytes() != original_bytes

    backup_file = vault / entry["staging_path"] / "backup" / "wiki" / "LOG.md"
    assert backup_file.read_bytes() == original_bytes
    assert (vault / ".octopus-kb" / "inbox" / "p-m1.json").is_file()

    # Retrying accept_inbox MUST refuse because pending audit exists, WITHOUT replacing backup
    with pytest.raises(ValidateInputError, match="recover"):
        accept_inbox(vault, "p-m1")
    assert backup_file.read_bytes() == original_bytes

    # Recovery restores the exact original bytes
    rec = recover_proposal("p-m1", vault)
    assert rec.status == "rolled_back"
    assert log.read_bytes() == original_bytes


def test_d8_rolled_back_proposal_retries_as_attempt_2_and_logs_attempt(tmp_path):
    vault = _seed_with_raw(tmp_path, "d8")
    p_path = _write_prop(vault, _prop_for(vault, "p-retry"))
    log = vault / "wiki" / "LOG.md"
    original_bytes = log.read_bytes()

    # Attempt 1 fails mid-commit and is rolled back
    with patch.object(audit, "mark_applied", side_effect=OSError("crash")):
        with pytest.raises(ValidateRuntimeError):
            validate_proposal_file(p_path, vault, apply=True)

    a1 = vault / ".octopus-kb" / "audit" / "p-retry.a1.json"
    assert a1.is_file()
    assert json.loads(a1.read_text(encoding="utf-8"))["attempt"] == 1

    assert recover_proposal("p-retry", vault).status == "rolled_back"
    assert log.read_bytes() == original_bytes

    # Attempt 2 runs full preflight again (verify a tampered/bad op is still rejected)
    bad = _prop_for(vault, "p-retry")
    bad["operations"][0]["path"] = "../escape.md"
    bad_path = vault / ".octopus-kb" / "proposals" / "p-retry-bad.json"
    bad_path.write_text(json.dumps(bad), encoding="utf-8")
    assert validate_proposal_file(bad_path, vault, apply=True).status == "rejected"
    assert not (vault / ".octopus-kb" / "audit" / "p-retry.a2.json").exists()

    # Valid proposal creates attempt 2 and applies
    res = validate_proposal_file(p_path, vault, apply=True)
    assert res.status == "applied"
    assert res.audit_path == ".octopus-kb/audit/p-retry.a2.json"
    a2 = vault / ".octopus-kb" / "audit" / "p-retry.a2.json"
    assert a2.is_file()
    assert json.loads(a2.read_text(encoding="utf-8"))["attempt"] == 2
    assert json.loads(a2.read_text(encoding="utf-8"))["status"] == "applied"
    assert audit.find_entry(vault, "p-retry") == a2

    apply_log = [
        json.loads(line)
        for line in (vault / ".octopus-kb" / "apply-log.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert apply_log[-1]["proposal_id"] == "p-retry"
    assert apply_log[-1]["attempt"] == 2
    assert apply_log[-1]["outcome"] == "applied"

    # Re-applying returns already_applied pointing to attempt 2
    again = validate_proposal_file(p_path, vault, apply=True)
    assert again.status == "already_applied"
    assert again.audit_path == ".octopus-kb/audit/p-retry.a2.json"


def test_d8_legacy_rolled_back_audit_counts_as_attempt_1_and_allows_attempt_2(tmp_path):
    vault = _seed_with_raw(tmp_path, "d8_legacy")
    p_path = _write_prop(vault, _prop_for(vault, "p-leg"))
    legacy = _pending_audit_entry("p-leg", modified=["wiki/LOG.md"], created=[])
    legacy["status"] = "rolled_back"
    audit_dir = vault / ".octopus-kb" / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / "20260418000000-p-leg.json").write_text(json.dumps(legacy), encoding="utf-8")

    res = validate_proposal_file(p_path, vault, apply=True)
    assert res.status == "applied"
    assert res.audit_path == ".octopus-kb/audit/p-leg.a2.json"


def test_f2_nested_public_entries_do_not_deadlock_and_hold_real_flock(tmp_path):
    vault = _seed_with_raw(tmp_path, "f2_lock")
    p1 = _write_prop(vault, _prop_for(vault, "p-val"))
    p2 = _write_prop(vault, _prop_for(vault, "p-inb", confidence=0.5))
    assert validate_proposal_file(p2, vault, apply=True).status == "deferred"

    lock_checked = {"blocked": False}
    real_apply_ops = ObsidianStore.apply_ops

    def check_lock_held(self, ops, *, prepared=None, staged_dir=None):
        lock_file = self.root / ".octopus-kb" / "locks" / "apply.lock"
        assert lock_file.exists()
        fd = os.open(lock_file, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_checked["blocked"] = True
        finally:
            os.close(fd)
        return real_apply_ops(self, ops, prepared=prepared, staged_dir=staged_dir)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        with patch.object(ObsidianStore, "apply_ops", check_lock_held):
            fut1 = pool.submit(validate_proposal_file, p1, vault, apply=True)
            assert fut1.result(timeout=5).status == "applied"
            assert lock_checked["blocked"] is True

            lock_checked["blocked"] = False
            fut2 = pool.submit(accept_inbox, vault, "p-inb")
            assert fut2.result(timeout=5).status == "applied"
            assert lock_checked["blocked"] is True


def test_concurrent_applies_produce_exactly_one_audit_attempt(tmp_path):
    vault = _seed_with_raw(tmp_path, "concurrent")
    p_path = _write_prop(vault, _prop_for(vault, "p-conc"))
    go_flag = tmp_path / "go"

    worker = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from octopus_kb_compound.apply import validate_proposal_file\n"
        "flag = Path(sys.argv[1])\n"
        "while not flag.exists(): time.sleep(0.005)\n"
        "res = validate_proposal_file(Path(sys.argv[2]), Path(sys.argv[3]), apply=True)\n"
        "print(json.dumps(res.to_dict()))\n"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker, str(go_flag), str(p_path), str(vault)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    go_flag.write_text("go", encoding="utf-8")
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, err
        outputs.append(json.loads(out.strip()))

    statuses = sorted(item["status"] for item in outputs)
    assert statuses == ["already_applied", "applied"]
    audit_files = list((vault / ".octopus-kb" / "audit").glob("*.json"))
    assert [f.name for f in audit_files] == ["p-conc.a1.json"]
    assert (vault / "wiki" / "LOG.md").read_text(encoding="utf-8").count("2026-04-18: hello") == 1


def test_f4_durability_fsync_order_before_and_after_commit(tmp_path):
    vault = _seed_with_raw(tmp_path, "f4_fsync")
    proposal = _prop_for(vault, "p-fsync")

    events: list[tuple[str, str]] = []
    real_fsync = os.fsync
    real_open = os.open
    real_apply_ops = ObsidianStore.apply_ops
    fd_paths: dict[int, str] = {}

    def tracked_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        try:
            fd_paths[fd] = Path(path).resolve().as_posix()
        except OSError:
            fd_paths[fd] = str(path)
        return fd

    def tracked_fsync(fd):
        label = fd_paths.get(fd, f"fd:{fd}")
        events.append(("fsync", label))
        return real_fsync(fd)

    def tracked_apply_ops(self, ops, *, prepared=None, staged_dir=None):
        events.append(("commit", "apply_ops"))
        return real_apply_ops(self, ops, prepared=prepared, staged_dir=staged_dir)

    with (
        patch.object(os, "open", side_effect=tracked_open),
        patch.object(os, "fsync", side_effect=tracked_fsync),
        patch.object(ObsidianStore, "apply_ops", tracked_apply_ops),
    ):
        res = apply_proposal(vault, proposal)

    assert res.status == "applied"
    commit_idx = next(i for i, e in enumerate(events) if e[0] == "commit")
    before_commit = [label for kind, label in events[:commit_idx] if kind == "fsync"]
    after_commit = [label for kind, label in events[commit_idx + 1 :] if kind == "fsync"]

    txn_dir = (vault / ".octopus-kb" / "txn" / "p-fsync.a1").resolve().as_posix()
    audit_dir = (vault / ".octopus-kb" / "audit").resolve().as_posix()
    wiki_dir = (vault / "wiki").resolve().as_posix()

    assert any(p == txn_dir or p.startswith(txn_dir + "/") for p in before_commit)
    assert audit_dir in before_commit
    assert wiki_dir in after_commit


def test_f3_inbox_retains_on_non_terminal_failure_and_second_retry_succeeds(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "wiki").mkdir()
    (vault / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")
    (vault / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")

    reviewer = parse_private_key(FIXTURE["private_key_pem"])
    monkeypatch.setenv("OCTOPUS_KB_TENANT", TENANT)
    monkeypatch.setenv(
        "OCTOPUS_KB_VAULTS",
        json.dumps({VAULT_ID: {"root": str(vault), "allowed_access_labels": [LABEL]}}),
    )
    monkeypatch.setenv(
        "OCTOPUS_KB_APPROVAL_KEYS",
        json.dumps({FIXTURE["key_id"]: public_key_b64(reviewer)}),
    )

    built = _bundle(
        vault,
        reviewer,
        ["partial body"],
        placement="manuals/partial.docx",
        statuses=["completed_partial"],
        manifest_status="completed_partial",
    )
    activated = ingest_envelope(VAULT_ID, built["manifest"], built["parts"], built["approval"], now=NOW)
    assert activated["status"] == "activated"
    page = f".octopus-kb/revisions/{activated['revision_id']}/0000.md"

    _allow_default_endpoint(monkeypatch)
    _install_transport(monkeypatch, [_proposal("ignored")])
    proposed = propose_from_raw(vault / page, vault)
    proposal = json.loads((vault / proposed.path).read_text(encoding="utf-8"))
    proposal["operations"][0]["confidence"] = 0.5
    p_path = _write_prop(vault, proposal)
    assert validate_proposal_file(p_path, vault, apply=True).status == "deferred"

    inbox_path = vault / ".octopus-kb" / "inbox" / f"{proposal['id']}.json"
    assert inbox_path.is_file()

    # First accept without approval: fails with approval_required, item STAYS in inbox with last_attempt
    first = accept_inbox(vault, proposal["id"], now=NOW)
    assert first.status == "rejected"
    assert first.message == "approval_required"
    assert inbox_path.is_file()
    stored = json.loads(inbox_path.read_text(encoding="utf-8"))
    assert stored["last_attempt"]["status"] == "rejected"
    assert stored["last_attempt"]["message"] == "approval_required"

    # review_inbox still works with last_attempt stripped
    review = review_inbox(vault, proposal["id"])
    assert "schema.proposal_invalid" not in {r["rule_id"] for r in review["rule_results"]}

    # Second accept WITH approval: succeeds and unlinks inbox item
    second = accept_inbox(vault, proposal["id"], approval=built["approval"], now=NOW)
    assert second.status == "applied"
    assert not inbox_path.exists()

    # Non-terminal rejected_post_lint also retains the inbox item with last_attempt
    (vault / "raw").mkdir(exist_ok=True)
    (vault / "raw" / "x.md").write_bytes(b"src\n")
    bad_lint = _append_log_proposal("p-postlint")
    bad_lint["source"]["sha256"] = hashlib.sha256(b"src\n").hexdigest()
    bad_lint["operations"] = [
        {
            "op": "create_page",
            "path": "wiki/concepts/Broken.md",
            "frontmatter": {
                "title": "Broken",
                "type": "concept",
                "lang": "en",
                "role": "concept",
                "layer": "wiki",
                "summary": "s",
            },
            "body": "Links to [[NonexistentTarget]].\n",
            "rationale": "r",
            "confidence": 0.5,
            "source_span": {"path": "raw/x.md", "start_line": 1, "end_line": 1},
        }
    ]
    p_lint = _write_prop(vault, bad_lint)
    assert validate_proposal_file(p_lint, vault, apply=True).status == "deferred"
    lint_inbox = vault / ".octopus-kb" / "inbox" / "p-postlint.json"
    res_lint = accept_inbox(vault, "p-postlint")
    assert res_lint.status == "rejected_post_lint"
    assert lint_inbox.is_file()
    assert json.loads(lint_inbox.read_text(encoding="utf-8"))["last_attempt"]["status"] == "rejected_post_lint"


def test_r5_1_propose_deferral_writes_to_deferred_dir_and_legacy_stub_never_applied(tmp_path, monkeypatch):
    vault = _seed_with_raw(tmp_path, "r5_1")
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps({"endpoints": [], "budget": {"calls": 1, "input_tokens": 1000, "output_tokens": 1000, "images": 0, "gpu_seconds": 0}}),
    )
    with pytest.raises(ProposeDeferred) as caught:
        propose_from_raw(vault / "raw" / "x.md", vault)
    assert caught.value.reason == "policy_denied"
    assert caught.value.path.startswith(".octopus-kb/deferred/deferred-")
    assert (vault / caught.value.path).is_file()
    assert list((vault / ".octopus-kb" / "inbox").glob("*.json")) == [] if (vault / ".octopus-kb" / "inbox").exists() else True

    # Legacy deferred-* stub sitting in inbox/ is listed as kind=deferred_request and never applied
    legacy_id = "deferred-0123456789abcdef"
    legacy_stub = {
        "id": legacy_id,
        "created_at": "2026-04-18T00:00:00Z",
        "reason": "policy_denied",
        "measured_size": 0,
        "operations": [],
        "source": {"kind": "propose", "path": "raw/x.md"},
        "status": "deferred",
    }
    inbox_stub = vault / ".octopus-kb" / "inbox" / f"{legacy_id}.json"
    inbox_stub.parent.mkdir(parents=True, exist_ok=True)
    inbox_stub.write_text(json.dumps(legacy_stub), encoding="utf-8")
    stub_before = inbox_stub.read_bytes()

    listing = list_inbox(vault)
    assert listing["count"] == 1
    assert listing["deferred"][0]["id"] == legacy_id
    assert listing["deferred"][0]["kind"] == "deferred_request"

    with pytest.raises(ValidateInputError, match="deferred_request"):
        accept_inbox(vault, legacy_id)
    assert inbox_stub.read_bytes() == stub_before
    assert not (vault / ".octopus-kb" / "rejections" / f"{legacy_id}.json").exists()
