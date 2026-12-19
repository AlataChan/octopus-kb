"""RED-first unit tests for v0.7 batch 3 fix round 2 shared helpers (txn.py & store.py)."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

import pytest

from octopus_kb_compound import txn
from octopus_kb_compound.adapters.obsidian.store import _exclusive_create_bytes


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode) & 0o777


def test_exclusive_create_bytes_honors_create_mode_before_writing_and_keeps_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev = os.umask(0o022)
    try:
        # Without create_mode: existing default behavior (0o666 & ~umask == 0o644) is unchanged.
        default_path = tmp_path / "default.md"
        ident_default = _exclusive_create_bytes(default_path, b"default bytes")
        assert _mode(default_path) == 0o644
        st_default = os.lstat(default_path)
        assert ident_default == (st_default.st_dev, st_default.st_ino)
        assert default_path.read_bytes() == b"default bytes"

        # With create_mode=0o600: opened as 0o600 before any byte is written.
        observed_before_write: list[tuple[int, int]] = []
        real_fdopen = os.fdopen

        def _spy_fdopen(fd: int, *args, **kwargs):
            fst = os.fstat(fd)
            observed_before_write.append((stat.S_IMODE(fst.st_mode) & 0o777, fst.st_size))
            return real_fdopen(fd, *args, **kwargs)

        monkeypatch.setattr(os, "fdopen", _spy_fdopen)
        secret_path = tmp_path / "secret.md"
        ident_secret = _exclusive_create_bytes(
            secret_path, b"restricted bytes", create_mode=0o600
        )
        assert observed_before_write == [(0o600, 0)]
        assert _mode(secret_path) == 0o600
        st_secret = os.lstat(secret_path)
        assert ident_secret == (st_secret.st_dev, st_secret.st_ino)
        assert secret_path.read_bytes() == b"restricted bytes"
    finally:
        os.umask(prev)


def test_guarded_replace_on_published_runs_before_fsync_dir_across_all_three_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, tuple[int, int] | None]] = []
    real_fsync_dir = txn.fsync_dir

    def _record_fsync(directory: Path) -> None:
        events.append(("fsync_dir", None))
        real_fsync_dir(directory)

    monkeypatch.setattr(txn, "fsync_dir", _record_fsync)

    # 1. os.link path: on_created fires, then on_published fires, then fsync_dir.
    p_link = tmp_path / "link.md"
    out_link = txn.guarded_replace(
        p_link,
        "absent",
        b"hello",
        create_mode=0o600,
        on_created=lambda ident: events.append(("on_created", ident)),
        on_published=lambda ident: events.append(("on_published", ident)),
    )
    assert out_link.ok and out_link.dev_ino is not None
    assert events == [
        ("on_created", out_link.dev_ino),
        ("on_published", out_link.dev_ino),
        ("fsync_dir", None),
    ]

    # 2. os.replace path: on_published fires right after os.replace, before fsync_dir.
    events.clear()
    import hashlib

    before_sha = hashlib.sha256(b"hello").hexdigest()
    out_rep = txn.guarded_replace(
        p_link,
        before_sha,
        b"updated",
        create_mode=0o600,
        on_published=lambda ident: events.append(("on_published", ident)),
    )
    assert out_rep.ok and out_rep.dev_ino is not None
    assert events == [
        ("on_published", out_rep.dev_ino),
        ("fsync_dir", None),
    ]

    # 3. Fallback exclusive create path: honors create_mode=0o600; on_created fires before
    #    bytes are written, on_published fires after create succeeds and before fsync_dir.
    events.clear()
    prev = os.umask(0o022)
    try:
        monkeypatch.setattr(
            os, "link", lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EOPNOTSUPP, "no links"))
        )
        p_fb = tmp_path / "fallback.md"
        out_fb = txn.guarded_replace(
            p_fb,
            "absent",
            b"secret fallback",
            create_mode=0o600,
            on_created=lambda ident: events.append(("on_created", ident)),
            on_published=lambda ident: events.append(("on_published", ident)),
        )
        assert out_fb.ok and out_fb.dev_ino is not None
        assert _mode(p_fb) == 0o600
        assert events == [
            ("on_created", out_fb.dev_ino),
            ("on_published", out_fb.dev_ino),
            ("fsync_dir", None),
        ]
    finally:
        os.umask(prev)


def test_guarded_replace_on_published_not_called_when_fallback_create_fails_midway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p_fb = tmp_path / "partial.md"
    monkeypatch.setattr(
        os, "link", lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EOPNOTSUPP, "no links"))
    )
    real_fstat = os.fstat

    def _fail_fstat(fd: int):
        st = real_fstat(fd)
        if p_fb.exists() and st.st_ino == p_fb.stat().st_ino:
            raise OSError(errno.EIO, "fstat boom")
        return st

    created_calls: list[tuple[int, int] | None] = []
    published_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "fstat", _fail_fstat)

    with pytest.raises(OSError, match="fstat boom"):
        txn.guarded_replace(
            p_fb,
            "absent",
            b"secret",
            create_mode=0o600,
            on_created=created_calls.append,
            on_published=published_calls.append,
        )

    assert created_calls == [None]
    assert published_calls == []
    assert _mode(p_fb) == 0o600


def test_guarded_replace_expected_ident_and_expected_mode_refuse_mismatch(
    tmp_path: Path,
) -> None:
    import hashlib

    target = tmp_path / "note.md"
    target.write_bytes(b"same content")
    os.chmod(target, 0o644)
    st1 = os.lstat(target)
    ident1 = (st1.st_dev, st1.st_ino)
    sha = hashlib.sha256(b"same content").hexdigest()

    # Mode changed (0o644 -> 0o600) with identical content and inode -> refused.
    os.chmod(target, 0o600)
    out_mode = txn.guarded_replace(
        target,
        sha,
        b"new content",
        create_mode=0o644,
        expected_mode=0o644,
    )
    assert not out_mode.ok and out_mode.reason == "mode_mismatch"
    assert target.read_bytes() == b"same content"
    assert _mode(target) == 0o600

    # Replaced with a different inode holding identical content and 0o600 mode -> refused by ident.
    other = tmp_path / "other.md"
    other.write_bytes(b"same content")
    os.chmod(other, 0o600)
    os.replace(other, target)
    out_ident = txn.guarded_replace(
        target,
        sha,
        b"new content",
        create_mode=0o600,
        expected_ident=ident1,
    )
    assert not out_ident.ok and out_ident.reason == "identity_mismatch"
    assert target.read_bytes() == b"same content"
    assert _mode(target) == 0o600

    # Matching ident + mode + sha -> succeeds.
    st2 = os.lstat(target)
    out_ok = txn.guarded_replace(
        target,
        sha,
        b"new content",
        create_mode=0o600,
        expected_ident=(st2.st_dev, st2.st_ino),
        expected_mode=0o600,
    )
    assert out_ok.ok
    assert target.read_bytes() == b"new content"
    assert _mode(target) == 0o600
