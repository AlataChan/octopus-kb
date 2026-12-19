"""RED-first regression tests for v0.7 batch 3 fix round 1 addendum: M1, M2, M3 (migrate.py)."""

from __future__ import annotations

import errno
import inspect
import os
import stat
from pathlib import Path

import pytest

from octopus_kb_compound import cli, migrate as m, txn


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode) & 0o777


def _current_umask() -> int:
    cur = os.umask(0o022)
    os.umask(cur)
    return cur


def _seed_mode_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    unchanged = vault / "wiki" / "A.md"
    unchanged.write_text("---\ntitle: A\n---\nx\n", encoding="utf-8")
    os.chmod(unchanged, 0o644)

    norm_644 = vault / "wiki" / "B.md"
    norm_644.write_text("# B\n\ntext\n", encoding="utf-8")
    os.chmod(norm_644, 0o644)

    norm_600 = vault / "wiki" / "Secret.md"
    norm_600.write_text("# Secret\n\nprivate text\n", encoding="utf-8")
    os.chmod(norm_600, 0o600)

    norm_640 = vault / "wiki" / "Group.md"
    norm_640.write_text("# Group\n\ngroup text\n", encoding="utf-8")
    os.chmod(norm_640, 0o640)

    norm_664 = vault / "wiki" / "Shared.md"
    norm_664.write_text("# Shared\n\nshared text\n", encoding="utf-8")
    os.chmod(norm_664, 0o664)
    return vault


# --- M1: File permissions ---


def test_m1_staged_and_in_place_preserve_existing_modes_and_use_umask_for_created(
    tmp_path: Path,
) -> None:
    expected_new_mode = 0o666 & ~_current_umask()

    # 1. Staged mode
    v_staged = _seed_mode_vault(tmp_path / "staged")
    rep_s = m.normalize_vault(v_staged, apply=True, in_place=False)
    assert rep_s.staging_dir is not None
    sdir = Path(rep_s.staging_dir)
    assert _mode(sdir / "wiki" / "A.md") == 0o644
    assert _mode(sdir / "wiki" / "B.md") == 0o644
    assert _mode(sdir / "wiki" / "Secret.md") == 0o600
    assert _mode(sdir / "wiki" / "Group.md") == 0o640
    assert _mode(sdir / "wiki" / "Shared.md") == 0o664
    for req in ("AGENTS.md", "wiki/INDEX.md", "wiki/LOG.md"):
        assert _mode(sdir / req) == expected_new_mode

    # 2. In-place mode (live pages + backups)
    v_in = _seed_mode_vault(tmp_path / "inplace")
    rep_i = m.normalize_vault(v_in, apply=True, in_place=True)
    assert rep_i.backup_dir is not None
    bdir = Path(rep_i.backup_dir)
    assert _mode(v_in / "wiki" / "A.md") == 0o644
    assert _mode(v_in / "wiki" / "B.md") == 0o644
    assert _mode(v_in / "wiki" / "Secret.md") == 0o600
    assert _mode(v_in / "wiki" / "Group.md") == 0o640
    assert _mode(v_in / "wiki" / "Shared.md") == 0o664
    assert _mode(bdir / "wiki" / "B.md") == 0o644
    assert _mode(bdir / "wiki" / "Secret.md") == 0o600
    assert _mode(bdir / "wiki" / "Group.md") == 0o640
    assert _mode(bdir / "wiki" / "Shared.md") == 0o664
    for req in ("AGENTS.md", "wiki/INDEX.md", "wiki/LOG.md"):
        assert _mode(v_in / req) == expected_new_mode

    # 3. Strict umask (0o077): existing 0o644 still keeps 0o644 (without widening),
    # while newly created required pages honor 0o666 & ~0o077 == 0o600.
    old_umask = os.umask(0o077)
    try:
        v_strict = _seed_mode_vault(tmp_path / "strict_umask")
        m.normalize_vault(v_strict, apply=True, in_place=True)
        assert _mode(v_strict / "wiki" / "B.md") == 0o644
        assert _mode(v_strict / "wiki" / "Secret.md") == 0o600
        for req in ("AGENTS.md", "wiki/INDEX.md", "wiki/LOG.md"):
            assert _mode(v_strict / req) == 0o600
    finally:
        os.umask(old_umask)


