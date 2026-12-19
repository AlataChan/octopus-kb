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


def _op_create(path: str) -> dict:
    return {
        "op": "create_page",
        "path": path,
        "frontmatter": {
            "title": "New Page",
            "type": "concept",
            "role": "concept",
            "layer": "wiki",
            "lang": "en",
            "summary": "summary",
        },
        "body": "# New Page\n",
        "rationale": "r",
        "confidence": 1.0,
        "source_span": {"path": "raw/x.md", "start_line": 1, "end_line": 1},
    }


@pytest.mark.parametrize("mode", ["valid_log", "valid_then_invalid", "invalid_then_valid"])
def test_p1_inverted_created_page_stale_audit_and_resync(tmp_path: Path, mode: str, capsys):
    """Inverted test_created_page_stale_audit: stale pending audit on created page refuses and preserves committed page."""
    from unittest.mock import patch

    from octopus_kb_compound import audit, txn
    from tests.test_apply import _append_log_proposal

    v = _seed(tmp_path / mode)
    k = v / ".octopus-kb"
    t = k / "txn" / "p1.a1"
    audit_path = k / "audit" / "p1.a1.json"
    p = _append_log_proposal()
    p["operations"] = [_op_create("wiki/New.md")]
    page = v / "wiki" / "New.md"

    pending_bytes: list[bytes] = []
    real_mark = audit.mark_applied

    def capture(*args, **kwargs):
        pending_bytes.append(audit_path.read_bytes())
        return real_mark(*args, **kwargs)

    with (
        patch.object(audit, "mark_applied", side_effect=capture),
        patch.object(txn, "_delete_txn_storage", side_effect=OSError("interruption")),
    ):
        assert a.apply_proposal(v, p).cleanup_pending is True

    final_audit = audit_path.read_bytes()
    committed_bytes = page.read_bytes()
    assert committed_bytes == (t / "new" / "wiki" / "New.md").read_bytes()

    log_path = k / "apply-log.jsonl"
    valid_log = log_path.read_bytes()
    valid_row = json.loads(valid_log.decode("utf-8").splitlines()[0])
    bad_row = (json.dumps(dict(valid_row, attempt="1")) + "\n").encode("utf-8")
    if mode == "valid_then_invalid":
        log_path.write_bytes(valid_log + bad_row)
    elif mode == "invalid_then_valid":
        log_path.write_bytes(bad_row + valid_log)

    audit_path.write_bytes(pending_bytes[0])
    snap_before = _snap_vault(v)

    if mode == "valid_log":
        with pytest.raises(a.ValidateInputError, match=r"txn_superseded:p1@a1"):
            a.recover_proposal("p1", v)
        assert _snap_vault(v) == snap_before

        rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
        captured = capsys.readouterr()
        assert rc == 2
        assert "txn_superseded:p1@a1" in captured.err
        assert "docs/recovery.md" in captured.err
    else:
        with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_invalid_attempt:p1"):
            a.recover_proposal("p1", v)
        assert _snap_vault(v) == snap_before

        rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "apply_log_invalid_attempt:p1" in captured.err
        assert "docs/recovery.md" in captured.err

    assert _snap_vault(v) == snap_before
    assert page.read_bytes() == committed_bytes
    assert t.is_dir()

    # Restore current applied audit + valid log -> already_applied AND committed page intact
    audit_path.write_bytes(final_audit)
    log_path.write_bytes(valid_log)
    res = a.recover_proposal("p1", v)
    assert res.status == "already_applied"
    assert res.cleanup_pending is False
    assert page.read_bytes() == committed_bytes
    assert not t.exists()


