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


@pytest.mark.parametrize("case", ["same", "different"])
@pytest.mark.parametrize("driver", ["library", "cli"])
def test_l1_l2_inverted_stale_with_and_without_user_edit(tmp_path, case, driver, capsys):
    """Inverted test_stale_with_and_without_user_edit: identical retry never deletes retry backup."""
    v = _seed(tmp_path / f"{case}-{driver}")
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    page = v / "wiki" / "LOG.md"
    a1_before = b"# Log\n"
    a1_after = b"# Log\n2026-04-18: hello\n"
    if case == "same":
        a2_before = a1_before
        a2_after = a1_after
    else:
        a2_before = b"# Log\nUser edit\n"
        a2_after = b"# Log\nUser edit\n2026-04-18: hello\n"

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(a2_before)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(a2_after)
    page.write_bytes(a2_after)

    a1_path = k / "audit" / "p1.a1.json"
    a2_path = k / "audit" / "p1.a2.json"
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
    a1_current = a1_path.read_bytes()
    _write_v061_audit(
        a2_path,
        proposal_id="p1",
        attempt=2,
        status="pending",
        source=p["source"],
        before=a2_before,
        after=a2_after,
    )
    a2_held = a2_path.read_bytes()
    a2_path.unlink()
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

    if driver == "library":
        with pytest.raises(a.ValidateInputError) as exc_info:
            a.recover_proposal("p1", v)
        msg = str(exc_info.value)
        assert "legacy_txn_ownership_unproven:p1" in msg
        assert "docs/recovery.md" in msg
    else:
        rc = cli.main(["recover", "p1", "--vault", str(v)])
        err = capsys.readouterr().err
        assert rc == 2
        assert "legacy_txn_ownership_unproven:p1" in err
        assert "docs/recovery.md" in err

    # Retry evidence, cleanup marker, and live page all survive intact
    assert (txn_dir / "backup" / "wiki" / "LOG.md").read_bytes() == a2_before
    assert (txn_dir / "new" / "wiki" / "LOG.md").read_bytes() == a2_after
    assert _load(a1_path).get("cleanup_pending") is True
    assert page.read_bytes() == a2_after

    # Once current audits arrive, recovery rolls back attempt 2 and quarantines txn/p1 intact
    a1_path.write_bytes(a1_current)
    a2_path.write_bytes(a2_held)
    if driver == "library":
        res = a.recover_proposal("p1", v)
        assert res.status == "rolled_back" and res.cleanup_pending is False
    else:
        assert cli.main(["recover", "p1", "--vault", str(v)]) == 0
    assert page.read_bytes() == a2_before
    assert not txn_dir.exists()
    quarantined = k / "legacy-quarantine" / "p1.1"
    assert (quarantined / "backup" / "wiki" / "LOG.md").read_bytes() == a2_before
    assert (quarantined / "new" / "wiki" / "LOG.md").read_bytes() == a2_after
    assert audit.find_open_transaction(v) is None


