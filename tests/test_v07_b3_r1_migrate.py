"""RED-first regression tests for v0.7 batch 3 fix round 1: H1, H2, H7 (migrate.py & cli.py)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from octopus_kb_compound import cli, migrate as m, propose as p
from tests.test_v07_b3_s1_t1_proposals import (
    _allow_default_endpoint,
    _install_transport,
    _ops_only_append,
    _vault,
    _wrap_chat,
)


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    (vault / "private").mkdir()
    (vault / ".octopus-kb.yml").write_text('exclude_globs: ["private/*"]\n', encoding="utf-8")
    return vault, raw


@pytest.mark.parametrize("in_place", [False, True])
def test_h1_symlink_to_excluded_file_is_skipped_and_never_reaches_staging_or_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool
) -> None:
    vault, raw = _prepare(tmp_path, monkeypatch)
    secret_prose = "Hidden synthetic prose."
    source = vault / "private" / "hidden.md"
    source.write_text(secret_prose + "\n", encoding="utf-8")
    alias = vault / "wiki" / "alias.md"
    alias.symlink_to(source)

    inspected = m.inspect_vault_for_migration(vault)
    assert "wiki/alias.md" not in inspected.pages_missing_frontmatter
    assert "wiki/alias.md" in inspected.skipped_files
    rendered_inspect = m.render_migration_report(inspected)
    assert "wiki/alias.md" in rendered_inspect
    assert secret_prose not in rendered_inspect

    report = m.normalize_vault(vault, apply=True, in_place=in_place)
    assert "wiki/alias.md" not in report.normalized_files
    assert "wiki/alias.md" in report.skipped_files
    assert secret_prose not in m.render_migration_report(report)

    if in_place:
        assert alias.is_symlink()
        calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
        p.propose_from_raw(raw, vault)
        assert secret_prose not in calls[0]["messages"][0]["content"]
    else:
        assert report.staging_dir is not None
        assert not (Path(report.staging_dir) / "wiki" / "alias.md").exists()


def test_h1_hardlink_and_nonregular_files_are_skipped_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal

    vault, _ = _prepare(tmp_path, monkeypatch)
    secret_prose = "Hardlinked private synthetic prose."
    source = vault / "private" / "hl.md"
    source.write_text(secret_prose + "\n", encoding="utf-8")
    linked = vault / "wiki" / "hardlinked.md"
    os.link(source, linked)

    fifo = vault / "wiki" / "pipe.md"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo)

    def _alarm_handler(_signum, _frame):
        raise TimeoutError("migrate blocked on non-regular FIFO")

    prev_handler = signal.signal(signal.SIGALRM, _alarm_handler)
    signal.alarm(2)
    try:
        report = m.normalize_vault(vault, apply=True, in_place=False)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev_handler)

    assert "wiki/hardlinked.md" in report.skipped_files
    assert "wiki/hardlinked.md" not in report.normalized_files
    assert not (Path(report.staging_dir) / "wiki" / "hardlinked.md").exists()
    if hasattr(os, "mkfifo"):
        assert "wiki/pipe.md" in report.skipped_files
        assert "wiki/pipe.md" not in report.normalized_files
    assert secret_prose not in m.render_migration_report(report)


@pytest.mark.parametrize("in_place", [False, True])
def test_h1_external_wiki_symlink_refused_with_exit_2_and_zero_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], in_place: bool
) -> None:
    vault = tmp_path / "v"
    vault.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / "wiki").symlink_to(outside, target_is_directory=True)

    argv = ["normalize-vault", str(vault), "--apply"]
    if in_place:
        argv.append("--in-place")
    rc = cli.main(argv)
    assert rc == 2
    assert list(outside.iterdir()) == []
    assert not (vault / ".octopus-kb-migration").exists()


def test_h1_symlinked_migration_dir_refused_with_exit_2_and_zero_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "v"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "note.md").write_text("Plain body\n", encoding="utf-8")
    outside = tmp_path / "outside_mig"
    outside.mkdir()
    (vault / ".octopus-kb-migration").symlink_to(outside, target_is_directory=True)

    rc = cli.main(["normalize-vault", str(vault), "--apply", "--in-place"])
    assert rc == 2
    assert list(outside.iterdir()) == []
    assert (vault / "wiki" / "note.md").read_text(encoding="utf-8") == "Plain body\n"


def test_h2_rollback_keeps_unrelated_octopus_tmp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, _ = _prepare(tmp_path, monkeypatch)
    (vault / "wiki" / "add.md").write_text("new", encoding="utf-8")
    other = vault / "private" / "sync.octopus-tmp"
    other.write_text("unrelated", encoding="utf-8")

    def fail(*_args):
        raise OSError("test")

    monkeypatch.setattr(m, "_replace_staged_file", fail)
    with pytest.raises(OSError):
        m.normalize_vault(vault, apply=True, in_place=True)
    assert other.exists()
    assert other.read_text(encoding="utf-8") == "unrelated"


def test_h2_same_second_runs_allocate_distinct_exclusive_staging_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, _ = _prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "_timestamp", lambda: "20260101121212")
    page = vault / "wiki" / "optional.md"
    page.write_text("Original", encoding="utf-8")
    one = m.normalize_vault(vault, apply=True)
    (vault / ".octopus-kb.yml").write_text('exclude_globs: ["wiki/optional.md"]\n', encoding="utf-8")
    two = m.normalize_vault(vault, apply=True)

    assert one.staging_dir is not None and two.staging_dir is not None
    assert one.staging_dir != two.staging_dir
    assert (Path(one.staging_dir) / "wiki" / "optional.md").exists()
    assert not (Path(two.staging_dir) / "wiki" / "optional.md").exists()


def test_h2_concurrent_edit_before_replace_is_preserved_as_conflict_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vault, _ = _prepare(tmp_path, monkeypatch)
    book = vault / "wiki" / "Book.md"
    book.write_text("Before", encoding="utf-8")
    real = m._replace_staged_file

    def editor_save(temp, target):
        if target == book:
            target.write_text("Edited in place", encoding="utf-8")
        return real(temp, target)

    monkeypatch.setattr(m, "_replace_staged_file", editor_save)
    rc = cli.main(["normalize-vault", str(vault), "--apply", "--in-place"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "wiki/Book.md" in err
    assert book.read_text(encoding="utf-8") == "Edited in place"
    backups = list((vault / ".octopus-kb-migration" / "backups").iterdir())
    assert len(backups) == 1
    assert (backups[0] / "wiki" / "Book.md").read_text(encoding="utf-8") == "Before"


def test_h2_rollback_does_not_overwrite_post_commit_user_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, _ = _prepare(tmp_path, monkeypatch)
    first = vault / "wiki" / "A.md"
    second = vault / "wiki" / "B.md"
    first.write_text("First original", encoding="utf-8")
    second.write_text("Second original", encoding="utf-8")
    real = m._replace_staged_file

    def edit_first_then_fail_second(temp, target):
        if target == second:
            first.write_text("User edited A after commit", encoding="utf-8")
            raise OSError("boom on B")
        return real(temp, target)

    monkeypatch.setattr(m, "_replace_staged_file", edit_first_then_fail_second)
    with pytest.raises(m.MigrationConflictError) as exc_info:
        m.normalize_vault(vault, apply=True, in_place=True)

    assert "wiki/A.md" in str(exc_info.value)
    assert first.read_text(encoding="utf-8") == "User edited A after commit"
    assert second.read_text(encoding="utf-8") == "Second original"


@pytest.mark.parametrize("in_place", [False, True])
@pytest.mark.parametrize(
    "original",
    [
        "---\n# Leave me here\n{}\n---\nNormal body.\n",
        "---\n# Only a comment\n---\nBody.\n",
        "---\n{}\n---\nBody.\n",
        "---\n---\nHello.\n",
    ],
)
def test_h7_existing_empty_or_comment_frontmatter_stays_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool, original: str
) -> None:
    vault, _ = _prepare(tmp_path, monkeypatch)
    page = vault / "wiki" / "empty.md"
    page.write_text(original, encoding="utf-8")

    inspected = m.inspect_vault_for_migration(vault)
    assert "wiki/empty.md" not in inspected.pages_missing_frontmatter
    assert "wiki/empty.md" not in inspected.parse_failures

    report = m.normalize_vault(vault, apply=True, in_place=in_place)
    assert "wiki/empty.md" not in report.normalized_files
    out_path = page if in_place else Path(report.staging_dir) / "wiki" / "empty.md"
    assert out_path.read_text(encoding="utf-8") == original
