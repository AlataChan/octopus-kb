"""v0.7 batch 2 (I2): --keep-original archival to raw/originals/ and source metadata guarantees."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from octopus_kb_compound import ingest
from octopus_kb_compound.cli import main
from octopus_kb_compound.proposals import ValidateInputError
from octopus_kb_compound.txn import MutationOutcome, guarded_replace as real_guarded_replace
from tests.test_apply import _seed


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def test_i2_without_keep_original_records_hash_and_basename_only(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    deep_dir = tmp_path / "deep" / "secret-folder"
    deep_dir.mkdir(parents=True)
    src = deep_dir / "quarterly-two.docx"
    src.write_bytes((FIXTURES_DIR / "two.docx").read_bytes())
    expected_sha = hashlib.sha256(src.read_bytes()).hexdigest()

    rc = main(["ingest-file", str(src.resolve()), "--vault", str(vault)])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert "original_path:" not in cap.out
    assert not (vault / "raw" / "originals").exists()

    page = Path(cap.out.splitlines()[0].strip())
    fm_text = page.read_text(encoding="utf-8").split("---\n", 2)[1]
    fm = yaml.safe_load(fm_text)

    assert fm["source_sha256"] == expected_sha
    assert fm["source_file"] == "quarterly-two.docx"
    assert str(src.resolve()) not in fm_text
    assert str(deep_dir.resolve()) not in fm_text
    assert "secret-folder" not in fm_text


def test_i2_with_keep_original_copies_binary_and_follows_collision_stem(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    deep_dir = tmp_path / "incoming" / "private-path"
    deep_dir.mkdir(parents=True)
    src = deep_dir / "TwoCopy.DOCX"
    raw_bytes = (FIXTURES_DIR / "two.docx").read_bytes()
    src.write_bytes(raw_bytes)
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()

    rc1 = main(["ingest-file", str(src.resolve()), "--vault", str(vault), "--keep-original"])
    cap1 = capsys.readouterr()
    assert rc1 == 0, cap1.err
    page1 = Path(cap1.out.splitlines()[0].strip())
    assert page1 == vault / "raw" / "sample.md"

    orig1 = vault / "raw" / "originals" / "sample.docx"
    assert orig1.is_file()
    assert orig1.read_bytes() == raw_bytes
    assert f"original_path: {orig1}" in cap1.out

    fm1_text = page1.read_text(encoding="utf-8").split("---\n", 2)[1]
    fm1 = yaml.safe_load(fm1_text)
    assert fm1["source_sha256"] == expected_sha
    assert fm1["source_file"] == "TwoCopy.DOCX"
    assert str(src.resolve()) not in fm1_text
    assert "private-path" not in fm1_text

    # Second ingest collides on sample -> sample-2.md and raw/originals/sample-2.docx
    rc2 = main(["ingest-file", str(src.resolve()), "--vault", str(vault), "--keep-original"])
    cap2 = capsys.readouterr()
    assert rc2 == 0, cap2.err
    page2 = Path(cap2.out.splitlines()[0].strip())
    assert page2 == vault / "raw" / "sample-2.md"
    orig2 = vault / "raw" / "originals" / "sample-2.docx"
    assert orig2.is_file()
    assert orig2.read_bytes() == raw_bytes


def test_i2_keep_original_extensionless_and_direct_abs_source_file_sanitized(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    no_ext = tmp_path / "README"
    no_ext.write_text("# Plain Note\n\nBody text.\n", encoding="utf-8")

    rc = main(["ingest-file", str(no_ext), "--vault", str(vault), "--keep-original"])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    orig = vault / "raw" / "originals" / "plain-note"
    assert orig.is_file()
    assert orig.read_bytes() == no_ext.read_bytes()

    # Direct generate_raw_page strips any absolute path passed in metadata["source_file"]
    direct = ingest.generate_raw_page(
        "# Sanitized\n\nBody.\n",
        {
            "title": "Sanitized",
            "source_file": "/Users/alice/private/report.docx",
            "source_sha256": "a" * 64,
            "ingest_method": "markitdown",
        },
        vault / "raw",
        vault=vault,
    )
    fm_text = direct.read_text(encoding="utf-8").split("---\n", 2)[1]
    fm = yaml.safe_load(fm_text)
    assert fm["source_file"] == "report.docx"
    assert "/Users/alice" not in fm_text


def test_i2_symlinked_originals_dir_and_hardlinked_leaf_refuse_and_rollback_assets(
    tmp_path: Path, capsys
):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault_sym")
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / "raw" / "originals").symlink_to(outside)

    rc = main(
        ["ingest-file", str(FIXTURES_DIR / "two.docx"), "--vault", str(vault), "--keep-original"]
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert "control_tree_unsafe" in err
    assert list(outside.iterdir()) == []
    assert not (vault / "raw" / "sample.md").exists()
    # Any newly created assets from the failed ingest must also be cleaned up
    assert not (vault / "raw" / "assets" / "sample").exists()

    # Hard-linked leaf inside raw/originals/ refuses
    vault2 = _seed(tmp_path / "vault_hl")
    orig_dir = vault2 / "raw" / "originals"
    orig_dir.mkdir(parents=True)
    decoy = tmp_path / "decoy.docx"
    decoy.write_bytes((FIXTURES_DIR / "two.docx").read_bytes())
    os.link(decoy, orig_dir / "sample.docx")

    rc2 = main(
        ["ingest-file", str(FIXTURES_DIR / "two.docx"), "--vault", str(vault2), "--keep-original"]
    )
    err2 = capsys.readouterr().err
    assert rc2 == 2
    assert "control_tree_unsafe" in err2
    assert not (vault2 / "raw" / "sample.md").exists()
    assert not (vault2 / "raw" / "assets" / "sample").exists()


def test_i2_page_write_failure_cleans_up_new_original_and_keeps_reused_original(tmp_path: Path):
    pytest.importorskip("markitdown")
    fixture = FIXTURES_DIR / "two.docx"
    raw_bytes = fixture.read_bytes()

    # Case 1: new original copy is cleaned up when raw page write fails
    vault1 = _seed(tmp_path / "v1")

    def fail_on_md(path: Path, expected, data: bytes, **kwargs):
        if path.suffix == ".md":
            return MutationOutcome(ok=False, reason="target_already_exists")
        return real_guarded_replace(path, expected, data, **kwargs)

    with patch.object(ingest, "guarded_replace", side_effect=fail_on_md):
        with pytest.raises(ValidateInputError, match=r"ingest_destination_conflict"):
            ingest.ingest_file(fixture, vault1, keep_original=True)

    assert not (vault1 / "raw" / "originals" / "sample.docx").exists()
    assert not (vault1 / "raw" / "assets" / "sample").exists()
    assert not (vault1 / "raw" / "sample.md").exists()

    # Case 2: pre-existing identical original is reused and NOT deleted if page write fails
    vault2 = _seed(tmp_path / "v2")
    pre_orig = vault2 / "raw" / "originals" / "sample.docx"
    pre_orig.parent.mkdir(parents=True)
    pre_orig.write_bytes(raw_bytes)

    with patch.object(ingest, "guarded_replace", side_effect=fail_on_md):
        with pytest.raises(ValidateInputError, match=r"ingest_destination_conflict"):
            ingest.ingest_file(fixture, vault2, keep_original=True)

    assert pre_orig.is_file() and pre_orig.read_bytes() == raw_bytes
    assert not (vault2 / "raw" / "sample.md").exists()


def test_e2_concurrent_ingests_serialized_by_vault_ingest_lock(tmp_path: Path):
    import base64
    import threading

    from octopus_kb_compound.proposals import ValidateRuntimeError
    from tests.test_v07_b2_i1_docx_images import _PNG_BYTES

    vault = _seed(tmp_path / "vault_threads")
    body = f"![ok](data:image/png;base64,{base64.b64encode(_PNG_BYTES).decode('ascii')})"

    barrier = threading.Barrier(2)
    results: list[ingest.IngestResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker():
        try:
            barrier.wait(timeout=5)
            res = ingest._write_raw_page_with_result(
                body,
                {"original_format": "docx", "title": "Sample"},
                vault / "raw",
                vault=vault,
                original_bytes=b"original-bytes",
                original_ext="docx",
            )
            with lock:
                results.append(res)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors, errors
    assert len(results) == 2
    stems = sorted(r.path.stem for r in results)
    assert stems == ["sample", "sample-2"]
    assert (vault / ".octopus-kb" / "locks" / "ingest.lock").is_file()
    for res in results:
        assert res.path.is_file()
        assert res.original_path is not None and res.original_path.is_file()
        assert len(list((vault / "raw" / "assets" / res.path.stem).glob("*.png"))) == 1

    # Same-thread re-entrant ingest refuses via vault_lock_already_held without deleting dependencies
    vault_re = _seed(tmp_path / "vault_reentrant")
    real_replace = ingest.guarded_replace
    nested_errors: list[BaseException] = []

    def interleave(dest, *args, **kwargs):
        if dest.suffix == ".md" and not nested_errors:
            try:
                with patch.object(ingest, "guarded_replace", real_replace):
                    ingest._write_raw_page_with_result(
                        body,
                        {"original_format": "docx", "title": "Sample"},
                        vault_re / "raw",
                        vault=vault_re,
                        original_bytes=b"original-bytes",
                        original_ext="docx",
                    )
            except BaseException as exc:
                nested_errors.append(exc)
                raise
        return real_replace(dest, *args, **kwargs)

    with patch.object(ingest, "guarded_replace", side_effect=interleave):
        with pytest.raises(ValidateRuntimeError, match="vault_lock_already_held"):
            ingest._write_raw_page_with_result(
                body,
                {"original_format": "docx", "title": "Sample"},
                vault_re / "raw",
                vault=vault_re,
                original_bytes=b"original-bytes",
                original_ext="docx",
            )
    assert nested_errors and isinstance(nested_errors[0], ValidateRuntimeError)
    # Page did not publish, so outer cleanup removed its own unreferenced assets & original
    assert not (vault_re / "raw" / "sample.md").exists()
    assert not list((vault_re / "raw").rglob("*.png"))
    assert not list((vault_re / "raw").rglob("*.docx"))


def test_e2_post_publish_dir_sync_error_keeps_page_assets_and_original(tmp_path: Path):
    import base64
    import errno

    from octopus_kb_compound import txn
    from tests.test_v07_b2_i1_docx_images import _PNG_BYTES

    vault = _seed(tmp_path / "vault_sync")
    body = f"![ok](data:image/png;base64,{base64.b64encode(_PNG_BYTES).decode('ascii')})"
    real_fsync_dir = txn.fsync_dir

    def fail_after_page(path: Path):
        if path == vault / "raw" and (path / "sample.md").exists():
            raise OSError(errno.EIO, "page directory sync")
        return real_fsync_dir(path)

    with patch.object(txn, "fsync_dir", side_effect=fail_after_page):
        with pytest.raises(OSError, match="page directory sync"):
            ingest._write_raw_page_with_result(
                body,
                {"original_format": "docx", "title": "Sample"},
                vault / "raw",
                vault=vault,
                original_bytes=b"original-bytes",
                original_ext="docx",
            )

    # Once the page name exists, its dependencies MUST remain intact
    assert (vault / "raw" / "sample.md").is_file()
    assert len(list((vault / "raw" / "assets" / "sample").glob("*.png"))) == 1
    assert (vault / "raw" / "originals" / "sample.docx").read_bytes() == b"original-bytes"


def test_e2_single_snapshot_and_single_open_matches_hash_backup_and_converted_body(tmp_path: Path):
    pytest.importorskip("markitdown")
    import shutil

    vault = _seed(tmp_path / "vault_snap")
    src = tmp_path / "edited.docx"
    two_bytes = (FIXTURES_DIR / "two.docx").read_bytes()
    shutil.copyfile(FIXTURES_DIR / "two.docx", src)

    real_convert = ingest.convert_file_to_markdown
    real_open = os.open
    src_opens = 0

    def counting_open(path, *args, **kwargs):
        nonlocal src_opens
        if Path(path) == src:
            src_opens += 1
        return real_open(path, *args, **kwargs)

    def mutate_during_convert(*args, **kwargs):
        shutil.copyfile(FIXTURES_DIR / "alt.docx", src)
        return real_convert(*args, **kwargs)

    with patch("os.open", side_effect=counting_open):
        with patch.object(ingest, "convert_file_to_markdown", side_effect=mutate_during_convert):
            result = ingest.ingest_file(src, vault, keep_original=True)

    assert src_opens == 1
    page_text = result.path.read_text(encoding="utf-8")
    meta = yaml.safe_load(page_text.split("---\n", 2)[1])
    assert result.original_path is not None
    orig_bytes = result.original_path.read_bytes()
    assert orig_bytes == two_bytes
    assert meta["source_sha256"] == hashlib.sha256(orig_bytes).hexdigest()
    # Converted body came from the same snapshot (two.docx has empty alt, alt.docx has "Fig [1] chart")
    assert "Fig [1] chart" not in page_text


def test_f3_visible_page_collision_keeps_dependencies_and_reports_ingest_retained(
    tmp_path: Path, capsys
):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault_collision")
    real_replace = ingest.guarded_replace

    def replica_writes_page_first(path: Path, *args, **kwargs):
        if path.suffix == ".md":
            # Simulate a replica delivering the same page right before exclusive create
            path.write_bytes(args[1])
        return real_replace(path, *args, **kwargs)

    with patch.object(ingest, "guarded_replace", side_effect=replica_writes_page_first):
        with pytest.raises(ValidateInputError) as caught:
            ingest.ingest_file(FIXTURES_DIR / "two.docx", vault, keep_original=True)

    err_msg = str(caught.value)
    err_stderr = capsys.readouterr().err
    assert "ingest_destination_conflict" in err_msg
    assert "ingest_retained:" in err_msg
    assert "ingest_retained:" in err_stderr

    page = vault / "raw" / "sample.md"
    assert page.is_file()
    assert "assets/sample/" in page.read_text(encoding="utf-8")
    pngs = list((vault / "raw" / "assets" / "sample").glob("*.png"))
    origs = list((vault / "raw" / "originals").glob("*.docx"))
    assert len(pngs) == 1
    assert len(origs) == 1
    assert str(pngs[0]) in err_stderr and str(origs[0]) in err_stderr


def test_f3_lstat_error_on_page_keeps_dependencies_and_reports_ingest_retained(
    tmp_path: Path, capsys
):
    import base64
    import errno

    from tests.test_v07_b2_i1_docx_images import _PNG_BYTES

    vault = _seed(tmp_path / "vault_lstat_err")
    body = f"![ok](data:image/png;base64,{base64.b64encode(_PNG_BYTES).decode('ascii')})"
    real_lstat = os.lstat
    armed = False

    def fail_on_md(path: Path, expected, data: bytes, **kwargs):
        nonlocal armed
        if path.suffix == ".md":
            armed = True
            return MutationOutcome(ok=False, reason="target_already_exists")
        return real_guarded_replace(path, expected, data, **kwargs)

    def lstat_eio(path, *args, **kwargs):
        if armed and Path(path) == vault / "raw" / "sample.md":
            raise OSError(errno.EIO, "lstat io error")
        return real_lstat(path, *args, **kwargs)

    with patch.object(ingest, "guarded_replace", side_effect=fail_on_md):
        with patch.object(ingest.os, "lstat", side_effect=lstat_eio):
            with pytest.raises(ValidateInputError) as caught:
                ingest._write_raw_page_with_result(
                    body,
                    {"original_format": "docx", "title": "Sample"},
                    vault / "raw",
                    vault=vault,
                    original_bytes=b"orig",
                    original_ext="docx",
                )

    err_stderr = capsys.readouterr().err
    assert "ingest_retained:" in str(caught.value)
    assert "ingest_retained:" in err_stderr
    assert len(list((vault / "raw" / "assets" / "sample").glob("*.png"))) == 1
    assert (vault / "raw" / "originals" / "sample.docx").read_bytes() == b"orig"


def test_f3_original_and_asset_sync_error_before_page_cleans_up_and_allows_retry(tmp_path: Path):
    pytest.importorskip("markitdown")
    import errno

    from octopus_kb_compound import txn

    # Case 1: directory fsync fails right after original file exclusive create (before page exists)
    vault1 = _seed(tmp_path / "vault_orig_sync")
    real_sync = txn.fsync_dir

    def fail_orig_sync(p: Path):
        if p == vault1 / "raw" / "originals" and (p / "sample.docx").exists():
            raise OSError(errno.EIO, "sync")
        return real_sync(p)

    with patch.object(txn, "fsync_dir", side_effect=fail_orig_sync):
        with pytest.raises(OSError, match="sync"):
            ingest.ingest_file(FIXTURES_DIR / "two.docx", vault1, keep_original=True)

    assert not (vault1 / "raw" / "sample.md").exists()
    assert not (vault1 / "raw" / "originals" / "sample.docx").exists()
    assert not list((vault1 / "raw").rglob("*.png"))
    # Subsequent ingest with a different document of the same title succeeds cleanly
    res1 = ingest.ingest_file(FIXTURES_DIR / "alt.docx", vault1, keep_original=True)
    assert res1.path == vault1 / "raw" / "sample.md"
    assert res1.original_path == vault1 / "raw" / "originals" / "sample.docx"
    assert res1.original_path.read_bytes() == (FIXTURES_DIR / "alt.docx").read_bytes()

    # Case 2: directory fsync fails right after asset file exclusive create (before page exists)
    vault2 = _seed(tmp_path / "vault_asset_sync")

    def fail_asset_sync(p: Path):
        if p == vault2 / "raw" / "assets" / "sample" and any(p.glob("*.png")):
            raise OSError(errno.EIO, "asset sync")
        return real_sync(p)

    with patch.object(txn, "fsync_dir", side_effect=fail_asset_sync):
        with pytest.raises(OSError, match="asset sync"):
            ingest.ingest_file(FIXTURES_DIR / "two.docx", vault2, keep_original=True)

    assert not (vault2 / "raw" / "sample.md").exists()
    assert not list((vault2 / "raw").rglob("*.png"))


def test_f3_cleanup_unpublished_only_removes_matching_dev_ino(tmp_path: Path, capsys):
    page = tmp_path / "raw" / "missing.md"
    page.parent.mkdir(parents=True)
    f_mine = tmp_path / "raw" / "mine.png"
    f_replaced = tmp_path / "raw" / "replaced.png"
    f_mine.write_bytes(b"mine")
    f_replaced.write_bytes(b"old")
    st_mine = os.lstat(f_mine)
    st_replaced = os.lstat(f_replaced)

    # Another writer replaces f_replaced with a new inode
    other = tmp_path / "new.png"
    other.write_bytes(b"new-writer")
    os.replace(other, f_replaced)

    retained = ingest._cleanup_unpublished(
        page,
        [
            (f_mine, (st_mine.st_dev, st_mine.st_ino)),
            (f_replaced, (st_replaced.st_dev, st_replaced.st_ino)),
        ],
    )
    err = capsys.readouterr().err
    assert not f_mine.exists()
    assert f_replaced.read_bytes() == b"new-writer"
    assert retained == [f_replaced]
    assert f"ingest_retained:{f_replaced}" in err