def test_m1_existing_page_is_never_briefly_wider_than_final_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "AGENTS.md").write_text("---\ntitle: A\n---\n", encoding="utf-8")
    (vault / "wiki" / "INDEX.md").write_text("---\ntitle: I\n---\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("---\ntitle: L\n---\n", encoding="utf-8")
    secret = vault / "wiki" / "Secret.md"
    secret.write_text("# Secret\n\nBody\n", encoding="utf-8")
    os.chmod(secret, 0o600)

    observed_create_modes: list[tuple[Path, int]] = []
    real_open = os.open

    def _spy_open(path, flags, mode=0o777, *args, **kwargs):
        if flags & os.O_CREAT:
            observed_create_modes.append((Path(path), mode))
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", _spy_open)
    m.normalize_vault(vault, apply=True, in_place=True)

    assert observed_create_modes
    for opened_path, open_mode in observed_create_modes:
        assert (open_mode & ~0o600) == 0, f"{opened_path} opened wider than 0o600: {oct(open_mode)}"
    assert _mode(secret) == 0o600


def test_m1_rollback_preserves_existing_page_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    b = vault / "wiki" / "B.md"
    b.write_text("# B\n\ntext\n", encoding="utf-8")
    os.chmod(b, 0o644)
    before = b.read_bytes()

    real_fsync = txn.fsync_dir
    hit = {"count": 0}

    def _fail_on_agents_dir(path: Path) -> None:
        if Path(path) == vault and hit["count"] == 0:
            hit["count"] += 1
            raise OSError(errno.EIO, "synthetic fsync error on vault root")
        real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _fail_on_agents_dir)
    with pytest.raises(OSError):
        m.normalize_vault(vault, apply=True, in_place=True)

    assert hit["count"] == 1
    assert b.read_bytes() == before
    assert _mode(b) == 0o644


# --- M2: Late write error (fsync_dir failure after replace and after exclusive create) ---


def test_m2_fsync_error_after_replace_on_first_file_rolls_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "A.md").write_text("---\ntitle: A\n---\nx\n", encoding="utf-8")
    b = vault / "wiki" / "B.md"
    b.write_text("# B\n\ntext\n", encoding="utf-8")
    os.chmod(b, 0o644)
    before = b.read_bytes()

    real_fsync = txn.fsync_dir
    injected = {"n": 0}

    def _fail_once(path: Path) -> None:
        if Path(path) == vault / "wiki" and injected["n"] == 0:
            injected["n"] = 1
            raise OSError(errno.EIO, "synthetic fsync error")
        real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _fail_once)
    with pytest.raises(OSError, match="synthetic fsync error"):
        m.normalize_vault(vault, apply=True, in_place=True)

    assert injected["n"] == 1
    assert b.read_bytes() == before
    assert _mode(b) == 0o644
    assert sorted(p.name for p in (vault / "wiki").iterdir()) == ["A.md", "B.md"]
    assert not (vault / "AGENTS.md").exists()


def test_m2_fsync_error_after_replace_on_later_file_rolls_back_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    a = vault / "wiki" / "A.md"
    b = vault / "wiki" / "B.md"
    a.write_text("# A\n\nalpha\n", encoding="utf-8")
    b.write_text("# B\n\nbeta\n", encoding="utf-8")
    os.chmod(a, 0o640)
    os.chmod(b, 0o644)
    before_a, before_b = a.read_bytes(), b.read_bytes()

    real_fsync = txn.fsync_dir
    calls = {"wiki": 0}

    def _fail_on_second_wiki_fsync(path: Path) -> None:
        if Path(path) == vault / "wiki":
            calls["wiki"] += 1
            if calls["wiki"] == 2:
                raise OSError(errno.EIO, "synthetic fsync error on B")
        real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _fail_on_second_wiki_fsync)
    with pytest.raises(OSError, match="synthetic fsync error on B"):
        m.normalize_vault(vault, apply=True, in_place=True)

    assert a.read_bytes() == before_a and _mode(a) == 0o640
    assert b.read_bytes() == before_b and _mode(b) == 0o644
    assert not (vault / "AGENTS.md").exists()


