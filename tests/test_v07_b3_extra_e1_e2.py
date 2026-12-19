"""RED-first regression tests for v0.7 batch 3 extra round: E1 (private run dirs) & E2 (exact mode before publish + undo mode guard)."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from octopus_kb_compound import cli, migrate as m, txn
from octopus_kb_compound.adapters.obsidian.store import _exclusive_create_bytes


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode) & 0o777


def _setup_public_vault(tmp_path: Path) -> tuple[Path, Path]:
    v = tmp_path / "v"
    v.mkdir()
    os.chmod(v, 0o755)
    x = v / "A.md"
    x.write_text("Original", encoding="utf-8")
    os.chmod(x, 0o644)
    return v, x


def _no_links(*_args, **_kwargs):
    raise OSError(errno.EOPNOTSUPP, "unsupported")


def _eio() -> OSError:
    return OSError(errno.EIO, "injected")


# --- E1: Private 0700 run directories at mkdir ---


@pytest.mark.parametrize("in_place", [True, False])
def test_e1_private_ancestor_note_is_protected_by_0700_run_dir_at_mkdir(
    tmp_path: Path, in_place: bool
) -> None:
    v, x = _setup_public_vault(tmp_path)
    private = v / "personal"
    private.mkdir()
    os.chmod(private, 0o700)
    x.rename(private / x.name)

    # Pre-existing earlier run directory must not have its permissions altered.
    mig_kind = "backups" if in_place else "staging"
    earlier_run = v / ".octopus-kb-migration" / mig_kind / "20200101000000"
    earlier_run.mkdir(parents=True)
    os.chmod(earlier_run, 0o755)

    old_umask = os.umask(0o022)
    try:
        rep = m.normalize_vault(v, apply=True, in_place=in_place)
    finally:
        os.umask(old_umask)

    run_dir = Path(rep.backup_dir if in_place else rep.staging_dir)
    copied = run_dir / "personal" / "A.md"
    assert _mode(run_dir) == 0o700
    assert _mode(copied) == 0o644
    assert b"Original" in copied.read_bytes()
    assert _mode(earlier_run) == 0o755


def test_e1_run_dir_created_0700_at_mkdir_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, _ = _setup_public_vault(tmp_path)
    mkdir_modes: list[tuple[Path, int]] = []
    real_mkdir = os.mkdir

    def _spy_mkdir(path, mode=0o777, *args, **kwargs):
        res = real_mkdir(path, mode, *args, **kwargs)
        mkdir_modes.append((Path(path), mode))
        return res

    monkeypatch.setattr(os, "mkdir", _spy_mkdir)
    old_umask = os.umask(0o022)
    try:
        rep = m.normalize_vault(v, apply=True, in_place=True)
    finally:
        os.umask(old_umask)

    run_dir = Path(rep.backup_dir)
    matched = [mode for p, mode in mkdir_modes if p == run_dir]
    assert matched == [0o700]
    assert _mode(run_dir) == 0o700


def test_e1_conflict_backup_run_dir_is_0700(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _setup_public_vault(tmp_path)
    real_inspect = m.inspect_vault_for_migration

    def _tighten(path):
        result = real_inspect(path)
        os.chmod(x, 0o600)
        return result

    monkeypatch.setattr(m, "inspect_vault_for_migration", _tighten)
    old_umask = os.umask(0o022)
    try:
        with pytest.raises(m.MigrationConflictError) as err:
            m.normalize_vault(v, apply=True, in_place=True)
    finally:
        os.umask(old_umask)

    backup = Path(err.value.backup_dir) / "A.md"
    assert _mode(x) == 0o600
    assert _mode(backup.parent) == 0o700


# --- E2: Opt-in exact_mode on open fd before publish, no _ensure_exact_mode, undo mode guard ---


def test_e2_ensure_exact_mode_removed() -> None:
    assert not hasattr(m, "_ensure_exact_mode")


def test_e2_shared_helpers_exact_mode_fchmod_only_when_differs_and_default_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fchmod_calls: list[int] = []
    real_fchmod = os.fchmod

    def _spy_fchmod(fd: int, mode: int) -> None:
        fchmod_calls.append(mode)
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", _spy_fchmod)
    old_umask = os.umask(0o022)
    try:
        # 1. Default (exact_mode=False): no fchmod even when create_mode=0o664 is masked to 0o644.
        p_def = tmp_path / "def.md"
        txn.guarded_replace(p_def, "absent", b"data", create_mode=0o664)
        assert fchmod_calls == []
        assert _mode(p_def) == 0o644

        # 2. exact_mode=True when mode already matches (0o600 under 0o022): NO fchmod call.
        p_same = tmp_path / "same.md"
        txn.guarded_replace(p_same, "absent", b"secret", create_mode=0o600, exact_mode=True)
        assert fchmod_calls == []
        assert _mode(p_same) == 0o600

        # 3. exact_mode=True when umask stripped bits (0o664 under 0o022): fchmod called once before publish.
        p_wide = tmp_path / "wide.md"
        txn.guarded_replace(p_wide, "absent", b"group", create_mode=0o664, exact_mode=True)
        assert fchmod_calls == [0o664]
        assert _mode(p_wide) == 0o664

        # 4. Fallback _exclusive_create_bytes: exact_mode=True sets mode before writing any byte.
        fchmod_calls.clear()
        p_fb = tmp_path / "fb.md"
        _exclusive_create_bytes(p_fb, b"group fb", create_mode=0o664, exact_mode=True)
        assert fchmod_calls == [0o664]
        assert _mode(p_fb) == 0o664

        # 5. Fallback _exclusive_create_bytes when mode matches: NO fchmod call.
        fchmod_calls.clear()
        p_fb_same = tmp_path / "fb_same.md"
        _exclusive_create_bytes(p_fb_same, b"secret fb", create_mode=0o600, exact_mode=True)
        assert fchmod_calls == []
        assert _mode(p_fb_same) == 0o600
    finally:
        os.umask(old_umask)


@pytest.mark.parametrize("umask_val", [0o022, 0o077])
@pytest.mark.parametrize("use_fallback", [False, True])
def test_e2_subprocess_umask_exact_mode_at_publication_with_and_without_hardlinks(
    tmp_path: Path, umask_val: int, use_fallback: bool
) -> None:
    """Verify in a real subprocess that exact source modes are already set at publication time."""
    repo_src = Path(__file__).resolve().parents[1] / "src"
    script = f"""
