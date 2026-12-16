"""Tier A round-3 regression tests for R1: one open transaction per vault and unified status mapping."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, cli, inbox, txn
from octopus_kb_compound.adapters.obsidian import store
from octopus_kb_mcp import tools as mcp_tools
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


def test_other_proposal_owns_same_edit(tmp_path):
    """Inverted B5: p2 cannot apply while p1 has an open pending transaction."""
    v, k, p = _start(tmp_path)
    dest = v / "wiki" / "LOG.md"
    before = dest.read_bytes()
    _fail(v, p, (store.ObsidianStore, "apply_ops"))

    with pytest.raises(a.ValidateInputError, match=r"vault_has_open_transaction:p1"):
        a.apply_proposal(v, dict(p, id="p2"))
    assert dest.read_bytes() == before
    assert audit.find_entry(v, "p2") is None

    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert dest.read_bytes() == before
    assert a.apply_proposal(v, dict(p, id="p2")).status == "applied"
    assert b"hello" in dest.read_bytes()
    assert a.apply_proposal(v, dict(p, id="p2")).status == "already_applied"


def test_second_proposal_refused_while_first_pending_then_applies_after_recover(tmp_path, capsys):
    """R1: any second proposal is refused while an open transaction exists; dry validate and inbox --list report it."""
    v, k, p1 = _start(tmp_path)
    p2 = _append_log_proposal("p2")
    p2["operations"][0]["path"] = "wiki/INDEX.md"
    p2["operations"][0]["entry"] = "2026-04-18: second"
    p2_file = _write_proposal(v, p2)

    _fail(v, p1)
    index_before = (v / "wiki" / "INDEX.md").read_bytes()

    with pytest.raises(a.ValidateInputError, match=r"vault_has_open_transaction:p1"):
        a.apply_proposal(v, p2)
    with pytest.raises(a.ValidateInputError, match=r"vault_has_open_transaction:p1"):
        a.validate_proposal_file(p2_file, v, apply=True)
    assert (v / "wiki" / "INDEX.md").read_bytes() == index_before

    # Dry validate reports the open transaction without acting on it
    dry = a.validate_proposal_file(p2_file, v, apply=False)
    assert dry.open_transaction is not None
    assert dry.open_transaction["proposal_id"] == "p1"
    assert dry.open_transaction["status"] == "pending"
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()
    assert _load(k / "audit" / "p1.a1.json")["status"] == "pending"

    # inbox --list reports the open transaction without acting on it
    listing = inbox.list_inbox(v)
    assert listing["open_transaction"]["proposal_id"] == "p1"
    assert listing["open_transaction"]["status"] == "pending"
    assert cli.main(["inbox", "--vault", str(v), "--list"]) == 0
    out = capsys.readouterr().out
    assert "open_transaction\tp1\tpending" in out

    # Recover clears the open transaction; then p2 applies cleanly
    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert "open_transaction" not in inbox.list_inbox(v)
    assert a.apply_proposal(v, p2).status == "applied"
    assert b"second" in (v / "wiki" / "INDEX.md").read_bytes()


def test_new_sync_error_visible_dry_validate(tmp_path):
    """Inverted S1: dry validate (library, CLI, MCP) exposes cleanup_pending and open_transaction."""
    v, k, p = _start(tmp_path)
    real = audit.fsync_dir
    f = k / "audit" / "p1.a1.json"

    def broken(path):
        if f.exists() and _load(f)["status"] == "applied":
            raise OSError(errno.EIO, "simulated sync error")
        real(path)

    file = _write_proposal(v, p)
    with patch.object(audit, "fsync_dir", broken):
        with pytest.raises(a.ValidateRuntimeError):
            a.apply_proposal(v, p)
        assert _load(f).get("cleanup_pending") is True
        assert "transition_synced" not in _load(f)

        dry = a.validate_proposal_file(file, v)
        assert dry.status == "already_applied"
        assert dry.cleanup_pending is True
        assert dry.open_transaction is not None
        assert dry.open_transaction["proposal_id"] == "p1"
        assert dry.open_transaction["cleanup_pending"] is True

        mcp_res = mcp_tools.validate(v, str(file), apply=False)
        assert mcp_res["status"] == "already_applied"
        assert mcp_res["cleanup_pending"] is True
        assert mcp_res["open_transaction"]["proposal_id"] == "p1"

        assert cli.main(["validate", str(file), "--vault", str(v)]) == 2
        with pytest.raises(a.ValidateInputError, match=r"vault_has_open_transaction:p1"):
            a.apply_proposal(v, p)

    # Recovery completes cleanup and clears open transaction
    done = a.recover_proposal("p1", v)
    assert done.status == "already_applied"
    assert done.cleanup_pending is False
    assert cli.main(["validate", str(file), "--vault", str(v)]) == 0


def test_rolled_back_pending_cleanup_retry(tmp_path):
    """Inverted S1: apply refuses attempt 2 while attempt 1 still has cleanup_pending=True."""
    v, k, p = _start(tmp_path)
    f = _fail(v, p)
    with patch.object(txn, "_cleanup_rollback_txn_dir", side_effect=OSError("cleanup error")):
        res = a.recover_proposal("p1", v)
        assert res.status == "rolled_back"
        assert res.cleanup_pending is True
        assert "transition_synced" not in _load(f)

        with pytest.raises(a.ValidateInputError, match=r"vault_has_open_transaction:p1"):
            a.apply_proposal(v, p)

    assert _load(f)["cleanup_pending"] is True
    assert not (k / "audit" / "p1.a2.json").exists()

    # Once cleanup finishes via recover, attempt 2 applies cleanly
    done = a.recover_proposal("p1", v)
    assert done.status == "already_rolled_back"
    assert done.cleanup_pending is False
    assert a.apply_proposal(v, p).status == "applied"
    assert _load(audit.find_entry(v, "p1"))["attempt"] == 2


def test_conflict_retry_apply(tmp_path):
    """Inverted S1: rolled_back_with_conflicts uses one consistent status mapping across callers."""
    v, k, p, f, tree = _conflict_fixture(tmp_path)
    p_file = _write_proposal(v, p)

    # While cleanup_pending=True, apply refuses with vault_has_open_transaction (not unexpected audit status)
    with pytest.raises(a.ValidateInputError, match=r"vault_has_open_transaction:p1"):
        a.apply_proposal(v, p)
    assert _load(f)["cleanup_pending"] is True

    # Dry validate reports rolled_back_with_conflicts + cleanup_pending + open_transaction (never 'pass')
    dry_open = a.validate_proposal_file(p_file, v)
    assert dry_open.status == "rolled_back_with_conflicts"
    assert dry_open.cleanup_pending is True
    assert dry_open.conflicts
    assert dry_open.open_transaction is not None
    assert (tree / "backup" / "wiki" / "LOG.md").is_file()

    # Finish cleanup via recover; conflicting backup stays retained
    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back_with_conflicts"
    assert rec.cleanup_pending is False
    assert rec.conflicts
    assert (tree / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"

    # After cleanup finishes, apply, dry validate, and recover all agree on rolled_back_with_conflicts
    applied = a.apply_proposal(v, p)
    assert applied.status == "rolled_back_with_conflicts"
    assert applied.cleanup_pending is False
    assert applied.conflicts
    dry_done = a.validate_proposal_file(p_file, v)
    assert dry_done.status == "rolled_back_with_conflicts"
    assert dry_done.cleanup_pending is False
    assert dry_done.conflicts
    assert (tree / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_conflict_exit_status(tmp_path, capsys):
    """Inverted S1: repeated recover and validate calls on unresolved conflicts all exit 1."""
    v, k, p = _start(tmp_path)
    p_file = _write_proposal(v, p)
    _fail(v, p)
    (v / "wiki" / "LOG.md").write_bytes(b"editor")

    cmd = ["recover", "p1", "--vault", str(v)]
    assert cli.main(cmd) == 1
    assert cli.main(cmd) == 1
    assert cli.main(["validate", str(p_file), "--vault", str(v)]) == 1
    assert cli.main(["validate", str(p_file), "--vault", str(v), "--apply"]) == 1
    out = capsys.readouterr().out
    assert out.count("conflict\twiki/LOG.md") == 4
