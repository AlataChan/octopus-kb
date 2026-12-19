"""RED-first regression tests for v0.7 batch 3 fix round 2: R1, R2, R3, R4 (migrate.py & cli.py)."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

import pytest

from octopus_kb_compound import cli, migrate as m, txn


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode) & 0o777


def _vault(tmp_path: Path) -> tuple[Path, Path]:
    v = tmp_path / "v"
    v.mkdir()
    x = v / "A.md"
    x.write_text("Original", encoding="utf-8")
    return v, x


def _no_links(*_args, **_kwargs):
    raise OSError(errno.EOPNOTSUPP, "unsupported")


def _eio() -> OSError:
    return OSError(errno.EIO, "synthetic failure")


# --- R1: Ownership via publication callback + identity and content on rollback ---


def test_r1_real_two_writers_failed_first_writer_does_not_undo_second_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _vault(tmp_path)
    real_fsync = os.fsync
    seen: list[object] = []

    def _pause_on_temp_fsync(fd: int) -> None:
        if not seen and any(i.stat().st_ino == os.fstat(fd).st_ino for i in v.glob(".okb-*.tmp")):
            seen.append(True)
            m.normalize_vault(v, apply=True, in_place=True)
            seen.append(x.read_bytes())
            raise _eio()
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _pause_on_temp_fsync)
    with pytest.raises(OSError, match="synthetic failure"):
        m.normalize_vault(v, apply=True, in_place=True)

    assert seen and isinstance(seen[-1], bytes) and seen[-1].startswith(b"---")
    assert x.read_bytes() == seen[-1]
    assert (v / "AGENTS.md").is_file()


def test_r1_stub_two_writers_failed_first_writer_does_not_undo_second_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _vault(tmp_path)
    real = m._replace_staged_file
    other: list[object] = []

    def _replace(plan):
        if plan.target == x and not other:
            other.append("second")
            m.normalize_vault(v, apply=True, in_place=True)
            other.append(x.read_bytes())
            raise _eio()
        return real(plan)

    monkeypatch.setattr(m, "_replace_staged_file", _replace)
    with pytest.raises(OSError, match="synthetic failure"):
        m.normalize_vault(v, apply=True, in_place=True)

    assert isinstance(other[-1], bytes) and other[-1].startswith(b"---")
    assert x.read_bytes() == other[-1]


def test_r1_replacement_while_rollback_same_bytes_new_inode_is_conflict_and_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _vault(tmp_path)
    real = m._replace_staged_file
    seen: list[bytes] = []

    def _change(plan):
        if plan.target != x:
            saved = x.read_bytes()
            seen.append(saved)
            other = x.with_suffix(".editor")
            other.write_bytes(saved)
            os.chmod(other, 0o600)
            os.replace(other, x)
            raise _eio()
        return real(plan)

    monkeypatch.setattr(m, "_replace_staged_file", _change)
    with pytest.raises(m.MigrationConflictError) as exc_info:
        m.normalize_vault(v, apply=True, in_place=True)

    assert "A.md" in exc_info.value.conflicts
    assert exc_info.value.backup_dir is not None
    assert (Path(exc_info.value.backup_dir) / "A.md").read_text(encoding="utf-8") == "Original"
    assert x.read_bytes() == seen[0]
    assert _mode(x) == 0o600


def test_r1_no_record_if_materialized_or_second_byte_reader() -> None:
    assert not hasattr(m, "_record_if_materialized")
    assert not hasattr(m, "_read_regular_bytes_and_ident")


# --- R2: Permissions on fallback volumes & changed source mode conflict ---


@pytest.mark.parametrize("in_place", [True, False])
def test_r2_fallback_volume_never_widens_restricted_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool
) -> None:
    v, x = _vault(tmp_path)
    os.chmod(x, 0o600)
    monkeypatch.setattr(os, "link", _no_links)
    prev = os.umask(0o022)
    observed: list[tuple[Path, int, bytes]] = []
    real_fsync = txn.fsync_dir

    def _check_at_fsync(directory: Path) -> None:
        candidate = Path(directory) / "A.md"
        if candidate != x and candidate.exists():
            observed.append((candidate, _mode(candidate), candidate.read_bytes()))
        real_fsync(directory)

    monkeypatch.setattr(txn, "fsync_dir", _check_at_fsync)
    try:
        m.normalize_vault(v, apply=True, in_place=in_place)
    finally:
        os.umask(prev)

    assert observed
    for path, mode_at_sync, data in observed:
        assert mode_at_sync == 0o600, f"{path} was widened to {oct(mode_at_sync)}"
        assert b"Original" in data
        assert _mode(path) == 0o600


def test_r2_fallback_failed_backup_fsync_keeps_backup_restricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _vault(tmp_path)
    os.chmod(x, 0o600)
    monkeypatch.setattr(os, "link", _no_links)
    prev = os.umask(0o022)
    monkeypatch.setattr(txn, "fsync_dir", lambda _path: (_ for _ in ()).throw(_eio()))
    try:
        with pytest.raises(OSError):
            m.normalize_vault(v, apply=True, in_place=True)
    finally:
        os.umask(prev)

    backup = next((v / ".octopus-kb-migration" / "backups").glob("*/A.md"))
    assert backup.read_text(encoding="utf-8") == "Original"
    assert _mode(backup) == 0o600


def test_r2_source_mode_changed_before_commit_is_conflict_and_keeps_tighter_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v, x = _vault(tmp_path)
    os.chmod(x, 0o644)
    real = m._replace_staged_file

    def _tighten(plan):
        if plan.target == x:
            os.chmod(x, 0o600)
        return real(plan)

    monkeypatch.setattr(m, "_replace_staged_file", _tighten)
    rc = cli.main(["normalize-vault", str(v), "--apply", "--in-place"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "A.md" in err
    assert _mode(x) == 0o600
    assert x.read_text(encoding="utf-8") == "Original"


def test_r2_source_mode_changed_during_temp_fsync_is_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _vault(tmp_path)
    os.chmod(x, 0o644)
    real_fsync = os.fsync
    tightened = {"done": False}

    def _tighten_at_fsync(fd: int) -> None:
        if not tightened["done"] and any(
            i.stat().st_ino == os.fstat(fd).st_ino for i in v.glob(".okb-*.tmp")
        ):
            tightened["done"] = True
            os.chmod(x, 0o600)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _tighten_at_fsync)
    with pytest.raises(m.MigrationConflictError) as exc_info:
        m.normalize_vault(v, apply=True, in_place=True)

    assert tightened["done"]
    assert "A.md" in exc_info.value.conflicts
    assert _mode(x) == 0o600
    assert x.read_text(encoding="utf-8") == "Original"


# --- R3: Single unwind handler, single reverse ledger, partial/unverifiable outputs ---


def test_r3_boundary_error_after_first_mutation_unwinds_all_in_reverse_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _vault(tmp_path)
    real = m._replace_staged_file
    undo_order: list[str] = []

    real_unlink = m.guarded_unlink
    real_replace = m.guarded_replace

    def _spy_unlink(path: Path, *args, **kwargs):
        undo_order.append(f"unlink:{path.name}")
        return real_unlink(path, *args, **kwargs)

    def _spy_replace(path: Path, expected, data, *args, **kwargs):
        if path == x and data == b"Original":
            undo_order.append(f"restore:{path.name}")
        return real_replace(path, expected, data, *args, **kwargs)

    def _make_wiki_file(plan):
        result = real(plan)
        if plan.target == x:
            (v / "wiki").write_text("new regular file", encoding="utf-8")
        return result

    monkeypatch.setattr(m, "_replace_staged_file", _make_wiki_file)
    monkeypatch.setattr(m, "guarded_unlink", _spy_unlink)
    monkeypatch.setattr(m, "guarded_replace", _spy_replace)

    with pytest.raises(m.MigrationBoundaryError):
        m.normalize_vault(v, apply=True, in_place=True)

    assert x.read_text(encoding="utf-8") == "Original"
    assert not (v / "AGENTS.md").exists()
    assert undo_order == ["unlink:AGENTS.md", "restore:A.md"]


def test_r3_partial_create_unknown_identity_kept_and_named_with_backup_dir_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v, x = _vault(tmp_path)
    target = v / "AGENTS.md"
    monkeypatch.setattr(os, "link", _no_links)
    real_fstat = os.fstat

    def _fail_fstat(fd: int):
        st = real_fstat(fd)
        if target.exists() and st.st_ino == target.stat().st_ino:
            raise _eio()
        return st

    monkeypatch.setattr(os, "fstat", _fail_fstat)
    rc = cli.main(["normalize-vault", str(v), "--apply", "--in-place"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "AGENTS.md" in err
    backups = list((v / ".octopus-kb-migration" / "backups").iterdir())
    assert len(backups) == 1
    assert str(backups[0]) in err
    # Earlier published page A.md was rolled back cleanly; partial AGENTS.md is kept.
    assert x.read_text(encoding="utf-8") == "Original"
    assert target.exists() and target.read_bytes() == b""


def test_r3_partial_create_truncated_write_kept_and_named_with_backup_dir_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v, x = _vault(tmp_path)
    target = v / "AGENTS.md"
    monkeypatch.setattr(os, "link", _no_links)
    real_fdopen = os.fdopen

    class _PartialWriter:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def write(self, data: bytes) -> int:
            self._wrapped.write(data[:10])
            self._wrapped.flush()
            raise _eio()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._wrapped.__exit__(*exc)

    def _spy_fdopen(fd: int, mode="r", *args, **kwargs):
        f = real_fdopen(fd, mode, *args, **kwargs)
        if target.exists() and os.fstat(f.fileno()).st_ino == target.stat().st_ino:
            return _PartialWriter(f)
        return f

    monkeypatch.setattr(os, "fdopen", _spy_fdopen)
    rc = cli.main(["normalize-vault", str(v), "--apply", "--in-place"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "AGENTS.md" in err
    backups = list((v / ".octopus-kb-migration" / "backups").iterdir())
    assert len(backups) == 1
    assert str(backups[0]) in err
    assert x.read_text(encoding="utf-8") == "Original"
    assert target.exists() and len(target.read_bytes()) == 10


def test_r3_post_replace_fsync_and_readback_failure_names_file_and_backup_dir_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v, x = _vault(tmp_path)
    real_fsync = txn.fsync_dir
    real_open = os.open
    sync_failed = {"hit": False}

    def _fail_once_sync(path: Path) -> None:
        if path == v and not sync_failed["hit"]:
            sync_failed["hit"] = True
            raise _eio()
        real_fsync(path)

    def _fail_read_after_sync(path, flags, *args, **kwargs):
        if sync_failed["hit"] and Path(path) == x and not (flags & os.O_CREAT):
            raise _eio()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(txn, "fsync_dir", _fail_once_sync)
    monkeypatch.setattr(os, "open", _fail_read_after_sync)

    rc = cli.main(["normalize-vault", str(v), "--apply", "--in-place"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "A.md" in err
    backups = list((v / ".octopus-kb-migration" / "backups").iterdir())
    assert len(backups) == 1
    assert str(backups[0]) in err
    assert (backups[0] / "A.md").read_text(encoding="utf-8") == "Original"


# --- R4: One snapshot & inspection failures vs deliberate skips ---


@pytest.mark.parametrize("in_place", [True, False])
def test_r4_edit_during_inspect_uses_snapshot_or_conflicts_never_double_frontmatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool
) -> None:
    v, x = _vault(tmp_path)
    before = m.inspect_vault_for_migration
    edited = "---\ntitle: New metadata\n---\nEdited body\n"

    def _inspect(*args, **kwargs):
        out = before(*args, **kwargs)
        x.write_text(edited, encoding="utf-8")
        return out

    monkeypatch.setattr(m, "inspect_vault_for_migration", _inspect)
    if in_place:
        with pytest.raises(m.MigrationConflictError) as exc_info:
            m.normalize_vault(v, apply=True, in_place=True)
        assert "A.md" in exc_info.value.conflicts
        assert x.read_text(encoding="utf-8") == edited
    else:
        rep = m.normalize_vault(v, apply=True, in_place=False)
        assert rep.staging_dir is not None
        staged = (Path(rep.staging_dir) / "A.md").read_text(encoding="utf-8")
        assert staged.count("---") == 2
        assert "Original" in staged
        assert x.read_text(encoding="utf-8") == edited


def test_r4_file_added_after_inspect_not_staged_without_frontmatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, _ = _vault(tmp_path)
    before = m.inspect_vault_for_migration

    def _inspect(*args, **kwargs):
        out = before(*args, **kwargs)
        (v / "Added.md").write_text("Real page without metadata", encoding="utf-8")
        return out

    monkeypatch.setattr(m, "inspect_vault_for_migration", _inspect)
    rep = m.normalize_vault(v, apply=True, in_place=False)
    assert rep.staging_dir is not None
    assert not (Path(rep.staging_dir) / "Added.md").exists()


def test_r4_scandir_root_error_is_failed_inspection_stops_apply_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v, _ = _vault(tmp_path)
    real_scandir = os.scandir

    def _fail_root(path):
        if Path(path) == v:
            raise _eio()
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _fail_root)
    rep = m.normalize_vault(v, apply=True, in_place=False)
    assert "." in rep.inspection_failures
    assert rep.staging_dir is None
    assert not (v / ".octopus-kb-migration").exists()

    rc_dry = cli.main(["inspect-vault", str(v)])
    out_dry = capsys.readouterr().out
    assert rc_dry == 2
    assert "inspection_failure\t." in out_dry

    rc_norm_dry = cli.main(["normalize-vault", str(v)])
    out_norm_dry = capsys.readouterr().out
    assert rc_norm_dry == 2
    assert "inspection_failure\t." in out_norm_dry

    rc_apply = cli.main(["normalize-vault", str(v), "--apply"])
    assert rc_apply == 2
    assert not (v / ".octopus-kb-migration").exists()


def test_r4_unreadable_ordinary_file_is_failed_inspection_not_skip_and_keeps_dry_run_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v, x = _vault(tmp_path)
    b = v / "B.md"
    b.write_text("# Readable note\nBody\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    (v / "link.md").symlink_to(outside)

    real_open = os.open

    def _fail_a(path, *args, **kwargs):
        if Path(path) == x:
            raise _eio()
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", _fail_a)
    rep = m.normalize_vault(v, apply=True, in_place=False)
    assert rep.inspection_failures == ["A.md"]
    assert "A.md" not in rep.skipped_files
    assert "link.md" in rep.skipped_files
    assert "B.md" in rep.pages_missing_frontmatter
    assert rep.staging_dir is None
    assert not (v / ".octopus-kb-migration").exists()

    rc_dry = cli.main(["normalize-vault", str(v)])
    out_dry = capsys.readouterr().out
    assert rc_dry == 2
    assert "inspection_failure\tA.md" in out_dry
    assert "missing_frontmatter\tB.md" in out_dry
    assert "skipped_file\tlink.md" in out_dry


def test_r3_later_backup_failure_unwinds_previously_published_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, a = _vault(tmp_path)
    b = v / "B.md"
    b.write_text("Second original", encoding="utf-8")
    real_replace = m.guarded_replace

    def _fail_second_backup(path: Path, expected, data, *args, **kwargs):
        if expected == "absent" and path.name == "B.md" and ".octopus-kb-migration" in path.parts:
            raise _eio()
        return real_replace(path, expected, data, *args, **kwargs)

    monkeypatch.setattr(m, "guarded_replace", _fail_second_backup)
    with pytest.raises(OSError, match="synthetic failure"):
        m.normalize_vault(v, apply=True, in_place=True)

    assert a.read_text(encoding="utf-8") == "Original"
    assert b.read_text(encoding="utf-8") == "Second original"


def test_r3_post_publish_fsync_failure_unwinds_published_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, a = _vault(tmp_path)
    real_fsync = txn.fsync_dir
    failed = {"hit": False}

    def _fail_once_on_live_dir(path: Path) -> None:
        if Path(path) == v and not failed["hit"]:
            failed["hit"] = True
            raise _eio()
        real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _fail_once_on_live_dir)
    with pytest.raises(OSError, match="synthetic failure"):
        m.normalize_vault(v, apply=True, in_place=True)

    assert failed["hit"]
    assert a.read_text(encoding="utf-8") == "Original"
