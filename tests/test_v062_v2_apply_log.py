"""v0.6.2 V2 regression tests: one byte-level apply-log reader across applied and rejection paths."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, cli, txn
from octopus_kb_compound.lineage import record_apply
from octopus_kb_compound.resolver import read_apply_log
from tests.test_apply import _append_log_proposal, _seed, _write_proposal


def _start(tmp_path: Path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "corrupt_bytes",
    [
        b"bad\n",
        b"\xff\n",
        b"[]\n",
        b"{}",
        b"{}\r",
        b"{}\r\n",
        b'{"a":1}\r{"b":2}\n',
        b"\n",
        b"{}\n\n",
        b"null\n",
        b"123\n",
        b"{}{}\n",
        b'{"a":NaN}\n',
    ],
)
def test_v2_inverted_f4_rejected_refuses_torn_or_invalid_apply_log(tmp_path, corrupt_bytes):
    """Inverted test_f4_rejected[*]: rejection-entry append refuses torn/invalid apply-log identically to applied path."""
    v, k, p = _start(tmp_path)
    k.mkdir(exist_ok=True)
    log = k / "apply-log.jsonl"
    log.write_bytes(corrupt_bytes)
    p["source"]["sha256"] = "0" * 64

    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn"):
        a.apply_proposal(v, p)

    assert log.read_bytes() == corrupt_bytes
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"

    # Direct record_apply, shared read_apply_log, and production txn._require_log_consistent agree identically
    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn"):
        record_apply(v, "p1", {"kind": "unledgered"}, "source_changed", attempt=1)
    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn"):
        read_apply_log(v)
    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn \(see docs/recovery\.md\)"):
        txn._require_log_consistent(v, "p1", {"status": "pending", "attempt": 1})
    assert log.read_bytes() == corrupt_bytes


def test_v2_inverted_f4_cr_terminal_refuses_and_keeps_evidence(tmp_path):
    """Inverted test_f4_cr_terminal: lone CR at end of apply-log.jsonl is torn and blocks terminal cleanup."""
    v, k, p = _start(tmp_path)
    with patch.object(txn, "_delete_txn_storage", side_effect=OSError("pause")):
        assert a.apply_proposal(v, p).cleanup_pending is True

    log = k / "apply-log.jsonl"
    torn = log.read_bytes().rstrip(b"\n") + b"\r"
    log.write_bytes(torn)

    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn"):
        a.recover_proposal("p1", v)

    assert log.read_bytes() == torn
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    assert _load(audit.find_entry(v, "p1")).get("cleanup_pending") is True


def test_v2_inverted_rejection_eio_cli_returns_exit_1_no_traceback(tmp_path, capsys):
    """Inverted test_rejection_eio_cli: I/O error on apply-log.jsonl becomes ValidateRuntimeError (CLI exit 1)."""
    v, k, p = _start(tmp_path)
    p["source"]["sha256"] = "0" * 64
    f = _write_proposal(v, p)
    k.mkdir(exist_ok=True)
    log = k / "apply-log.jsonl"
    log.write_bytes(b"{}\n")

    original = Path.read_bytes

    def broken_read(path):
        if path == log:
            raise OSError(errno.EIO, "simulated EIO")
        return original(path)

    with patch.object(Path, "read_bytes", broken_read):
        rc = cli.main(["validate", str(f), "--vault", str(v), "--apply"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "simulated EIO" in err
    assert log.read_bytes() == b"{}\n"
    assert (v / "wiki" / "LOG.md").read_bytes() == b"# Log\n"

    # Library API also raises ValidateRuntimeError (never raw OSError)
    with patch.object(Path, "read_bytes", broken_read), pytest.raises(
        a.ValidateRuntimeError, match="simulated EIO"
    ):
        a.apply_proposal(v, p)

    # Direct record_apply raises ValidateRuntimeError on read EIO too
    with patch.object(Path, "read_bytes", broken_read), pytest.raises(
        a.ValidateRuntimeError, match="simulated EIO"
    ):
        record_apply(v, "p1", {"kind": "unledgered"}, "source_changed", attempt=1)


def test_v2_valid_lf_apply_log_roundtrips(tmp_path):
    """Valid LF-terminated UTF-8 JSON-object lines succeed for both rejection and applied records."""
    v, k, p = _start(tmp_path)
    bad = dict(p, id="p-bad", source=dict(p["source"], sha256="0" * 64))
    assert a.apply_proposal(v, bad).status == "rejected"
    assert a.apply_proposal(v, p).status == "applied"

    log = k / "apply-log.jsonl"
    raw = log.read_bytes()
    assert raw.endswith(b"\n") and b"\r" not in raw
    records = read_apply_log(v)
    assert txn._records_have_entry(records, "p-bad", 1, "source_changed") is True
    assert txn._records_have_entry(records, "p1", 1, "applied") is True
    assert txn._records_have_entry(records, "p1", 2, "applied") is False
    # Production check refuses superseded attempt 1 and allows attempt 2
    with pytest.raises(a.ValidateInputError, match=r"txn_superseded:p1@a1"):
        txn._require_log_consistent(
            v, "p1", {"status": "pending", "attempt": 1, "staging_path": ".octopus-kb/txn/p1.a1"}
        )
    assert (
        txn._require_log_consistent(
            v, "p1", {"status": "pending", "attempt": 2, "staging_path": ".octopus-kb/txn/p1.a2"}
        )
        == records
    )
