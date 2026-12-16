"""Tier A micro-round 6 regression tests for M1 (folder case), M2 (legacy cleanup order), and M3 (shell-safe recover)."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, cli, inbox, txn
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed, _write_proposal

MCP_SRC = Path(__file__).resolve().parents[1] / "mcp"
if str(MCP_SRC) not in sys.path:
    sys.path.insert(0, str(MCP_SRC))
from octopus_kb_mcp import tools as mcp_tools  # noqa: E402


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


# --- M1: reject mixed folder capitalisation before anything is written ---


@pytest.mark.parametrize("interrupt", [False, True])
def test_m1_mixed_folder_case_rejected_everywhere_without_writes(tmp_path, interrupt):
    """Inverted test_mixed_folders[False/True]: refused at validate/apply/inbox/MCP before staging or writing."""
    v, k, p = _start(tmp_path)
    paths = ["wiki/Notes/One.md", "wiki/notes/Two.md"]
    p["operations"] = [_create_op(path, title=Path(path).stem) for path in paths]
    p_file = _write_proposal(v, p)

    # 1. Dry validate
    dry = a.validate_proposal_file(p_file, v, apply=False)
    assert dry.status == "rejected"
    assert any(
        r["reason"] == "inconsistent_dir_case:wiki/Notes|wiki/notes"
        for r in dry.rule_results
    ), dry.rule_results

    # 2. Apply via validate --apply and direct apply_proposal (even with injected post-commit stop)
    if interrupt:
        with patch.object(audit, "mark_applied", side_effect=OSError("simulated stop")):
            applied = a.apply_proposal(v, p)
    else:
        applied = a.apply_proposal(v, p)
    assert applied.status == "rejected"
    assert any(
        r["reason"] == "inconsistent_dir_case:wiki/Notes|wiki/notes"
        for r in applied.rule_results
    ), applied.rule_results

    val_apply = a.validate_proposal_file(p_file, v, apply=True)
    assert val_apply.status == "rejected"
    assert any(
        r["reason"] == "inconsistent_dir_case:wiki/Notes|wiki/notes"
        for r in val_apply.rule_results
    ), val_apply.rule_results

    # 3. Inbox accept cannot override
    inbox_dir = k / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    p_inbox = dict(p, id="p-inbox")
    (inbox_dir / "p-inbox.json").write_text(json.dumps(p_inbox), encoding="utf-8")
    accepted = inbox.accept_inbox(v, "p-inbox")
    assert accepted.status == "rejected"
    assert any(
        r["reason"] == "inconsistent_dir_case:wiki/Notes|wiki/notes"
        for r in accepted.rule_results
    ), accepted.rule_results

    # 4. MCP validate(apply=True)
    mcp_res = mcp_tools.validate(v, str(p_file), apply=True)
    assert mcp_res["status"] == "rejected"
    assert any(
        r["reason"] == "inconsistent_dir_case:wiki/Notes|wiki/notes"
        for r in mcp_res["rule_results"]
    ), mcp_res["rule_results"]

    # Nothing written, no open transaction, nothing to recover
    assert not (v / "wiki" / "Notes").exists()
    assert not (v / "wiki" / "notes").exists()
    assert not (k / "txn" / "p1").exists()
    assert audit.find_open_transaction(v) is None
    assert a.recover_proposal("p1", v).status == "nothing_to_recover"


def test_m1_existing_disk_folder_case_mismatch_rejected(tmp_path):
    """M1: single op whose parent differs in case from an existing directory on disk is rejected."""
    v, k, p = _start(tmp_path)
    (v / "wiki" / "Notes" / "Sub").mkdir(parents=True)

    # Top-level subfolder mismatch against disk wiki/Notes
    p1 = dict(p, id="p-disk-1", operations=[_create_op("wiki/notes/Two.md", title="Two")])
    f1 = _write_proposal(v, p1)
    r1 = a.validate_proposal_file(f1, v, apply=False)
    assert r1.status == "rejected"
    assert any(
        r["reason"] == "inconsistent_dir_case:wiki/Notes|wiki/notes"
        for r in r1.rule_results
    ), r1.rule_results
    assert a.apply_proposal(v, p1).status == "rejected"
    assert not (v / "wiki" / "Notes" / "Two.md").exists()

    # Nested subfolder mismatch against disk wiki/Notes/Sub
    p2 = dict(p, id="p-disk-2", operations=[_create_op("wiki/Notes/sub/Three.md", title="Three")])
    f2 = _write_proposal(v, p2)
    r2 = a.validate_proposal_file(f2, v, apply=True)
    assert r2.status == "rejected"
    assert any(
        r["reason"] == "inconsistent_dir_case:wiki/Notes/Sub|wiki/Notes/sub"
        for r in r2.rule_results
    ), r2.rule_results
    assert not (v / "wiki" / "Notes" / "Sub" / "Three.md").exists()
    assert audit.find_open_transaction(v) is None
    assert a.recover_proposal("p-disk-1", v).status == "nothing_to_recover"
    assert a.recover_proposal("p-disk-2", v).status == "nothing_to_recover"


def test_m1_controls_consistent_folders_nested_spaces_and_cjk(tmp_path):
    """M1 controls: consistent wiki/Notes/{One,Two}.md applies & recovers; nested/spaces/CJK still apply."""
    # Control 1: consistent casing applies and recovers cleanly
    v1, k1, p1 = _start(tmp_path / "consistent")
    paths = ["wiki/Notes/One.md", "wiki/Notes/Two.md"]
    p1["operations"] = [_create_op(path, title=Path(path).stem) for path in paths]
    assert a.validate_proposal_file(_write_proposal(v1, p1), v1).status == "pass"

    # Interrupted attempt recovers cleanly
    _fail(v1, p1)
    assert all((v1 / path).is_file() for path in paths)
    rec = a.recover_proposal("p1", v1)
    assert rec.status == "rolled_back" and rec.cleanup_pending is False
    assert all(not (v1 / path).exists() for path in paths)
    assert audit.find_open_transaction(v1) is None

    # Retry succeeds and a follow-up page in the same existing wiki/Notes/ succeeds
    assert a.apply_proposal(v1, p1).status == "applied"
    assert all((v1 / path).is_file() for path in paths)
    p1_more = dict(p1, id="p2", operations=[_create_op("wiki/Notes/Three.md", title="Three")])
    assert a.apply_proposal(v1, p1_more).status == "applied"
    assert (v1 / "wiki" / "Notes" / "Three.md").is_file()

    # Control 2: nested folders, spaces, and CJK names still apply cleanly
    v2, _, p2 = _start(tmp_path / "cjk")
    cjk_paths = [
        "wiki/中文 测试/二层/我的 页面.md",
        "wiki/中文 测试/二层/第二 页.md",
        "wiki/Dept 1/Sub Folder/Résumé.md",
    ]
    p2["operations"] = [_create_op(path, title=Path(path).stem) for path in cjk_paths]
    assert a.validate_proposal_file(_write_proposal(v2, p2), v2).status == "pass"
    res = a.apply_proposal(v2, p2)
    assert res.status == "applied" and res.cleanup_pending is False
    assert all((v2 / path).is_file() for path in cjk_paths)
    assert audit.find_open_transaction(v2) is None


# --- M2: legacy cleanup finishes membership before deleting either subtree ---


@pytest.mark.parametrize("hashless", [False, True])
def test_m2_legacy_cleanup_validates_both_subtrees_before_deleting(tmp_path, hashless):
    """Inverted test_f1_legacy_membership (hashed and forced): backup survives when new/ has an unlisted file."""
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    data = _load(f)
    tree = k / "staging" / "p1"
    tree.parent.mkdir(parents=True, exist_ok=True)
    (k / "txn" / "p1.a1").rename(tree)
    data["staging_path"] = ".octopus-kb/staging/p1"
    f.unlink()
    if hashless:
        for key in ("file_hashes", "created_inodes", "attempt"):
            data.pop(key, None)
    legacy_audit = k / "audit" / "20260418000000-p1.json"
    legacy_audit.write_text(json.dumps(data), encoding="utf-8")

    extra = tree / "new" / "extra"
    extra.write_bytes(b"keep me")
    backup = tree / "backup" / "wiki" / "LOG.md"
    assert backup.read_bytes() == b"# Log\n"

    with pytest.raises(a.ValidateInputError, match=r"unlisted_txn_entry"):
        a.recover_proposal("p1", v, force_legacy=hashless)

    assert _load(legacy_audit).get("cleanup_pending") is True
    assert backup.read_bytes() == b"# Log\n"
    assert extra.read_bytes() == b"keep me"
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"

    # Once the unexpected entry is archived/removed, follow-up recovery cleans both subtrees
    extra.unlink()
    done = a.recover_proposal("p1", v, force_legacy=hashless)
    assert done.status == "already_rolled_back" and done.cleanup_pending is False
    assert not (tree / "backup").exists() and not (tree / "new").exists()
    assert audit.find_open_transaction(v) is None


# --- M3: shell-safe recover command ---


@pytest.mark.parametrize("state", ["pending", "cleanup"])
def test_m3_printed_recover_cmd_shell_safe_for_spaces_cjk_and_leading_hyphen(tmp_path, capsys, state):
    """M3: printed recover command with space+CJK vault and `-draft` ID executes cleanly via bash -c."""
    v, k, p = _start(tmp_path / "Team docs 中文")
    p["id"] = "-draft"
    p2 = dict(p, id="p2")
    f2 = _write_proposal(v, p2)

    if state == "pending":
        _fail(v, p)
    else:
        with patch.object(txn, "record_apply", side_effect=OSError("pause cleanup")):
            assert a.apply_proposal(v, p).cleanup_pending is True

    rc = cli.main(["validate", str(f2), "--vault", str(v), "--apply"])
    err = capsys.readouterr().err
    assert rc == 2

    match = re.search(r"run (octopus-kb recover .*) first", err)
    assert match is not None, err
    printed_cmd = match.group(1)
    expected_cmd = f"octopus-kb recover --vault {shlex.quote(str(v.resolve()))} -- {shlex.quote('-draft')}"
    assert printed_cmd == expected_cmd

    # audit.write_pending uses the exact same shell-safe recover command
    with pytest.raises(a.ValidateInputError) as exc_info:
        audit.write_pending(v, "p3", {"created": [], "modified": [], "staging_path": ".octopus-kb/txn/p3"}, p["source"])
    assert expected_cmd in str(exc_info.value)

    # Execute the exact printed string through bash -c against the live CLI module
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir(exist_ok=True)
    shim = shim_dir / "octopus-kb"
    shim.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m octopus_kb_compound.cli \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{shim_dir}:{env.get('PATH', '')}"
    src_dir = str(Path(cli.__file__).resolve().parents[1])
    env["PYTHONPATH"] = f"{src_dir}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir

    proc = subprocess.run(["bash", "-c", printed_cmd], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, (printed_cmd, proc.stdout, proc.stderr)
    assert audit.find_open_transaction(v) is None
    if state == "pending":
        assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    else:
        assert b"hello" in (v / "wiki" / "LOG.md").read_bytes()

    recover_help = cli.build_parser()._subparsers._group_actions[0].choices["recover"].format_help()
    assert "--vault VAULT" in recover_help and "-- proposal_id" in recover_help