def test_l1_quarantine_preserves_evidence_increments_n_fsyncs_and_checked_as_namespace(tmp_path):
    """L1: legacy bare terminal cleanup quarantines intact, increments n, fsyncs both parents, and is not open."""
    from octopus_kb_compound import resolver

    v, k, p = _start(tmp_path)
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    txn_dir = k / "txn" / "p1"
    a1_path = k / "audit" / "p1.a1.json"

    def _plant_bare(status: str, *, conflicts: list[dict[str, str]] | None = None) -> None:
        (txn_dir / "backup" / "wiki").mkdir(parents=True)
        (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
        (txn_dir / "new" / "wiki").mkdir(parents=True)
        (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after)
        _write_v061_audit(
            a1_path,
            proposal_id="p1",
            attempt=1,
            status=status,
            source=p["source"],
            before=before,
            after=after,
            cleanup_pending=True,
            conflicts=conflicts,
        )

    # 1. Applied terminal cleanup -> legacy-quarantine/p1.1 (fsyncs both parents)
    (v / "wiki" / "LOG.md").write_bytes(after)
    _plant_bare("applied")
    fsynced: list[Path] = []
    real_fsync = txn.fsync_dir

    def spy_fsync(directory: Path) -> None:
        fsynced.append(Path(directory).resolve())
        real_fsync(directory)

    with patch.object(txn, "fsync_dir", spy_fsync):
        res1 = a.recover_proposal("p1", v)
    assert res1.status == "already_applied" and res1.cleanup_pending is False
    assert not txn_dir.exists()
    q1 = k / "legacy-quarantine" / "p1.1"
    assert (q1 / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert (q1 / "new" / "wiki" / "LOG.md").read_bytes() == after
    assert (k / "legacy-quarantine").resolve() in fsynced
    assert (k / "txn").resolve() in fsynced

    # 2. Rolled-back terminal cleanup -> increments to legacy-quarantine/p1.2
    (v / "wiki" / "LOG.md").write_bytes(before)
    _plant_bare("rolled_back")
    res2 = a.recover_proposal("p1", v)
    assert res2.status == "already_rolled_back" and res2.cleanup_pending is False
    q2 = k / "legacy-quarantine" / "p1.2"
    assert (q2 / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert (q2 / "new" / "wiki" / "LOG.md").read_bytes() == after

    # 3. Conflict terminal cleanup -> quarantines WHOLE folder to p1.3 (neither new/ nor backup/ deleted)
    (v / "wiki" / "LOG.md").write_bytes(b"# Log\nUser conflict\n")
    _plant_bare("rolled_back_with_conflicts", conflicts=[{"path": "wiki/LOG.md", "reason": "changed_since_txn"}])
    res3 = a.recover_proposal("p1", v)
    assert res3.status == "rolled_back_with_conflicts" and res3.cleanup_pending is False
    q3 = k / "legacy-quarantine" / "p1.3"
    assert (q3 / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert (q3 / "new" / "wiki" / "LOG.md").read_bytes() == after

    # 4. legacy-quarantine/ is ignored by open-txn scan and allows normal scoped applies (which still delete)
    assert audit.find_open_transaction(v) is None
    p2 = dict(p, id="p2")
    _fail(v, p2)
    assert a.recover_proposal("p2", v).status == "rolled_back"
    assert not (k / "txn" / "p2.a1").exists()
    assert not (k / "legacy-quarantine" / "p2.1").exists()

    # 5. check_control_tree treats legacy-quarantine/ like other writable namespaces
    outside = tmp_path / "outside"
    outside.mkdir()
    (q1 / "evil_link").symlink_to(outside)
    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe"):
        resolver.check_control_tree(v)


@pytest.mark.parametrize("mode", ["same_hash_new_inode", "same_inode_edited_bytes", "unrelated_new_file"])
def test_l2_stale_rollback_created_page_check_inode_and_hash(tmp_path, mode):
    """L2: legacy rolled-back cleanup refuses if created page exists with recorded inode or after-hash."""
    v = _seed(tmp_path / mode)
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    rel = "wiki/New.md"
    staged_bytes = b"---\ntitle: New\n---\nbody\n"
    after_sha = _sha256(staged_bytes)

    target = v / rel
    target.write_bytes(staged_bytes)
    orig_st = target.stat()

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup").mkdir(parents=True)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / rel).write_bytes(staged_bytes)

    a1_path = k / "audit" / "p1.a1.json"
    a1_path.parent.mkdir(parents=True, exist_ok=True)
    a1_path.write_text(
        json.dumps(
            {
                "proposal_id": "p1",
                "attempt": 1,
                "status": "rolled_back",
                "cleanup_pending": True,
                "created_at": "2026-12-16T20:16:01Z",
                "source": p["source"],
                "applied_pages": [rel],
                "created": [rel],
                "modified": [],
                "staging_path": ".octopus-kb/txn/p1",
                "file_hashes": {rel: {"before_sha256": None, "after_sha256": after_sha}},
                "created_inodes": {rel: {"st_dev": orig_st.st_dev, "st_ino": orig_st.st_ino}},
            }
        ),
        encoding="utf-8",
    )

    if mode == "same_hash_new_inode":
        # Replace with a fresh file (new inode, same after-hash) -> simulates identical retry
        other = tmp_path / "fresh.md"
        other.write_bytes(staged_bytes)
        other.replace(target)
        assert target.stat().st_ino != orig_st.st_ino
    elif mode == "same_inode_edited_bytes":
        # Overwrite in place so inode stays identical while bytes differ
        with open(target, "wb") as handle:
            handle.write(b"---\ntitle: New\n---\nuser edit\n")
        assert target.stat().st_ino == orig_st.st_ino
    else:
        other = tmp_path / "user_new.md"
        other.write_bytes(b"---\ntitle: User\n---\ndifferent\n")
        other.replace(target)
        assert target.stat().st_ino != orig_st.st_ino

    if mode in ("same_hash_new_inode", "same_inode_edited_bytes"):
        with pytest.raises(a.ValidateInputError) as exc_info:
            a.recover_proposal("p1", v)
        msg = str(exc_info.value)
        assert "legacy_txn_ownership_unproven:p1" in msg
        assert "docs/recovery.md" in msg
        assert (txn_dir / "new" / rel).read_bytes() == staged_bytes
        assert _load(a1_path).get("cleanup_pending") is True
    else:
        res = a.recover_proposal("p1", v)
        assert res.status == "already_rolled_back" and res.cleanup_pending is False
        assert not txn_dir.exists()
        assert (k / "legacy-quarantine" / "p1.1" / "new" / rel).read_bytes() == staged_bytes
        assert target.read_bytes() == b"---\ntitle: User\n---\ndifferent\n"


def test_l3_missing_backup_with_quarantine_names_quarantine_path_and_guide(tmp_path, capsys):
    """L3: missing backup while legacy-quarantine/<id>.* exists refuses naming the quarantine path and guide."""
    # Case A: legacy identical retry where user edited page -> L1 quarantines txn/p1 -> a2 arrives -> L3/L4 refuses naming quarantine
    v, k, p = _start(tmp_path / "legacy_quarantined")
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after)

    a1_path = k / "audit" / "p1.a1.json"
    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="rolled_back",
        source=p["source"],
        before=before,
        after=after,
        cleanup_pending=True,
    )
    # Live page has a user edit (not after_sha), so stale cleanup quarantines instead of deleting
    (v / "wiki" / "LOG.md").write_bytes(b"# Log\nUser edited after crash\n")
    res1 = a.recover_proposal("p1", v)
    assert res1.status == "already_rolled_back" and res1.cleanup_pending is False
    q1 = k / "legacy-quarantine" / "p1.1"
    assert (q1 / "backup" / "wiki" / "LOG.md").read_bytes() == before

    # Now attempt 2's pending audit arrives (pointing at bare txn/p1 which was quarantined)
    _write_v061_audit(
        k / "audit" / "p1.a2.json",
        proposal_id="p1",
        attempt=2,
        status="pending",
        source=p["source"],
        before=before,
        after=after,
    )
    (v / "wiki" / "LOG.md").write_bytes(after)
    with pytest.raises(a.ValidateInputError) as exc_info:
        a.recover_proposal("p1", v)
    msg = str(exc_info.value)
    assert "legacy_txn_evidence_missing:p1" in msg
    assert ".octopus-kb/legacy-quarantine/p1.1" in msg
    assert "docs/recovery.md" in msg
    assert (v / "wiki" / "LOG.md").read_bytes() == after
    assert (q1 / "backup" / "wiki" / "LOG.md").read_bytes() == before

    # Case B: scoped pending attempt missing its backup while legacy-quarantine/p1.1 exists
    v2, k2, p2 = _start(tmp_path / "scoped_with_quarantine")
    _fail(v2, p2)
    (k2 / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").unlink()
    q_scoped = k2 / "legacy-quarantine" / "p1.1" / "backup" / "wiki"
    q_scoped.mkdir(parents=True)
    (q_scoped / "LOG.md").write_bytes(b"# Log\n")

    rec = a.recover_proposal("p1", v2)
    assert rec.status == "recovery_refused"
    assert rec.message is not None
    assert "backup_missing_or_corrupt" in rec.message
    assert ".octopus-kb/legacy-quarantine/p1.1" in rec.message
    assert "docs/recovery.md" in rec.message

    rc = cli.main(["recover", "p1", "--vault", str(v2)])
    out = capsys.readouterr().out
    assert rc == 1
    assert ".octopus-kb/legacy-quarantine/p1.1" in out
    assert "docs/recovery.md" in out


@pytest.mark.parametrize("kind", ["create", "modified"])
@pytest.mark.parametrize("driver", ["library", "cli"])
def test_l4_inverted_entire_pending_tree_missing_refuses_without_mutating_pages(tmp_path, kind, driver, capsys):
    """Inverted test_entire_pending_tree_missing_create (+ modified): missing pending bare folder refuses."""
    v = _seed(tmp_path / f"{kind}-{driver}")
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    a1_path = k / "audit" / "p1.a1.json"
    a1_path.parent.mkdir(parents=True, exist_ok=True)

    if kind == "create":
        rel = "wiki/New.md"
        page = v / rel
        staged = b"---\ntitle: New\n---\nbody\n"
        page.write_bytes(staged)
        st = page.stat()
        a1_path.write_text(
            json.dumps(
                {
                    "proposal_id": "p1",
                    "attempt": 1,
                    "status": "pending",
                    "created_at": "2026-12-16T20:16:01Z",
                    "source": p["source"],
                    "applied_pages": [rel],
                    "created": [rel],
                    "modified": [],
                    "staging_path": ".octopus-kb/txn/p1",
                    "file_hashes": {rel: {"before_sha256": None, "after_sha256": _sha256(staged)}},
                    "created_inodes": {rel: {"st_dev": st.st_dev, "st_ino": st.st_ino}},
                }
            ),
            encoding="utf-8",
        )
        expected_bytes = staged
    else:
        page = v / "wiki" / "LOG.md"
        before = b"# Log\n"
        after = b"# Log\n2026-04-18: hello\n"
        page.write_bytes(after)
        _write_v061_audit(
            a1_path,
            proposal_id="p1",
            attempt=1,
            status="pending",
            source=p["source"],
            before=before,
            after=after,
        )
        expected_bytes = after

    # Whole .octopus-kb/txn/p1 folder is missing
    assert not (k / "txn" / "p1").exists()
    if driver == "library":
        with pytest.raises(a.ValidateInputError) as exc_info:
            a.recover_proposal("p1", v)
        msg = str(exc_info.value)
        assert "legacy_txn_evidence_missing:p1" in msg
        assert "docs/recovery.md" in msg
    else:
        rc = cli.main(["recover", "p1", "--vault", str(v)])
        err = capsys.readouterr().err
        assert rc == 2
        assert "legacy_txn_evidence_missing:p1" in err
        assert "docs/recovery.md" in err

    assert page.read_bytes() == expected_bytes
    assert _load(a1_path)["status"] == "pending"


@pytest.mark.parametrize("term_status", ["applied", "rolled_back"])
def test_l4_terminal_legacy_audit_with_missing_folder_still_clears_marker(tmp_path, term_status):
    """L4 control: terminal legacy bare audit whose folder was already removed still clears cleanup_pending."""
    v, k, p = _start(tmp_path / term_status)
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    (v / "wiki" / "LOG.md").write_bytes(after if term_status == "applied" else before)
    a1_path = k / "audit" / "p1.a1.json"
    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status=term_status,
        source=p["source"],
        before=before,
        after=after,
        cleanup_pending=True,
    )
    assert not (k / "txn" / "p1").exists()

    res = a.recover_proposal("p1", v)
    assert res.cleanup_pending is False
    assert _load(a1_path).get("cleanup_pending") is None
    assert audit.find_open_transaction(v) is None


def test_l6_all_legacy_orphan_refusals_point_to_recovery_guide(tmp_path):
    """Every refusal message for legacy, orphan, or quarantine cases points to docs/recovery.md."""
    from octopus_kb_compound import inbox

    # 1. Orphan via require_no_open_transaction, recover, write_pending, inbox.review_inbox
    v1, k1, p1 = _start(tmp_path / "orphan")
    (k1 / "txn" / "p1.a1" / "backup").mkdir(parents=True)
    for fn in (
        lambda: a.apply_proposal(v1, p1),
        lambda: a.recover_proposal("p1", v1),
        lambda: audit.write_pending(v1, "p2", {"created": [], "modified": [], "staging_path": ".octopus-kb/txn/p2.a1"}, p1["source"]),
    ):
        with pytest.raises(a.ValidateInputError) as exc_info:
            fn()
        assert "orphan_transaction:p1.a1" in str(exc_info.value)
        assert "docs/recovery.md" in str(exc_info.value)
    rev1 = inbox.review_inbox(v1, "p2")
    assert "orphan_transaction:p1.a1" in rev1["message"]
    assert "docs/recovery.md" in rev1["message"]

    # 2. Legacy ambiguous via apply, recover, write_pending, inbox.review_inbox
    v2, k2, p2 = _start(tmp_path / "ambig")
    _fail(v2, p2)
    assert a.recover_proposal("p1", v2).status == "rolled_back"
    (k2 / "txn" / "p1" / "backup").mkdir(parents=True)
    for fn in (
        lambda: a.apply_proposal(v2, dict(p2, id="p2")),
        lambda: a.recover_proposal("p1", v2),
        lambda: audit.write_pending(v2, "p2", {"created": [], "modified": [], "staging_path": ".octopus-kb/txn/p2.a1"}, p2["source"]),
    ):
        with pytest.raises(a.ValidateInputError) as exc_info:
            fn()
        assert "legacy_txn_ambiguous:p1" in str(exc_info.value)
        assert "docs/recovery.md" in str(exc_info.value)
    rev2 = inbox.review_inbox(v2, "p2")
    assert "legacy_txn_ambiguous:p1" in rev2["message"]
    assert "docs/recovery.md" in rev2["message"]


@pytest.mark.parametrize("driver", ["library", "cli"])
@pytest.mark.parametrize("logged_attempt", [2, 1, None])
def test_n1_inverted_older_pending_vs_logged_commit(tmp_path, driver, logged_attempt, capsys):
    """N1 (inverted test_older_pending_vs_logged_commit): refuse pending bare recovery when apply-log has applied >= attempt."""
    v = _seed(tmp_path / f"{driver}-{logged_attempt}")
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    page = v / "wiki" / "LOG.md"
    before = b"# Log\n"
    committed = b"# Log\n2026-04-18: hello\n"
    page.write_bytes(committed)

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(committed)

    a1_path = k / "audit" / "p1.a1.json"
    a2_path = k / "audit" / "p1.a2.json"
    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="pending",
        source=p["source"],
        before=before,
        after=committed,
    )
    a1_pending_bytes = a1_path.read_bytes()

    log_entry: dict[str, object] = {
        "authority": {"kind": "unledgered"},
        "outcome": "applied",
        "proposal_id": "p1",
    }
    if logged_attempt is not None:
        log_entry["attempt"] = logged_attempt
    (k / "apply-log.jsonl").write_text(json.dumps(log_entry, sort_keys=True) + "\n", encoding="utf-8")
    expected_att = 1 if logged_attempt is None else logged_attempt

    if driver == "library":
        with pytest.raises(a.ValidateInputError) as exc_info:
            a.recover_proposal("p1", v)
        msg = str(exc_info.value)
    else:
        rc = cli.main(["recover", "p1", "--vault", str(v)])
        msg = capsys.readouterr().err
        assert rc == 2

    assert f"legacy_txn_superseded:p1@a{expected_att}" in msg
    assert "docs/recovery.md" in msg
    assert "let replicas finish syncing, then recover again" in msg
    assert page.read_bytes() == committed
    assert (txn_dir / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert (txn_dir / "new" / "wiki" / "LOG.md").read_bytes() == committed
    assert a1_path.read_bytes() == a1_pending_bytes
    assert not (k / "legacy-quarantine").exists()

    # Once sync finishes and current audits arrive, recovery sees applied and preserves committed page bytes
    if logged_attempt == 2:
        _write_v061_audit(
            a1_path,
            proposal_id="p1",
            attempt=1,
            status="rolled_back",
            source=p["source"],
            before=before,
            after=committed,
            cleanup_pending=False,
        )
        _write_v061_audit(
            a2_path,
            proposal_id="p1",
            attempt=2,
            status="applied",
            source=p["source"],
            before=before,
            after=committed,
            cleanup_pending=True,
        )
        rec = a.recover_proposal("p1", v)
        assert rec.status == "already_applied" and rec.cleanup_pending is False
        assert page.read_bytes() == committed
        assert not txn_dir.exists()
        assert (k / "legacy-quarantine" / "p1.1" / "backup" / "wiki" / "LOG.md").read_bytes() == before
        assert audit.find_open_transaction(v) is None


@pytest.mark.parametrize("corrupt_bytes", [b'{"proposal_id":"p1","outcome":"applied"', b'{"proposal_id":"p1"}\r\n'])
def test_n1_pending_legacy_torn_apply_log_refuses_without_mutating(tmp_path, corrupt_bytes):
    """N1: torn apply-log.jsonl refuses pending legacy recovery with apply_log_torn and mutates nothing."""
    v, k, p = _start(tmp_path)
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    page = v / "wiki" / "LOG.md"
    page.write_bytes(after)

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after)
    a1_path = k / "audit" / "p1.a1.json"
    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="pending",
        source=p["source"],
        before=before,
        after=after,
    )
    (k / "apply-log.jsonl").write_bytes(corrupt_bytes)

    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_torn"):
        a.recover_proposal("p1", v)
    assert page.read_bytes() == after
    assert _load(a1_path)["status"] == "pending"
    assert (txn_dir / "backup" / "wiki" / "LOG.md").read_bytes() == before


