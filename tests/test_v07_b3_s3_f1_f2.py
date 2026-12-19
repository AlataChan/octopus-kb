"""RED-first regression tests for v0.7 batch 3 S3 items 2 & 3 (T6 F1 absent_guard, F2 O_NONBLOCK)."""

from __future__ import annotations

import errno
import hashlib
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

import octopus_kb_compound.ingest as ingest_mod
import octopus_kb_compound.txn as txn_mod
from octopus_kb_compound.txn import guarded_unlink


def _make_file(path: Path, payload: bytes) -> tuple[Path, tuple[int, int], str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    st = os.lstat(path)
    return path, (st.st_dev, st.st_ino), hashlib.sha256(payload).hexdigest()


def test_f1_guarded_unlink_absent_guard_is_keyword_only_and_stops_when_page_published_after_content_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sig = inspect.signature(guarded_unlink)
    assert "absent_guard" in sig.parameters
    assert sig.parameters["absent_guard"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["absent_guard"].default is None

    img_bytes = b"\x89PNG\r\n\x1a\nf1-image-bytes"
    img_path, dev_ino, sha = _make_file(tmp_path / "assets" / "img.png", img_bytes)
    page_path = tmp_path / "raw" / "page.md"

    real_read_fd_all = txn_mod._read_fd_all
    published = {"done": False}

    def _publish_after_content_read(fd: int) -> bytes:
        data = real_read_fd_all(fd)
        if not published["done"]:
            page_path.parent.mkdir(parents=True, exist_ok=True)
            page_path.write_text("# Published mid-cleanup\n", encoding="utf-8")
            published["done"] = True
        return data

    monkeypatch.setattr(txn_mod, "_read_fd_all", _publish_after_content_read)

    outcome = guarded_unlink(img_path, dev_ino, expected_sha=sha, absent_guard=page_path)
    assert published["done"] is True
    assert outcome.ok is False
    assert outcome.reason == "guard_present"
    assert img_path.read_bytes() == img_bytes


def test_f1_guarded_unlink_returns_guard_present_when_guard_cannot_be_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img_bytes = b"image-unverifiable-guard"
    img_path, dev_ino, sha = _make_file(tmp_path / "assets" / "img.png", img_bytes)
    guard_path = tmp_path / "raw" / "unreadable.md"

    real_lstat = os.lstat

    def _fail_guard_lstat(path, *args, **kwargs):
        if Path(path) == guard_path:
            raise OSError(errno.EIO, "guard stat I/O failure")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", _fail_guard_lstat)

    outcome = guarded_unlink(img_path, dev_ino, expected_sha=sha, absent_guard=guard_path)
    assert outcome.ok is False
    assert outcome.reason == "guard_present"
    assert img_path.read_bytes() == img_bytes


def test_f1_cleanup_unpublished_stops_on_guard_present_and_reports_all_remaining_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset_dir = tmp_path / "raw" / "assets" / "doc"
    a1_path, a1_id, a1_sha = _make_file(asset_dir / "a1.png", b"img-one")
    a2_path, a2_id, a2_sha = _make_file(asset_dir / "a2.png", b"img-two")
    orig_path, orig_id, orig_sha = _make_file(tmp_path / "raw" / "originals" / "doc.docx", b"orig-docx")
    page_path = tmp_path / "raw" / "doc.md"

    real_read_fd_all = txn_mod._read_fd_all
    read_calls: list[int] = []

    def _publish_during_first_file_read(fd: int) -> bytes:
        data = real_read_fd_all(fd)
        read_calls.append(len(data))
        # Publish the page right after the content read of the first cleanup target (orig_path).
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text("# Published!\n", encoding="utf-8")
        return data

    monkeypatch.setattr(txn_mod, "_read_fd_all", _publish_during_first_file_read)

    created = [
        (a1_path, a1_id, a1_sha),
        (a2_path, a2_id, a2_sha),
        (orig_path, orig_id, orig_sha),
    ]
    retained = ingest_mod._cleanup_unpublished(page_path, created, created_dirs=(asset_dir,))
    stderr = capsys.readouterr().err

    # Cleanup stopped after the very first guarded_unlink saw guard_present:
    # only one file was even read, and ALL three files survived and were reported.
    assert len(read_calls) == 1
    assert retained == [a1_path, a2_path, orig_path]
    assert a1_path.read_bytes() == b"img-one"
    assert a2_path.read_bytes() == b"img-two"
    assert orig_path.read_bytes() == b"orig-docx"
    assert asset_dir.is_dir()
    assert f"ingest_retained:{a1_path},{a2_path},{orig_path}" in stderr


def test_f1_cleanup_unpublished_stops_when_guard_becomes_unverifiable_mid_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset_dir = tmp_path / "raw" / "assets" / "doc"
    a1_path, a1_id, a1_sha = _make_file(asset_dir / "a1.png", b"img-one")
    a2_path, a2_id, a2_sha = _make_file(asset_dir / "a2.png", b"img-two")
    page_path = tmp_path / "raw" / "doc.md"

    real_lstat = os.lstat
    guard_checks = {"count": 0}

    def _lstat_fails_on_second_guard_check(path, *args, **kwargs):
        if Path(path) == page_path:
            guard_checks["count"] += 1
            if guard_checks["count"] == 1:
                raise FileNotFoundError(errno.ENOENT, "not yet")
            raise OSError(errno.EACCES, "cannot check guard")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", _lstat_fails_on_second_guard_check)

    created = [
        (a1_path, a1_id, a1_sha),
        (a2_path, a2_id, a2_sha),
    ]
    retained = ingest_mod._cleanup_unpublished(page_path, created, created_dirs=(asset_dir,))
    stderr = capsys.readouterr().err

    assert guard_checks["count"] == 2
    assert retained == [a1_path, a2_path]
    assert a1_path.read_bytes() == b"img-one"
    assert a2_path.read_bytes() == b"img-two"
    assert f"ingest_retained:{a1_path},{a2_path}" in stderr


def test_f1_control_absent_guard_missing_allows_normal_unlink(tmp_path: Path) -> None:
    img_path, dev_ino, sha = _make_file(tmp_path / "assets" / "img.png", b"normal-bytes")
    missing_page = tmp_path / "raw" / "absent.md"

    outcome = guarded_unlink(img_path, dev_ino, expected_sha=sha, absent_guard=missing_page)
    assert outcome.ok is True
    assert not img_path.exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo not available on this platform")
def test_f2_guarded_unlink_and_cleanup_do_not_block_on_named_pipe(tmp_path: Path) -> None:
    # Run in a bounded subprocess so a blocking open() fails fast instead of hanging pytest.
    script = """
import hashlib, os, stat, sys
from pathlib import Path
from octopus_kb_compound.txn import guarded_unlink
from octopus_kb_compound.ingest import _cleanup_unpublished

tmp = Path(sys.argv[1])
target = tmp / "asset.png"
target.write_bytes(b"original-image")
orig_st = os.lstat(target)
orig_ident = (orig_st.st_dev, orig_st.st_ino)
orig_sha = hashlib.sha256(b"original-image").hexdigest()

# Swap the file for a named pipe (FIFO) with no writer.
target.unlink()
os.mkfifo(target)
fifo_st = os.lstat(target)
assert stat.S_ISFIFO(fifo_st.st_mode)

# 1. Direct guarded_unlink with expected_sha must not block and must refuse non-regular FIFO.
out1 = guarded_unlink(target, orig_ident, expected_sha=orig_sha)
assert out1.ok is False and out1.reason == "identity_mismatch", out1
assert stat.S_ISFIFO(os.lstat(target).st_mode)

# 2. Even if expected_ident happened to match the FIFO's inode, fstat S_ISREG still refuses it without blocking.
out2 = guarded_unlink(target, (fifo_st.st_dev, fifo_st.st_ino), expected_sha=orig_sha)
assert out2.ok is False and out2.reason == "identity_mismatch", out2
assert stat.S_ISFIFO(os.lstat(target).st_mode)

# 3. _cleanup_unpublished also finishes immediately and reports the FIFO in ingest_retained.
retained = _cleanup_unpublished(tmp / "absent-page.md", [(target, orig_ident, orig_sha)])
assert retained == [target], retained
assert stat.S_ISFIFO(os.lstat(target).st_mode)
print("FIFO_OK")
"""
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=3.0,
        env=env,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "FIFO_OK" in proc.stdout
    assert f"ingest_retained:{tmp_path / 'asset.png'}" in proc.stderr
