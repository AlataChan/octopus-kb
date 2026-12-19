"""v0.7 batch 3 S2 (Gov-perf) tests: _managed_by_inode short-circuit on st_nlink < 2, hard-link retention, docs."""

from __future__ import annotations

import os
from pathlib import Path

from octopus_kb_compound import controls, lineage

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_gov_perf_single_link_ordinary_file_skips_managed_dir_walk(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    rev_dir = vault / ".octopus-kb" / "revisions" / "rev-1"
    part_dir = vault / ".octopus-kb" / "part-propose"
    raw_dir = vault / "raw"
    rev_dir.mkdir(parents=True)
    part_dir.mkdir(parents=True)
    raw_dir.mkdir(parents=True)

    managed_rev = rev_dir / "0000.md"
    managed_rev.write_text("managed revision page\n", encoding="utf-8")
    managed_part = part_dir / ("a" * 64 + ".md")
    managed_part.write_text("managed part\n", encoding="utf-8")

    ordinary = raw_dir / "ordinary.md"
    ordinary.write_text("ordinary raw file\n", encoding="utf-8")
    assert ordinary.stat().st_nlink == 1

    sym_to_managed = raw_dir / "sym-managed.md"
    sym_to_managed.symlink_to(managed_rev)

    rglob_calls: list[Path] = []
    orig_rglob = Path.rglob

    def spy_rglob(self: Path, pattern: str):
        rglob_calls.append(self)
        return orig_rglob(self, pattern)

    monkeypatch.setattr(Path, "rglob", spy_rglob)

    # 1. Ordinary file with st_nlink == 1: returns None WITHOUT walking managed directories!
    assert lineage.managed_source(vault, ordinary) is None
    assert rglob_calls == []

    # 2. Managed file directly inside revisions/ or part-propose/ (st_nlink == 1):
    #    ordinary managed-path check runs first, still recognized without walking.
    assert lineage.managed_source(vault, managed_rev) == ".octopus-kb/revisions/rev-1/0000.md"
    assert lineage.managed_source(vault, managed_part) == f".octopus-kb/part-propose/{'a' * 64}.md"
    assert lineage.managed_source(vault, sym_to_managed) == ".octopus-kb/revisions/rev-1/0000.md"
    assert rglob_calls == []


def test_gov_perf_hard_link_to_managed_file_is_still_recognized(tmp_path):
    vault = tmp_path / "vault"
    rev_dir = vault / ".octopus-kb" / "revisions" / "rev-1"
    raw_dir = vault / "raw"
    rev_dir.mkdir(parents=True)
    raw_dir.mkdir(parents=True)

    managed_rev = rev_dir / "0000.md"
    managed_rev.write_text("managed revision page\n", encoding="utf-8")
    hardlink = raw_dir / "hardlinked-alias.md"
    os.link(managed_rev, hardlink)
    assert hardlink.stat().st_nlink == 2

    # Hard link MUST still be recognized as the managed file!
    assert lineage.managed_source(vault, hardlink) == ".octopus-kb/revisions/rev-1/0000.md"


def test_readme_and_changelog_document_s2_and_pass_redaction_scan():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert controls.scan_text(readme, "enforce") == (readme, 0)
    assert controls.scan_text(changelog, "enforce") == (changelog, 0)
    assert "--lang" in readme
    assert "provenance_by_path" in changelog
    assert "Gov-perf" in changelog