import errno, os, stat
from pathlib import Path
from octopus_kb_compound import migrate as m, txn

os.umask({umask_val!r})
if {use_fallback!r}:
    def _no_links(*_a, **_kw):
        raise OSError(errno.EOPNOTSUPP, "unsupported")
    os.link = _no_links

def _mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode) & 0o777

root = Path({str(tmp_path)!r})
expected_new = 0o666 & ~{umask_val!r}

for in_place in (False, True):
    v = root / ("inplace" if in_place else "staged")
    (v / "wiki").mkdir(parents=True)
    for name, md in (("r644.md", 0o644), ("r600.md", 0o600), ("r664.md", 0o664)):
        f = v / "wiki" / name
        f.write_text("# " + name + "\\n\\nBody\\n", encoding="utf-8")
        os.chmod(f, md)

    # Assert exact mode is ALREADY in place the instant on_published fires / before fsync_dir!
    observed_at_fsync = {{}}
    real_fsync = txn.fsync_dir
    def _spy_fsync(directory):
        for candidate in Path(directory).iterdir():
            if candidate.name in ("r644.md", "r600.md", "r664.md"):
                observed_at_fsync[(str(candidate),)] = _mode(candidate)
        return real_fsync(directory)
    txn.fsync_dir = _spy_fsync
    try:
        rep = m.normalize_vault(v, apply=True, in_place=in_place)
    finally:
        txn.fsync_dir = real_fsync

    target_root = v if in_place else Path(rep.staging_dir)
    assert _mode(target_root / "wiki" / "r644.md") == 0o644
    assert _mode(target_root / "wiki" / "r600.md") == 0o600
    assert _mode(target_root / "wiki" / "r664.md") == 0o664
    for req in ("AGENTS.md", "wiki/INDEX.md", "wiki/LOG.md"):
        assert _mode(target_root / req) == expected_new
    if in_place:
        bdir = Path(rep.backup_dir)
        assert _mode(bdir) == 0o700
        assert _mode(bdir / "wiki" / "r644.md") == 0o644
        assert _mode(bdir / "wiki" / "r600.md") == 0o600
        assert _mode(bdir / "wiki" / "r664.md") == 0o664
    else:
        assert _mode(Path(rep.staging_dir)) == 0o700
    # Every observed file at fsync_dir already had its exact final mode.
    for (pstr,), obs_mode in observed_at_fsync.items():
        if pstr.endswith("r644.md"):
            assert obs_mode == 0o644, (pstr, oct(obs_mode))
        elif pstr.endswith("r600.md"):
            assert obs_mode == 0o600, (pstr, oct(obs_mode))
        elif pstr.endswith("r664.md"):
            assert obs_mode == 0o664, (pstr, oct(obs_mode))
print("SUBPROCESS_OK")
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_src)
    res = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "SUBPROCESS_OK" in res.stdout


def test_e2_note_tightened_during_fsync_dir_stays_tightened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, x = _setup_public_vault(tmp_path)
    real_fsync = txn.fsync_dir
    seen: list[bool] = []

    def _tighten_during_sync(path: Path) -> None:
        if Path(path) == v and not seen:
            seen.append(True)
            os.chmod(x, 0o600)
        return real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _tighten_during_sync)
    rep = m.normalize_vault(v, apply=True, in_place=True)

    assert seen == [True]
    assert "A.md" in rep.normalized_files
    assert _mode(x) == 0o600


def test_e2_note_tightened_before_later_failure_stays_tightened_conflicts_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v, x = _setup_public_vault(tmp_path)
    real_replace = m._replace_staged_file

    def _tighten_then_fail_next(plan):
        if plan.target == x:
            return real_replace(plan)
        assert x.read_bytes().startswith(b"---")
        os.chmod(x, 0o600)
        raise _eio()

    monkeypatch.setattr(m, "_replace_staged_file", _tighten_then_fail_next)
    rc = cli.main(["normalize-vault", str(v), "--apply", "--in-place"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "A.md" in err
    backups = list((v / ".octopus-kb-migration" / "backups").iterdir())
    assert len(backups) == 1
    assert str(backups[0]) in err
    assert _mode(backups[0]) == 0o700
    assert (backups[0] / "A.md").read_text(encoding="utf-8") == "Original"
    assert x.read_bytes().startswith(b"---")
    assert _mode(x) == 0o600