def test_n1_ordinary_v061_pending_recovery_without_later_applied_log_still_rolls_back(tmp_path):
    """N1 control: ordinary v0.6.1 pending legacy recovery with no applied record for same id still rolls back."""
    v, k, p = _start(tmp_path)
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    page = v / "wiki" / "LOG.md"
    page.write_bytes(after)

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after)
    _write_v061_audit(
        k / "audit" / "p1.a1.json",
        proposal_id="p1",
        attempt=1,
        status="pending",
        source=p["source"],
        before=before,
        after=after,
    )
    # Apply log has an unrelated applied proposal and a non-applied record for p1
    rows = [
        json.dumps({"authority": {"kind": "unledgered"}, "outcome": "applied", "proposal_id": "p0", "attempt": 2}),
        json.dumps({"authority": {"kind": "unledgered"}, "outcome": "rejected", "proposal_id": "p1", "attempt": 2}),
    ]
    (k / "apply-log.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")

    rec = a.recover_proposal("p1", v)
    assert rec.status == "rolled_back" and rec.cleanup_pending is False
    assert page.read_bytes() == before
    assert not txn_dir.exists()
    assert (k / "legacy-quarantine" / "p1.1" / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert audit.find_open_transaction(v) is None


@pytest.mark.parametrize("driver", ["library", "cli"])
def test_n2_inverted_noop_alias_terminal_and_recovery(tmp_path, driver, capsys):
    """N2 (inverted test_noop_terminal & test_previous_revision[alias]): no-op modified page (before==after) unblocks vault."""
    from octopus_kb_compound.adapters.obsidian.store import safe_add_alias_render

    v = _seed(tmp_path / driver)
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    page = v / "wiki" / "concepts" / "Topic.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    doc = (
        '---\ntitle: "Topic"\ntype: concept\nlang: en\nrole: concept\n'
        'layer: wiki\nsource_of_truth: canonical\ntags: []\nsummary: "s"\n---\n'
    )
    text = safe_add_alias_render(doc, "topic-alias")
    assert text == safe_add_alias_render(text, "topic-alias")
    page_bytes = text.encode("utf-8")
    page.write_bytes(page_bytes)
    digest = _sha256(page_bytes)

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki" / "concepts").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "concepts" / "Topic.md").write_bytes(page_bytes)
    (txn_dir / "new" / "wiki" / "concepts").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "concepts" / "Topic.md").write_bytes(page_bytes)

    a1_path = k / "audit" / "p1.a1.json"
    a1_path.parent.mkdir(parents=True, exist_ok=True)
    a1_path.write_text(
        json.dumps(
            {
                "proposal_id": "p1",
                "attempt": 1,
                "status": "pending",
                "created_at": "2026-12-16T20:16:01Z",
                "source": p["source"],
                "applied_pages": ["wiki/concepts/Topic.md"],
                "created": [],
                "modified": ["wiki/concepts/Topic.md"],
                "staging_path": ".octopus-kb/txn/p1",
                "file_hashes": {
                    "wiki/concepts/Topic.md": {
                        "before_sha256": digest,
                        "after_sha256": digest,
                    }
                },
                "created_inodes": {},
            }
        ),
        encoding="utf-8",
    )

    if driver == "library":
        res = a.recover_proposal("p1", v)
        assert res.status == "rolled_back" and res.cleanup_pending is False
    else:
        rc = cli.main(["recover", "p1", "--vault", str(v)])
        out = capsys.readouterr()
        assert rc == 0, (out.out, out.err)
        assert "rolled_back" in out.out

    assert page.read_bytes() == page_bytes
    assert not txn_dir.exists()
    assert (k / "legacy-quarantine" / "p1.1" / "backup" / "wiki" / "concepts" / "Topic.md").read_bytes() == page_bytes
    assert not _load(a1_path).get("cleanup_pending")
    assert audit.find_open_transaction(v) is None
    assert a.apply_proposal(v, _append_log_proposal("other")).status == "applied"