def test_m2_fsync_error_after_exclusive_create_on_first_file_unlinks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    # Existing page already has frontmatter, so AGENTS.md (exclusive create) is the FIRST write.
    (vault / "wiki" / "A.md").write_text("---\ntitle: A\n---\nx\n", encoding="utf-8")

    real_fsync = txn.fsync_dir
    injected = {"n": 0}

    def _fail_once_on_root(path: Path) -> None:
        if Path(path) == vault and injected["n"] == 0:
            injected["n"] = 1
            raise OSError(errno.EIO, "synthetic fsync on create")
        real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _fail_once_on_root)
    with pytest.raises(OSError, match="synthetic fsync on create"):
        m.normalize_vault(vault, apply=True, in_place=True)

    assert injected["n"] == 1
    assert not (vault / "AGENTS.md").exists()
    assert not (vault / "wiki" / "INDEX.md").exists()
    assert not (vault / "wiki" / "LOG.md").exists()


def test_m2_fsync_error_after_exclusive_create_on_later_file_rolls_back_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    b = vault / "wiki" / "B.md"
    b.write_text("# B\n\ntext\n", encoding="utf-8")
    os.chmod(b, 0o644)
    before_b = b.read_bytes()

    real_fsync = txn.fsync_dir
    wiki_fsyncs = {"n": 0}

    def _fail_on_index_create(path: Path) -> None:
        if Path(path) == vault / "wiki":
            wiki_fsyncs["n"] += 1
            # 1st wiki fsync = B.md replace; 2nd wiki fsync = wiki/INDEX.md exclusive create.
            if wiki_fsyncs["n"] == 2:
                raise OSError(errno.EIO, "synthetic fsync on INDEX create")
        real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _fail_on_index_create)
    with pytest.raises(OSError, match="synthetic fsync on INDEX create"):
        m.normalize_vault(vault, apply=True, in_place=True)

    assert b.read_bytes() == before_b and _mode(b) == 0o644
    assert not (vault / "AGENTS.md").exists()
    assert not (vault / "wiki" / "INDEX.md").exists()
    assert not (vault / "wiki" / "LOG.md").exists()


def test_m2_unrestorable_page_names_file_and_backup_dir_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    b = vault / "wiki" / "B.md"
    b.write_text("# B\n\ntext\n", encoding="utf-8")
    before_b = b.read_bytes()

    real_fsync = txn.fsync_dir

    def _always_fail_wiki_fsync(path: Path) -> None:
        if Path(path) == vault / "wiki":
            raise OSError(errno.EIO, "persistent wiki fsync error")
        real_fsync(path)

    monkeypatch.setattr(txn, "fsync_dir", _always_fail_wiki_fsync)
    rc = cli.main(["normalize-vault", str(vault), "--apply", "--in-place"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "wiki/B.md" in err
    backups = list((vault / ".octopus-kb-migration" / "backups").iterdir())
    assert len(backups) == 1
    assert str(backups[0]) in err
    assert (backups[0] / "wiki" / "B.md").read_bytes() == before_b


# --- M3: Simplification ---


def test_m3_no_active_plans_registry_and_replace_staged_file_takes_plan_directly() -> None:
    assert not hasattr(m, "_ACTIVE_PLANS")
    params = list(inspect.signature(m._replace_staged_file).parameters)
    assert params == ["plan"]