@pytest.mark.parametrize("corrupt", [False, True])
def test_p1_inverted_scoped_sync_modify_and_resync(tmp_path: Path, corrupt: bool, capsys):
    """Inverted test_scoped_sync: stale pending audit on modified page refuses and preserves committed bytes."""
    from unittest.mock import patch

    from octopus_kb_compound import audit, txn
    from tests.test_apply import _append_log_proposal

    v = _seed(tmp_path / str(corrupt))
    k = v / ".octopus-kb"
    t = k / "txn" / "p1.a1"
    page = v / "wiki" / "LOG.md"
    orig_bytes = page.read_bytes()
    audit_path = k / "audit" / "p1.a1.json"

    pending_bytes: list[bytes] = []
    real_mark = audit.mark_applied

    def capture(*args, **kwargs):
        pending_bytes.append(audit_path.read_bytes())
        return real_mark(*args, **kwargs)

    with (
        patch.object(audit, "mark_applied", side_effect=capture),
        patch.object(txn, "_delete_txn_storage", side_effect=OSError("interruption")),
    ):
        assert a.apply_proposal(v, _append_log_proposal()).cleanup_pending is True

    applied_audit = audit_path.read_bytes()
    committed_bytes = page.read_bytes()
    assert committed_bytes != orig_bytes

    log_path = k / "apply-log.jsonl"
    valid_log = log_path.read_bytes()
    valid_row = json.loads(valid_log.decode("utf-8").splitlines()[0])
    if corrupt:
        log_path.write_text(json.dumps(dict(valid_row, attempt="1")) + "\n", encoding="utf-8")

    audit_path.write_bytes(pending_bytes[0])
    snap_before = _snap_vault(v)

    if corrupt:
        with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_invalid_attempt:p1"):
            a.recover_proposal("p1", v)
        rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "apply_log_invalid_attempt:p1" in captured.err
        assert "docs/recovery.md" in captured.err
    else:
        with pytest.raises(a.ValidateInputError, match=r"txn_superseded:p1@a1"):
            a.recover_proposal("p1", v)
        rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
        captured = capsys.readouterr()
        assert rc == 2
        assert "txn_superseded:p1@a1" in captured.err
        assert "docs/recovery.md" in captured.err

    assert _snap_vault(v) == snap_before
    assert page.read_bytes() == committed_bytes
    assert t.is_dir()

    # Restore current applied audit + valid log -> already_applied AND committed page intact
    audit_path.write_bytes(applied_audit)
    log_path.write_bytes(valid_log)
    res = a.recover_proposal("p1", v)
    assert res.status == "already_applied"
    assert res.cleanup_pending is False
    assert page.read_bytes() == committed_bytes
    assert not t.exists()


