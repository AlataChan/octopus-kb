"""Tier A round-5 regression tests for F8 (actionable command & exit codes) and F9 (ENOENT/reread reporting)."""

from __future__ import annotations

import errno
import inspect
import json
import os
import shlex
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, cli, txn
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


def _eio():
    raise OSError(errno.EIO, "fixture read failure")


@pytest.mark.parametrize("state", ["pending", "cleanup"])
def test_public_gate_actionable_command_and_consistent_exit_codes(tmp_path, capsys, state):
    """Inverted F8: validate dry, validate --apply, and inbox --accept share exit 2 and real recover command; inbox --list exits 0."""
    v, k, p = _start(tmp_path)
    p2 = dict(p, id="p2")
    f2 = _write_proposal(v, p2)
    (k / "inbox").mkdir(parents=True, exist_ok=True)
    (k / "inbox" / "p2.json").write_text(json.dumps(p2), encoding="utf-8")

    if state == "pending":
        _fail(v, p)
    else:
        with patch.object(txn, "record_apply", side_effect=OSError("stop")):
            assert a.apply_proposal(v, p).cleanup_pending is True

    rc_dry = cli.main(["validate", str(f2), "--vault", str(v)])
    rc_apply = cli.main(["validate", str(f2), "--vault", str(v), "--apply"])
    rc_accept = cli.main(["inbox", "--vault", str(v), "--review", "p2", "--accept"])
    capsys_mid = capsys.readouterr()

    assert rc_dry == 2
    assert rc_apply == 2
    assert rc_accept == 2
    expected_cmd = f"octopus-kb recover --vault {shlex.quote(str(v.resolve()))} -- p1"
    assert expected_cmd in capsys_mid.err
    assert "run kb recover" not in capsys_mid.err

    # Read-only exception: inbox --list deliberately exits 0 and includes open_transaction
    rc_list = cli.main(["inbox", "--vault", str(v), "--list", "--json"])
    assert rc_list == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["open_transaction"]["proposal_id"] == "p1"

    # CLI help documents the read-only inbox --list exception
    parser = cli.build_parser()
    inbox_help = parser._subparsers._group_actions[0].choices["inbox"].format_help()
    assert "open_transaction" in inbox_help and "0" in inbox_help


def test_unexpected_enoent_in_audit_iteration_propagates_before_staging(tmp_path):
    """Inverted F9: ENOENT during iteration of an existing audit directory propagates before staging."""
    v, k, p = _start(tmp_path)
    _fail(v, p)

    real = os.scandir
    hit: list[bool] = []

    class _Iter:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def __iter__(self):
            raise FileNotFoundError(errno.ENOENT, "listing interrupted")

    def scan(path="."):
        if (
            not hit
            and not isinstance(path, int)
            and Path(path) == k / "audit"
            and any(fr.function == "_scan_audit_dir" for fr in inspect.stack())
        ):
            hit.append(True)
            return _Iter()
        return real(path)

    with patch.object(os, "scandir", scan), pytest.raises(a.ValidateRuntimeError):
        a.apply_proposal(v, dict(p, id="p2"))

    assert hit
    assert not (k / "txn" / "p2").exists()
    assert not (k / "audit" / "p2.a1.json").exists()

    # Control: genuinely absent audit directory still returns no open transaction
    fresh = _seed(tmp_path / "fresh")
    assert audit.find_open_transaction(fresh) is None


def test_terminal_audit_reread_eio_wrapped_as_runtime_error_on_recover_and_apply(tmp_path, capsys):
    """Inverted F9: terminal audit reread EIO is wrapped as ValidateRuntimeError (CLI exits 1, no raw OSError)."""
    # Part 1: rollback terminal reread EIO
    v, k, p = _start(tmp_path / "rec")
    f = _fail(v, p)
    real = txn._read_json

    def broken_rollback(path):
        rec = real(path)
        if rec.get("status") == "rolled_back":
            _eio()
        return rec

    with patch.object(txn, "_read_json", broken_rollback):
        rc = cli.main(["recover", "p1", "--vault", str(v)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "audit_unreadable:p1.a1.json" in err
    assert _load(f).get("cleanup_pending") is True
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    done = a.recover_proposal("p1", v)
    assert done.status == "already_rolled_back" and done.cleanup_pending is False

    # Part 2: apply terminal reread EIO
    v2, k2, p2 = _start(tmp_path / "app")
    p2_file = _write_proposal(v2, p2)

    def broken_apply(path):
        rec = real(path)
        if rec.get("status") == "applied":
            _eio()
        return rec

    with patch.object(txn, "_read_json", broken_apply):
        rc2 = cli.main(["validate", str(p2_file), "--vault", str(v2), "--apply"])
    err2 = capsys.readouterr().err
    assert rc2 == 1
    assert "audit_unreadable:p1.a1.json" in err2
    f2 = audit.find_entry(v2, "p1")
    assert f2 is not None and _load(f2).get("cleanup_pending") is True
    assert (k2 / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    done2 = a.recover_proposal("p1", v2)
    assert done2.status == "already_applied" and done2.cleanup_pending is False
