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