@pytest.mark.parametrize("layout", ["scoped", "legacy"])
@pytest.mark.parametrize("terminal_status", ["rolled_back", "rolled_back_with_conflicts"])
@pytest.mark.parametrize("bad_outcome", ["applied", "rejected"])
def test_p1_inverted_rollback_terminal_cleanup_validates_apply_log(
    tmp_path: Path,
    layout: str,
    terminal_status: str,
    bad_outcome: str,
    capsys,
):
    """Inverted test_roll_terminal_scoped and test_roll_terminal_legacy across rolled_back and rolled_back_with_conflicts."""
    from unittest.mock import patch

    from octopus_kb_compound import audit, txn
    from tests.test_apply import _append_log_proposal

    case_dir = tmp_path / f"{layout}-{terminal_status}-{bad_outcome}"
    if layout == "scoped":
        v = _seed(case_dir)
        k = v / ".octopus-kb"
        t = k / "txn" / "p1.a1"
        with (
            patch.object(audit, "mark_applied", side_effect=OSError("interrupted")),
            pytest.raises(a.ValidateRuntimeError),
        ):
            a.apply_proposal(v, _append_log_proposal())
        if terminal_status == "rolled_back_with_conflicts":
            (v / "wiki" / "LOG.md").write_text("# Log\nUser edit\n", encoding="utf-8")
        with patch.object(txn, "_cleanup_rollback_txn_dir", side_effect=OSError("interrupted")):
            res = a.recover_proposal("p1", v)
            assert res.cleanup_pending is True
        audit_path = k / "audit" / "p1.a1.json"
        assert json.loads(audit_path.read_text(encoding="utf-8"))["status"] == terminal_status
        assert (t / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    else:
        v, k, audit_path, before, _ = _seed_legacy_pending_a1(case_dir, live_bytes=b"# Log\n")
        t = k / "txn" / "p1"
        data = json.loads(audit_path.read_text(encoding="utf-8"))
        data["status"] = terminal_status
        data["cleanup_pending"] = True
        if terminal_status == "rolled_back_with_conflicts":
            data["conflicts"] = [{"path": "wiki/LOG.md", "reason": "changed_since_txn"}]
            (v / "wiki" / "LOG.md").write_text("# Log\nUser edit\n", encoding="utf-8")
        audit_path.write_text(json.dumps(data), encoding="utf-8")

    # Place a valid unrelated row + a valid row + an invalid matching row AFTER it
    rows = [
        {"proposal_id": "other", "outcome": "applied", "attempt": "ignored-other"},
        {"proposal_id": "p1", "outcome": "rejected", "attempt": 1},
        {"proposal_id": "p1", "outcome": bad_outcome, "attempt": "1"},
    ]
    log_path = k / "apply-log.jsonl"
    log_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    snap_before = _snap_vault(v)
    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_invalid_attempt:p1"):
        a.recover_proposal("p1", v)
    assert _snap_vault(v) == snap_before

    rc = cli_main(["recover", "--vault", str(v), "--", "p1"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "apply_log_invalid_attempt:p1" in captured.err
    assert "docs/recovery.md" in captured.err
    assert _snap_vault(v) == snap_before
    assert t.is_dir()
    assert not (k / "legacy-quarantine").exists()

    # Repairing the bad row lets terminal cleanup finish cleanly
    log_path.write_text(
        json.dumps({"proposal_id": "other", "outcome": "applied", "attempt": "ignored-other"}) + "\n",
        encoding="utf-8",
    )
    done = a.recover_proposal("p1", v)
    assert done.cleanup_pending is False
    assert not json.loads(audit_path.read_text(encoding="utf-8")).get("cleanup_pending")
    if layout == "legacy":
        assert not t.exists()
        assert (k / "legacy-quarantine" / "p1.1" / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"
    elif terminal_status == "rolled_back":
        assert not t.exists()
    else:
        assert (t / "backup" / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_p1_shared_helper_direct_and_scoped_non_applied_invalid_row(tmp_path: Path):
    """_require_log_consistent exists as the single check and validates non-applied matching rows too."""
    from unittest.mock import patch

    from octopus_kb_compound import audit, txn
    from tests.test_apply import _append_log_proposal

    v = _seed(tmp_path)
    k = v / ".octopus-kb"
    with (
        patch.object(audit, "mark_applied", side_effect=OSError("interrupted")),
        pytest.raises(a.ValidateRuntimeError),
    ):
        a.apply_proposal(v, _append_log_proposal())

    audit_path = k / "audit" / "p1.a1.json"
    entry = json.loads(audit_path.read_text(encoding="utf-8"))
    (k / "apply-log.jsonl").write_text(
        json.dumps({"proposal_id": "p1", "outcome": "rejected", "attempt": 0}) + "\n",
        encoding="utf-8",
    )

    snap_before = _snap_vault(v)
    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_invalid_attempt:p1.*docs/recovery\.md"):
        txn._require_log_consistent(v, "p1", entry)
    with pytest.raises(a.ValidateRuntimeError, match=r"apply_log_invalid_attempt:p1.*docs/recovery\.md"):
        a.recover_proposal("p1", v)
    assert _snap_vault(v) == snap_before

    # Absent attempt on matching applied row stays compatible (counts as attempt 1 -> supersedes scoped pending a1)
    (k / "apply-log.jsonl").write_text(
        json.dumps({"proposal_id": "p1", "outcome": "applied"}) + "\n",
        encoding="utf-8",
    )
    snap_absent = _snap_vault(v)
    with pytest.raises(a.ValidateInputError, match=r"txn_superseded:p1@a1.*docs/recovery\.md"):
        a.recover_proposal("p1", v)
    assert _snap_vault(v) == snap_absent
