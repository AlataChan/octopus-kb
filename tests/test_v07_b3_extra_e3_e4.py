"""RED-first regression tests for v0.7 batch 3 extra round: E3 (stable read) & E4 (UTF-8 + failure reasons)."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from octopus_kb_compound import cli, migrate as m


def _make_vault(tmp_path: Path) -> Path:
    v = tmp_path / "v"
    v.mkdir()
    return v


# --- E3: Stable read (stat_stamp before/after + size match, no retry) ---


@pytest.mark.parametrize("has_frontmatter", [False, True])
@pytest.mark.parametrize("in_place", [False, True])
def test_e3_mid_read_save_is_inspection_failure_no_mixed_output_no_run_dir_no_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    has_frontmatter: bool,
    in_place: bool,
) -> None:
    v = _make_vault(tmp_path)
    x = v / "A.md"
    prefix = b"---\ntitle: Genuine\n---\n" if has_frontmatter else b""
    original = prefix + b"A" * (131072 - len(prefix))
    edited = prefix + b"B" * (131072 - len(prefix))
    x.write_bytes(original)

    real_read = os.read
    real_open = os.open
    open_count = {"n": 0}
    rewrote = {"done": False}

    def _spy_open(path, *args, **kwargs):
        if Path(path) == x:
            open_count["n"] += 1
        return real_open(path, *args, **kwargs)

    def _rewrite_mid_read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if not rewrote["done"] and os.fstat(fd).st_ino == x.stat().st_ino:
            rewrote["done"] = True
            x.write_bytes(edited)
        return data

    monkeypatch.setattr(os, "open", _spy_open)
    monkeypatch.setattr(os, "read", _rewrite_mid_read)

    argv = ["normalize-vault", str(v), "--apply"] + (["--in-place"] if in_place else [])
    rc = cli.main(argv)
    out = capsys.readouterr().out

    assert rewrote["done"]
    assert open_count["n"] == 1, "must not retry unstable read"
    assert rc == 2
    assert "inspection_failure\tA.md\tchanged_during_read" in out
    assert not (v / ".octopus-kb-migration").exists()
    assert x.read_bytes() == edited


def test_e3_byte_count_mismatch_with_unchanged_stamp_is_changed_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = _make_vault(tmp_path)
    x = v / "A.md"
    x.write_bytes(b"Hello world\n")

    real_read = os.read
    short = {"done": False}

    def _short_read(fd: int, n: int) -> bytes:
        if not short["done"] and os.fstat(fd).st_ino == x.stat().st_ino:
            short["done"] = True
            return b"Hello"  # shorter than st_size, next read returns EOF
        if short["done"] and os.fstat(fd).st_ino == x.stat().st_ino:
            return b""
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", _short_read)
    rep = m.normalize_vault(v, apply=True, in_place=False)

    assert rep.inspection_failures == ["A.md"]
    assert rep.inspection_failure_reasons["A.md"] == "changed_during_read"
    assert rep.staging_dir is None
    assert not (v / ".octopus-kb-migration").exists()


# --- E4: Strict UTF-8 for pages needing frontmatter, byte-for-byte copy with frontmatter, BOM, and 3 reasons ---


@pytest.mark.parametrize("in_place", [False, True])
def test_e4_non_utf8_note_needing_frontmatter_is_inspection_failure_and_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], in_place: bool
) -> None:
    v = _make_vault(tmp_path)
    x = v / "A.md"
    original = "Café costs €2 today.".encode("cp1252")
    x.write_bytes(original)

    argv = ["normalize-vault", str(v), "--apply"] + (["--in-place"] if in_place else [])
    rc = cli.main(argv)
    out = capsys.readouterr()

    assert rc == 2
    assert "inspection_failure\tA.md\tnot_utf8" in out.out
    assert x.read_bytes() == original
    assert not (v / ".octopus-kb-migration").exists()


@pytest.mark.parametrize("in_place", [False, True])
def test_e4_page_with_frontmatter_and_non_utf8_body_copied_byte_for_byte(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], in_place: bool
) -> None:
    v = _make_vault(tmp_path)
    legacy_fm = v / "LegacyFM.md"
    raw_bytes = b"---\ntitle: Legacy Note\ntype: note\nlang: en\nrole: note\n---\n" + (
        "Café costs €2 today.\n".encode("cp1252")
    )
    legacy_fm.write_bytes(raw_bytes)
    plain = v / "Plain.md"
    plain.write_text("# Plain\n\nUTF-8 body.\n", encoding="utf-8")

    argv = ["normalize-vault", str(v), "--apply"] + (["--in-place"] if in_place else [])
    rc = cli.main(argv)
    out = capsys.readouterr()

    assert rc == 0, f"stdout={out.out}\nstderr={out.err}"
    assert "inspection_failure" not in out.out
    if in_place:
        assert legacy_fm.read_bytes() == raw_bytes
        assert plain.read_text(encoding="utf-8").startswith("---\n")
    else:
        staging_run = next((v / ".octopus-kb-migration" / "staging").iterdir())
        assert (staging_run / "LegacyFM.md").read_bytes() == raw_bytes
        assert (staging_run / "Plain.md").read_text(encoding="utf-8").startswith("---\n")


@pytest.mark.parametrize("in_place", [False, True])
def test_e4_utf8_with_bom_normalizes_cleanly_and_preserves_existing_frontmatter(
    tmp_path: Path, in_place: bool
) -> None:
    v = _make_vault(tmp_path)
    bom_plain = v / "BomPlain.md"
    bom_plain.write_bytes(b"\xef\xbb\xbf# Greeting\n\nCaf\xc3\xa9 body.\n")

    bom_fm = v / "BomFM.md"
    bom_fm_bytes = b"\xef\xbb\xbf---\ntitle: BOM Note\ntype: note\nlang: en\nrole: note\n---\nBody.\n"
    bom_fm.write_bytes(bom_fm_bytes)

    rep = m.normalize_vault(v, apply=True, in_place=in_place)
    assert rep.inspection_failures == []
    assert rep.parse_failures == []
    assert "BomPlain.md" in rep.normalized_files
    assert "BomFM.md" not in rep.normalized_files

    out_root = v if in_place else Path(rep.staging_dir)
    migrated = (out_root / "BomPlain.md").read_text(encoding="utf-8")
    assert migrated.startswith("---\n")
    assert "\ufeff" not in migrated
    assert "Café body." in migrated
    assert (out_root / "BomFM.md").read_bytes() == bom_fm_bytes


def test_e4_all_three_inspection_failure_reasons_reported_in_third_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v = _make_vault(tmp_path)
    unreadable = v / "A_unreadable.md"
    unreadable.write_text("Readable? No.", encoding="utf-8")
    changed = v / "B_changed.md"
    changed.write_bytes(b"X" * 131072)
    bad_utf8 = v / "C_latin1.md"
    bad_utf8.write_bytes("Café €2".encode("cp1252"))
    good = v / "D_good.md"
    good.write_text("# Good\n\nBody.\n", encoding="utf-8")

    real_open = os.open
    real_read = os.read
    rewrote = {"done": False}

    def _fail_open(path, *args, **kwargs):
        if Path(path) == unreadable:
            raise OSError(errno.EIO, "io fail")
        return real_open(path, *args, **kwargs)

    def _rewrite_mid_read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if not rewrote["done"] and os.fstat(fd).st_ino == changed.stat().st_ino:
            rewrote["done"] = True
            changed.write_bytes(b"Y" * 131072)
        return data

    monkeypatch.setattr(os, "open", _fail_open)
    monkeypatch.setattr(os, "read", _rewrite_mid_read)

    rc = cli.main(["inspect-vault", str(v)])
    out = capsys.readouterr().out
    assert rc == 2
    assert "inspection_failure\tA_unreadable.md\tunreadable" in out
    assert "inspection_failure\tB_changed.md\tchanged_during_read" in out
    assert "inspection_failure\tC_latin1.md\tnot_utf8" in out
    assert "missing_frontmatter\tD_good.md" in out

    rewrote["done"] = False
    rep = m.inspect_vault_for_migration(v)
    assert rep.inspection_failures == ["A_unreadable.md", "B_changed.md", "C_latin1.md"]
    assert rep.inspection_failure_reasons == {
        "A_unreadable.md": "unreadable",
        "B_changed.md": "changed_during_read",
        "C_latin1.md": "not_utf8",
    }