@pytest.mark.parametrize("extra_kind", ["real_modified", "created"])
def test_n2_noop_alongside_real_change_or_create_still_refuses_stale_cleanup(tmp_path, extra_kind):
    """N2 control: skipping no-op modified page still checks real changes and created pages in L2."""
    v = _seed(tmp_path / extra_kind)
    k = v / ".octopus-kb"
    p = _append_log_proposal()

    noop_rel = "wiki/INDEX.md"
    noop_bytes = (v / noop_rel).read_bytes()
    noop_sha = _sha256(noop_bytes)

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / noop_rel).write_bytes(noop_bytes)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / noop_rel).write_bytes(noop_bytes)

    file_hashes: dict[str, dict[str, str | None]] = {
        noop_rel: {"before_sha256": noop_sha, "after_sha256": noop_sha}
    }
    created: list[str] = []
    modified: list[str] = [noop_rel]
    created_inodes: dict[str, dict[str, int]] = {}

    if extra_kind == "real_modified":
        real_rel = "wiki/LOG.md"
        before = b"# Log\n"
        after = b"# Log\n2026-04-18: hello\n"
        (v / real_rel).write_bytes(after)
        (txn_dir / "backup" / real_rel).write_bytes(before)
        (txn_dir / "new" / real_rel).write_bytes(after)
        modified.append(real_rel)
        file_hashes[real_rel] = {"before_sha256": _sha256(before), "after_sha256": _sha256(after)}
        expected_detail = "live_page_matches_after_hash:wiki/LOG.md"
    else:
        created_rel = "wiki/New.md"
        created_bytes = b"---\ntitle: New\n---\nbody\n"
        (v / created_rel).write_bytes(created_bytes)
        st = (v / created_rel).stat()
        (txn_dir / "new" / created_rel).write_bytes(created_bytes)
        created.append(created_rel)
        file_hashes[created_rel] = {"before_sha256": None, "after_sha256": _sha256(created_bytes)}
        created_inodes[created_rel] = {"st_dev": st.st_dev, "st_ino": st.st_ino}
        expected_detail = "created_page_still_live:wiki/New.md"

    a1_path = k / "audit" / "p1.a1.json"
    a1_path.parent.mkdir(parents=True, exist_ok=True)
    a1_path.write_text(
        json.dumps(
            {
                "proposal_id": "p1",
                "attempt": 1,
                "status": "rolled_back",
                "cleanup_pending": True,
                "created_at": "2026-12-16T20:16:01Z",
                "source": p["source"],
                "applied_pages": [*modified, *created],
                "created": created,
                "modified": modified,
                "staging_path": ".octopus-kb/txn/p1",
                "file_hashes": file_hashes,
                "created_inodes": created_inodes,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(a.ValidateInputError) as exc_info:
        a.recover_proposal("p1", v)
    msg = str(exc_info.value)
    assert "legacy_txn_ownership_unproven:p1" in msg
    assert expected_detail in msg
    assert "docs/recovery.md" in msg
    assert txn_dir.exists()
    assert _load(a1_path).get("cleanup_pending") is True


@pytest.mark.parametrize("parent", ["txn", "legacy-quarantine"])
def test_n3_inverted_retry_dir_sync_resyncs_both_parents_and_keeps_marker_on_error(tmp_path, parent):
    """N3 (inverted test_retry_dir_sync): retries re-fsync both txn/ and legacy-quarantine/ and keep marker on EIO."""
    import errno as _errno

    v = _seed(tmp_path / parent)
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    (v / "wiki" / "LOG.md").write_bytes(before)

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after)

    a1_path = k / "audit" / "p1.a1.json"
    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="rolled_back",
        source=p["source"],
        before=before,
        after=after,
        cleanup_pending=True,
    )

    q = k / "legacy-quarantine" / "p1.1"
    real_sync = txn.fsync_dir
    events: list[str] = []
    fail_active = True

    def fault(directory: Path) -> None:
        if q.exists() and directory.name in ("txn", "legacy-quarantine"):
            events.append(directory.name)
            if fail_active and directory.name == parent:
                raise OSError(_errno.EIO, "unavailable")
        real_sync(directory)

    with patch.object(txn, "fsync_dir", fault):
        # Attempt 1: renames txn/p1 -> legacy-quarantine/p1.1, hits EIO -> keeps cleanup_pending
        r1 = a.recover_proposal("p1", v)
        assert r1.cleanup_pending is True
        assert parent in events
        assert not txn_dir.exists() and (q / "backup" / "wiki" / "LOG.md").read_bytes() == before
        assert _load(a1_path).get("cleanup_pending") is True

        # Attempt 2 while error persists: re-issues fsync, still fails -> marker MUST stay set
        events.clear()
        r2 = a.recover_proposal("p1", v)
        assert r2.cleanup_pending is True
        assert parent in events
        assert _load(a1_path).get("cleanup_pending") is True

        # Attempt 3 after error clears: re-fsyncs BOTH txn/ and legacy-quarantine/ before clearing marker
        fail_active = False
        events.clear()
        r3 = a.recover_proposal("p1", v)
        assert r3.cleanup_pending is False
        assert "txn" in events and "legacy-quarantine" in events
        assert not _load(a1_path).get("cleanup_pending")

    assert (q / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert audit.find_open_transaction(v) is None


def test_n3_inverted_exit_after_rename_resyncs_both_parent_fds(tmp_path):
    """N3 (inverted test_real_exit_after_rename): retry after rename-without-fsync fsyncs both dir inodes via os.fsync."""
    import os as _os
    import stat as _stat

    v, k, p = _start(tmp_path)
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    (v / "wiki" / "LOG.md").write_bytes(before)

    # Simulate state immediately after os.rename(txn/p1, legacy-quarantine/p1.1) before either parent fsync
    (k / "txn").mkdir(parents=True, exist_ok=True)
    q = k / "legacy-quarantine" / "p1.1"
    (q / "backup" / "wiki").mkdir(parents=True)
    (q / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (q / "new" / "wiki").mkdir(parents=True)
    (q / "new" / "wiki" / "LOG.md").write_bytes(after)

    a1_path = k / "audit" / "p1.a1.json"
    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="rolled_back",
        source=p["source"],
        before=before,
        after=after,
        cleanup_pending=True,
    )

    real_fsync = _os.fsync
    synced_dir_inodes: list[int] = []

    def track(fd: int) -> None:
        st = _os.fstat(fd)
        if _stat.S_ISDIR(st.st_mode):
            synced_dir_inodes.append(st.st_ino)
        return real_fsync(fd)

    with patch.object(_os, "fsync", track):
        res = a.recover_proposal("p1", v)

    assert res.cleanup_pending is False
    assert not _load(a1_path).get("cleanup_pending")
    assert (k / "legacy-quarantine").stat().st_ino in synced_dir_inodes
    assert (k / "txn").stat().st_ino in synced_dir_inodes
    assert (q / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert audit.find_open_transaction(v) is None


@pytest.mark.parametrize("kind", ["hard", "nested_hard", "sym", "fifo", "hints"])
def test_n6_inverted_quarantine_hints_and_control_tree_checks(tmp_path, kind, capsys):
    """N6 (inverted test_quarantine[hard,sym,fifo,hints]): positive-numbered candidate dirs, recovery guide pointers, hardlink refusal."""
    import os as _os

    v = _seed(tmp_path / kind)
    k = v / ".octopus-kb"
    p = _append_log_proposal()
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    (v / "wiki" / "LOG.md").write_bytes(after if kind == "hints" else before)

    txn_dir = k / "txn" / "p1"
    (txn_dir / "backup" / "wiki").mkdir(parents=True)
    (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
    (txn_dir / "new" / "wiki").mkdir(parents=True)
    (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after)

    a1_path = k / "audit" / "p1.a1.json"
    _write_v061_audit(
        a1_path,
        proposal_id="p1",
        attempt=1,
        status="pending" if kind == "hints" else "rolled_back",
        source=p["source"],
        before=before,
        after=after,
        cleanup_pending=(kind != "hints"),
    )
    orig_audit = a1_path.read_bytes()

    q = k / "legacy-quarantine"
    q.mkdir(parents=True, exist_ok=True)
    other = tmp_path / f"external-{kind}"
    other.write_text("untouched", encoding="utf-8")

    if kind == "hints":
        txn_dir.rename(tmp_path / "copyold")
        (q / "p1.notes").write_text("not evidence", encoding="utf-8")
        (q / "p1.0").mkdir()
        (q / "p1.01").mkdir()
        (q / "p1.2").write_text("not a folder", encoding="utf-8")
        (q / "p1.3").mkdir()
        rc = cli.main(["recover", "p1", "--vault", str(v)])
        err = capsys.readouterr().err
        assert rc == 2
        assert "legacy_txn_evidence_missing:p1" in err
        assert "docs/recovery.md" in err
        assert "candidate" in err.lower()
        assert ".octopus-kb/legacy-quarantine/p1.3" in err
        for bogus in ("p1.notes", "p1.0", "p1.01", "p1.2"):
            assert bogus not in err, err
        # Also verify missing-backup annotation labels positive-numbered dirs as candidate and ignores non-dirs/zero
        v2, k2, p2 = _start(tmp_path / "hints-scoped")
        _fail(v2, p2)
        (k2 / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").unlink()
        q2 = k2 / "legacy-quarantine"
        q2.mkdir(parents=True, exist_ok=True)
        (q2 / "p1.0").mkdir()
        (q2 / "p1.2").write_text("file", encoding="utf-8")
        (q2 / "p1.4").mkdir()
        rec2 = a.recover_proposal("p1", v2)
        assert rec2.status == "recovery_refused" and rec2.message is not None
        assert "candidate" in rec2.message.lower()
        assert ".octopus-kb/legacy-quarantine/p1.4" in rec2.message
        assert "p1.0" not in rec2.message and "p1.2" not in rec2.message
        assert "docs/recovery.md" in rec2.message
        return

    slot = q / "P1.1"
    if kind == "hard":
        _os.link(other, slot)
    elif kind == "nested_hard":
        slot.mkdir()
        _os.link(other, slot / "nested.md")
    elif kind == "sym":
        slot.symlink_to(other)
    elif kind == "fifo":
        _os.mkfifo(slot)

    rc = cli.main(["recover", "p1", "--vault", str(v)])
    err = capsys.readouterr().err
    assert rc == 2
    assert "control_tree_unsafe" in err
    assert "docs/recovery.md" in err
    if kind in ("hard", "nested_hard"):
        assert ":hardlink" in err
    assert (txn_dir / "backup" / "wiki" / "LOG.md").read_bytes() == before
    assert a1_path.read_bytes() == orig_audit
    assert other.read_text(encoding="utf-8") == "untouched"
