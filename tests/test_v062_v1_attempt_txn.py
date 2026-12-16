"""v0.6.2 V1 regression tests: attempt-scoped transaction folders and legacy txn/<id> handling."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, cli, txn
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


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_v061_audit(
    path: Path,
    *,
    proposal_id: str,
    attempt: int,
    status: str,
    source: dict,
    before: bytes,
    after: bytes,
    cleanup_pending: bool = False,
    conflicts: list[dict[str, str]] | None = None,
) -> dict:
    entry: dict = {
        "applied_at": None,
        "applied_pages": ["wiki/LOG.md"],
        "attempt": attempt,
        "authority": {"kind": "unledgered"},
        "created": [],
        "created_at": "2026-12-16T20:16:01Z",
        "created_inodes": {},
        "file_hashes": {
            "wiki/LOG.md": {
                "after_sha256": _sha256(after),
                "before_sha256": _sha256(before),
            }
        },
        "modified": ["wiki/LOG.md"],
        "outcome": None,
        "override": None,
        "proposal_id": proposal_id,
        "source": dict(source),
        "staging_path": f".octopus-kb/txn/{proposal_id}",
        "status": status,
        "vault_sha_after": None,
    }
    if cleanup_pending:
        entry["cleanup_pending"] = True
    if conflicts is not None:
        entry["conflicts"] = list(conflicts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return entry


def _build_v061_legacy_case(root: Path, case: str) -> tuple[Path, Path, Path]:
    """Generate genuine v0.6.1 bare-folder upgrade fixtures at test time (mirrors make_legacy.py)."""
    v = _seed(root)
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    log = v / "wiki" / "LOG.md"
    a1_before = b"# Log\n"
    a1_after = b"# Log\n2026-04-18: hello\n"
    a2_before = b"# Log\nUser addition\n"
    a2_after = b"# Log\nUser addition\n2026-04-18: hello\n"

    def _stage_legacy(before_bytes: bytes, after_bytes: bytes) -> None:
        txn_dir = k / "txn" / "p1"
        if txn_dir.exists():
            shutil.rmtree(txn_dir)
        (txn_dir / "backup" / "wiki").mkdir(parents=True)
        (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before_bytes)
        (txn_dir / "new" / "wiki").mkdir(parents=True)
        (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after_bytes)

    a1_path = k / "audit" / "p1.a1.json"
    a2_path = k / "audit" / "p1.a2.json"

    if case == "simple":
        _stage_legacy(a1_before, a1_after)
        log.write_bytes(a1_after)
        _write_v061_audit(
            a1_path,
            proposal_id="p1",
            attempt=1,
            status="pending",
            source=p["source"],
            before=a1_before,
            after=a1_after,
        )
        return v, k, root

    if case == "conflict":
        txn_dir = k / "txn" / "p1"
        (txn_dir / "backup" / "wiki").mkdir(parents=True)
        (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(a1_before)
        log.write_bytes(b"# Log\nEdited.\n")
        _write_v061_audit(
            a1_path,
            proposal_id="p1",
            attempt=1,
            status="rolled_back_with_conflicts",
            source=p["source"],
            before=a1_before,
            after=a1_after,
            conflicts=[{"path": "wiki/LOG.md", "reason": "changed_since_txn"}],
        )
        return v, k, root

    # Stale / missing / mixed: attempt 1 rolled back, user edited page, attempt 2 interrupted in bare txn/p1/
    _stage_legacy(a2_before, a2_after)
    log.write_bytes(a2_after)

    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="rolled_back",
        source=p["source"],
        before=a1_before,
        after=a1_after,
        cleanup_pending=True,
    )
    stale_bytes = a1_path.read_bytes()

    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="rolled_back",
        source=p["source"],
        before=a1_before,
        after=a1_after,
        cleanup_pending=False,
    )
    current_bytes = a1_path.read_bytes()

    _write_v061_audit(
        a2_path,
        proposal_id="p1",
        attempt=2,
        status="pending",
        source=p["source"],
        before=a2_before,
        after=a2_after,
    )
    held_bytes = a2_path.read_bytes()

    (root / "current").write_bytes(current_bytes)
    (root / "held").write_bytes(held_bytes)
    if case != "missing":
        a1_path.write_bytes(stale_bytes)
    if case != "mixed":
        a2_path.unlink()
    return v, k, root


@pytest.mark.parametrize("driver", ["library", "cli"])
def test_w1_inverted_old_stale_cleanup_preserves_new_backup(tmp_path, driver, capsys):
    """Inverted test_old_stale_cleanup_loses_new_backup (library + CLI): byte-proof refuses stale cleanup."""
    v, k, case = _build_v061_legacy_case(tmp_path / "case", "stale")
    page = v / "wiki" / "LOG.md"
    before_page = page.read_bytes()
    bak = k / "txn" / "p1" / "backup" / "wiki" / "LOG.md"
    staged = k / "txn" / "p1" / "new" / "wiki" / "LOG.md"
    a1 = k / "audit" / "p1.a1.json"

    assert bak.read_bytes() == b"# Log\nUser addition\n"
    assert audit.find_open_transaction(v)["attempt"] == 1
    assert (
        _load(a1)["file_hashes"]["wiki/LOG.md"]["before_sha256"]
        != _load(case / "held")["file_hashes"]["wiki/LOG.md"]["before_sha256"]
    )

    if driver == "library":
        with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ownership_unproven:p1"):
            a.recover_proposal("p1", v)
    else:
        rc = cli.main(["recover", "p1", "--vault", str(v)])
        out = capsys.readouterr()
        assert rc == 2
        assert "legacy_txn_ownership_unproven:p1" in out.err
        assert "Traceback" not in out.err

    # Newer attempt's backup, staged tree, cleanup marker, and page all survive intact
    assert bak.read_bytes() == b"# Log\nUser addition\n"
    assert staged.read_bytes() == b"# Log\nUser addition\n2026-04-18: hello\n"
    assert _load(a1).get("cleanup_pending") is True
    assert page.read_bytes() == before_page
    assert audit.find_open_transaction(v)["attempt"] == 1

    # Once both current audits arrive, attempt 2 proves ownership by bytes and rolls back cleanly
    a1.write_bytes((case / "current").read_bytes())
    (k / "audit" / "p1.a2.json").write_bytes((case / "held").read_bytes())
    if driver == "library":
        res = a.recover_proposal("p1", v)
        assert res.status == "rolled_back" and res.cleanup_pending is False
    else:
        rc = cli.main(["recover", "p1", "--vault", str(v)])
        assert rc == 0
    assert page.read_bytes() == b"# Log\nUser addition\n"
    assert not (k / "txn" / "p1").exists()
    assert audit.find_open_transaction(v) is None


@pytest.mark.parametrize(
    "fault",
    [
        "backup_mismatch_already_at_before",
        "backup_mismatch_user_edited",
        "staged_mismatch",
        "missing_backup",
        "missing_staged",
        "missing_file_hashes",
        "extra_unlisted_backup",
    ],
)
def test_w1_pending_legacy_refuses_unproven_even_when_not_restoring(tmp_path, fault):
    """Pending recovery on bare txn/<id>/ verifies every backup and staged file before any restore/deletion."""
    v, k, _ = _build_v061_legacy_case(tmp_path / fault, "simple")
    page = v / "wiki" / "LOG.md"
    bak = k / "txn" / "p1" / "backup" / "wiki" / "LOG.md"
    staged = k / "txn" / "p1" / "new" / "wiki" / "LOG.md"
    a1 = k / "audit" / "p1.a1.json"

    if fault == "backup_mismatch_already_at_before":
        page.write_bytes(b"# Log\n")  # plan will NOT restore LOG.md
        bak.write_bytes(b"# Log\nNewer retry backup\n")
    elif fault == "backup_mismatch_user_edited":
        page.write_bytes(b"# Log\nUser edited\n")  # conflict: plan will NOT restore LOG.md
        bak.write_bytes(b"# Log\nNewer retry backup\n")
    elif fault == "staged_mismatch":
        staged.write_bytes(b"# Log\nDifferent staged bytes\n")
    elif fault == "missing_backup":
        page.write_bytes(b"# Log\n")  # even when plan would skip restore
        bak.unlink()
    elif fault == "missing_staged":
        staged.unlink()
    elif fault == "missing_file_hashes":
        data = _load(a1)
        data.pop("file_hashes", None)
        data.pop("created_inodes", None)
        data.pop("attempt", None)
        a1.unlink()
        a1 = k / "audit" / "20261216201601-p1.json"
        a1.write_text(json.dumps(data), encoding="utf-8")
    elif fault == "extra_unlisted_backup":
        extra = k / "txn" / "p1" / "backup" / "wiki" / "EXTRA.md"
        extra.write_bytes(b"other attempt backup")

    page_before = page.read_bytes()
    bak_before = bak.read_bytes() if bak.exists() else None
    staged_before = staged.read_bytes() if staged.exists() else None

    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ownership_unproven:p1"):
        a.recover_proposal("p1", v, force_legacy=(fault == "missing_file_hashes"))

    assert _load(a1)["status"] == "pending"
    assert page.read_bytes() == page_before
    assert (k / "txn" / "p1").is_dir()
    if bak_before is not None:
        assert bak.read_bytes() == bak_before
    if staged_before is not None:
        assert staged.read_bytes() == staged_before


@pytest.mark.parametrize("fault", ["backup_mismatch", "staged_mismatch", "missing_backup", "missing_staged"])
def test_w1_terminal_applied_cleanup_refuses_unproven_legacy_txn(tmp_path, fault):
    """Terminal applied cleanup on legacy bare txn/<id>/ refuses unproven ownership and retains tree + marker."""
    v, k, _ = _build_v061_legacy_case(tmp_path / fault, "simple")
    a1 = k / "audit" / "p1.a1.json"
    data = _load(a1)
    data["status"] = "applied"
    data["outcome"] = "applied"
    data["cleanup_pending"] = True
    a1.write_text(json.dumps(data), encoding="utf-8")

    bak = k / "txn" / "p1" / "backup" / "wiki" / "LOG.md"
    staged = k / "txn" / "p1" / "new" / "wiki" / "LOG.md"
    if fault == "backup_mismatch":
        bak.write_bytes(b"# Log\nOther\n")
    elif fault == "staged_mismatch":
        staged.write_bytes(b"# Log\nOther staged\n")
    elif fault == "missing_backup":
        bak.unlink()
    elif fault == "missing_staged":
        staged.unlink()

    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ownership_unproven:p1"):
        a.recover_proposal("p1", v)

    assert _load(a1).get("cleanup_pending") is True
    assert (k / "txn" / "p1").is_dir()


def test_w2_inverted_mixed_legacy_and_scoped_pending(tmp_path):
    """Inverted test_mixed_legacy_and_scoped_pending: ambiguity refuses recovery too and changes nothing."""
    v, k, p = _start(tmp_path)
    _fail(v, p)
    legacy_dir = k / "txn" / "p1"
    (legacy_dir / "backup" / "wiki").mkdir(parents=True)
    (legacy_dir / "backup" / "wiki" / "LOG.md").write_bytes(b"# Log\nUser addition\n")
    (legacy_dir / "new" / "wiki").mkdir(parents=True)
    (legacy_dir / "new" / "wiki" / "LOG.md").write_bytes(b"# Log\nUser addition\n2026-04-18: hello\n")

    old_bak = legacy_dir / "backup" / "wiki" / "LOG.md"
    scoped_bak = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    page = v / "wiki" / "LOG.md"
    old_before = old_bak.read_bytes()
    scoped_before = scoped_bak.read_bytes()
    page_before = page.read_bytes()

    assert audit.find_open_transaction(v)["status"] == "legacy_txn_ambiguous"
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ambiguous:p1"):
        a.apply_proposal(v, dict(p, id="other"))
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ambiguous:p1"):
        a.recover_proposal("p1", v)

    assert page.read_bytes() == page_before
    assert scoped_bak.read_bytes() == scoped_before
    assert old_bak.read_bytes() == old_before
    assert _load(k / "audit" / "p1.a1.json")["status"] == "pending"
    assert audit.find_open_transaction(v)["status"] == "legacy_txn_ambiguous"


def test_w2_mixed_legacy_and_scoped_terminal_cleanup_refuses(tmp_path):
    """Terminal cleanup of a scoped attempt also refuses when an ambiguous bare txn/<id>/ exists."""
    v, k, p = _start(tmp_path)
    f1 = _fail(v, p)
    with patch.object(txn, "_cleanup_rollback_txn_dir", side_effect=OSError("pause")):
        assert a.recover_proposal("p1", v).cleanup_pending is True

    legacy_bak = k / "txn" / "p1" / "backup" / "wiki" / "LOG.md"
    legacy_bak.parent.mkdir(parents=True)
    legacy_bak.write_bytes(b"keep-legacy-backup")
    scoped_bak = k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md"
    scoped_before = scoped_bak.read_bytes()

    assert audit.find_open_transaction(v)["status"] == "legacy_txn_ambiguous"
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_ambiguous:p1"):
        a.recover_proposal("p1", v)

    assert _load(f1).get("cleanup_pending") is True
    assert scoped_bak.read_bytes() == scoped_before
    assert legacy_bak.read_bytes() == b"keep-legacy-backup"


def test_w2_independent_numbered_orphan_stays_preserved_separately(tmp_path):
    """An independent numbered orphan txn/<id>.a1/ does not block scoped p1.a2 recovery and survives."""
    v, k, p = _start(tmp_path)
    f1 = _fail(v, p)
    saved_a1 = tmp_path / "saved_a1"
    shutil.copytree(k / "txn" / "p1.a1", saved_a1)
    assert a.recover_proposal("p1", v).status == "rolled_back"

    page = v / "wiki" / "LOG.md"
    page.write_bytes(b"# Log\nUser addition\n")
    _fail(v, p)
    f1.unlink()
    shutil.copytree(saved_a1, k / "txn" / "p1.a1")

    res = a.recover_proposal("p1", v)
    assert res.status == "rolled_back" and res.cleanup_pending is False
    assert page.read_bytes() == b"# Log\nUser addition\n"
    assert not (k / "txn" / "p1.a2").exists()
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    open_after = audit.find_open_transaction(v)
    assert open_after is not None and open_after["status"] == "orphan" and open_after["proposal_id"] == "p1.a1"
