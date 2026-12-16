"""T4 RED-first tests: v0.6.2 recovery carry-overs (should-fix 2 and should-fix 3)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound.cli import main as cli_main
from tests.test_apply import _seed


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snap_vault(vault: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(vault).as_posix(): (p.read_bytes() if p.is_file() else None)
        for p in sorted(vault.rglob("*"))
        if not p.relative_to(vault).as_posix().startswith(".octopus-kb/locks")
    }


def _seed_legacy_pending_a1(
    tmp_path: Path,
    *,
    with_txn_folder: bool = True,
    live_bytes: bytes | None = None,
) -> tuple[Path, Path, Path, bytes, bytes]:
    v = _seed(tmp_path)
    k = v / ".octopus-kb"
    before = b"# Log\n"
    after = b"# Log\n2026-04-18: hello\n"
    page = v / "wiki" / "LOG.md"
    page.write_bytes(after if live_bytes is None else live_bytes)

    if with_txn_folder:
        txn_dir = k / "txn" / "p1"
        (txn_dir / "backup" / "wiki").mkdir(parents=True)
        (txn_dir / "new" / "wiki").mkdir(parents=True)
        (txn_dir / "backup" / "wiki" / "LOG.md").write_bytes(before)
        (txn_dir / "new" / "wiki" / "LOG.md").write_bytes(after)

    a1_path = k / "audit" / "p1.a1.json"
    a1_path.parent.mkdir(parents=True, exist_ok=True)
    a1_record = {
        "proposal_id": "p1",
        "attempt": 1,
        "status": "pending",
        "staging_path": ".octopus-kb/txn/p1",
        "modified": ["wiki/LOG.md"],
        "created": [],
        "file_hashes": {
            "wiki/LOG.md": {
                "before_sha256": _sha256(before),
                "after_sha256": _sha256(after),
            }
        },
        "created_inodes": {},
    }
    a1_path.write_text(json.dumps(a1_record), encoding="utf-8")
    return v, k, a1_path, before, after


@pytest.mark.parametrize("later_status", ["rolled_back", "rolled_back_with_conflicts"])
@pytest.mark.parametrize("state", ["normal", "changed", "editor", "missing"])
def test_t4_sf2_pending_legacy_refuses_when_later_closed_attempt_visible(
    tmp_path: Path,
    later_status: str,
    state: str,
    capsys,
):
    before_bytes = b"# Log\n"
    after_bytes = b"# Log\n2026-04-18: hello\n"
    live = {
        "normal": before_bytes,
        "changed": b"# Log\nUser change\n",
        "editor": after_bytes,
        "missing": before_bytes,
    }[state]
    v, k, a1_path, _, _ = _seed_legacy_pending_a1(
        tmp_path,
        with_txn_folder=(state != "missing"),
        live_bytes=live,
    )
    a1_data = json.loads(a1_path.read_text(encoding="utf-8"))
    a2_data = dict(a1_data, attempt=2, status=later_status, cleanup_pending=False)
    if later_status == "rolled_back_with_conflicts":
        a2_data["conflicts"] = [{"path": "wiki/LOG.md", "reason": "changed_since_txn"}]
    (k / "audit" / "p1.a2.json").write_text(json.dumps(a2_data), encoding="utf-8")

    snap_before = _snap_vault(v)

    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_superseded:p1@a2"):
        a.recover_proposal("p1", v)
    assert _snap_vault(v) == snap_before

    rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "legacy_txn_superseded:p1@a2" in captured.err
    assert "docs/recovery.md" in captured.err
    assert _snap_vault(v) == snap_before


def test_t4_sf2_picks_highest_later_closed_attempt(tmp_path: Path):
    v, k, a1_path, _, _ = _seed_legacy_pending_a1(tmp_path)
    a1_data = json.loads(a1_path.read_text(encoding="utf-8"))
    (k / "audit" / "p1.a2.json").write_text(
        json.dumps(dict(a1_data, attempt=2, status="rolled_back", cleanup_pending=False)),
        encoding="utf-8",
    )
    (k / "audit" / "p1.a3.json").write_text(
        json.dumps(
            dict(
                a1_data,
                attempt=3,
                status="rolled_back_with_conflicts",
                cleanup_pending=False,
                conflicts=[{"path": "wiki/LOG.md", "reason": "changed_since_txn"}],
            )
        ),
        encoding="utf-8",
    )
    snap_before = _snap_vault(v)
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_superseded:p1@a3"):
        a.recover_proposal("p1", v)
    assert _snap_vault(v) == snap_before


@pytest.mark.parametrize(
    "bad_attempt",
    ["2", 2.0, 0, -1, None, True, False],
    ids=["text", "float", "zero", "negative", "null", "true", "false"],
)
def test_t4_sf3_matching_applied_log_invalid_attempt_refuses_without_changes(
    tmp_path: Path,
    bad_attempt,
    capsys,
):
    v, k, _, _, _ = _seed_legacy_pending_a1(tmp_path)
    log_path = k / "apply-log.jsonl"
    row = {
        "proposal_id": "p1",
        "outcome": "applied",
        "attempt": bad_attempt,
    }
    log_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    snap_before = _snap_vault(v)

    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_invalid_attempt:p1"):
        a.recover_proposal("p1", v)
    assert _snap_vault(v) == snap_before

    rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "apply_log_invalid_attempt:p1" in captured.err
    assert _snap_vault(v) == snap_before


def test_t4_sf3_absent_attempt_field_remains_compatible_and_non_matching_rows_ignored(tmp_path: Path):
    # Absent attempt field on matching applied row stays compatible (counts as attempt 1 -> supersedes a1)
    v1, k1, _, _, _ = _seed_legacy_pending_a1(tmp_path / "absent")
    (k1 / "apply-log.jsonl").write_text(
        json.dumps({"proposal_id": "p1", "outcome": "applied"}) + "\n",
        encoding="utf-8",
    )
    snap1 = _snap_vault(v1)
    with pytest.raises(a.ValidateInputError, match=r"legacy_txn_superseded:p1@a1"):
        a.recover_proposal("p1", v1)
    assert _snap_vault(v1) == snap1

    # Missing, empty, or lagging (other proposal_id) log still permits genuine rollback
    for mode in ("missing", "empty", "lagging"):
        v2, k2, _, before, _ = _seed_legacy_pending_a1(tmp_path / mode)
        log = k2 / "apply-log.jsonl"
        if mode == "empty":
            log.write_bytes(b"")
        elif mode == "lagging":
            log.write_text(
                json.dumps({"proposal_id": "another", "outcome": "applied", "attempt": "bad"}) + "\n",
                encoding="utf-8",
            )
        res = a.recover_proposal("p1", v2)
        assert res.status == "rolled_back"
        assert (v2 / "wiki" / "LOG.md").read_bytes() == before


@pytest.mark.parametrize("layout", ["scoped", "legacy"])
@pytest.mark.parametrize("invalid_first", [False, True])
def test_k4_terminal_cleanup_validates_all_matching_log_rows_regardless_of_order(
    tmp_path: Path,
    layout: str,
    invalid_first: bool,
    capsys,
):
    from unittest.mock import patch

    from octopus_kb_compound import txn
    from tests.test_apply import _append_log_proposal

    if layout == "scoped":
        v = _seed(tmp_path / f"{layout}-{invalid_first}")
        k = v / ".octopus-kb"
        with patch.object(txn, "_delete_txn_storage", side_effect=OSError("interruption")):
            res = a.apply_proposal(v, _append_log_proposal())
            assert res.cleanup_pending
        txn_dir = k / "txn" / "p1.a1"
        assert (txn_dir / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    else:
        v, k, a1_path, _, _ = _seed_legacy_pending_a1(tmp_path / f"{layout}-{invalid_first}")
        a1_data = json.loads(a1_path.read_text(encoding="utf-8"))
        a1_data["status"] = "applied"
        a1_data["cleanup_pending"] = True
        a1_path.write_text(json.dumps(a1_data), encoding="utf-8")
        (k / "apply-log.jsonl").write_text(
            json.dumps({"proposal_id": "p1", "outcome": "applied", "attempt": 1}) + "\n",
            encoding="utf-8",
        )
        txn_dir = k / "txn" / "p1"
        assert txn_dir.is_dir()

    log_path = k / "apply-log.jsonl"
    valid_bytes = log_path.read_bytes()
    valid_row = json.loads(valid_bytes.decode("utf-8").splitlines()[0])
    bad_bytes = (json.dumps(dict(valid_row, attempt="1")) + "\n").encode("utf-8")
    log_path.write_bytes(bad_bytes + valid_bytes if invalid_first else valid_bytes + bad_bytes)

    snap_before = _snap_vault(v)
    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_invalid_attempt:p1"):
        a.recover_proposal("p1", v)
    assert _snap_vault(v) == snap_before

    rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "apply_log_invalid_attempt:p1" in captured.err
    assert txn_dir.is_dir()
    assert _snap_vault(v) == snap_before
