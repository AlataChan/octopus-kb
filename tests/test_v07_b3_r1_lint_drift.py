"""RED-first regression tests for v0.7 batch 3 fix round 1: H6 (lint bindings) and drift linked audits."""

from __future__ import annotations

import json
import stat
import warnings
from pathlib import Path

import pytest

from octopus_kb_compound import active, apply as apply_mod, cli, lint
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.eval.drift import compute_stale_pages
from tests.test_v07_b3_s2_t4_identity_provenance import _activate_doc, _setup_vault


# --- H6: Lint suppresses only recorded part pages from bindings.json ---


def test_h6_extra_files_in_active_revisions_stay_visible_in_lint_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vault, private = _setup_vault(tmp_path, monkeypatch)
    extra_paths: list[str] = []
    for letter in ("a", "b"):
        _, _, pages = _activate_doc(
            vault, private, placement=f"docs/{letter}.docx", part_specs=[("part-0", f"body {letter}")]
        )
        extra = (vault / pages[0]).with_name("extra.md")
        extra.write_text(
            "---\n"
            "title: Existing Notes\n"
            "type: note\n"
            "role: note\n"
            "layer: wiki\n"
            "lang: en\n"
            "source_of_truth: canonical\n"
            "summary: Notes\n"
            "aliases:\n"
            "  - Shared Alias\n"
            "---\n"
            "Content\n",
            encoding="utf-8",
        )
        extra_paths.append(extra.relative_to(vault).as_posix())

    view = active.load_view(vault)
    findings = lint.lint_pages(view.pages, vault_root=vault, provenance_by_path=view.provenance)
    assert any(f.code == "DUPLICATE_CANONICAL_PAGE" and "extra.md" in f.path for f in findings)
    assert any(f.code == "ALIAS_COLLISION" and "extra.md" in f.path for f in findings)
    # Recorded part-0 pages are still suppressed cleanly.
    assert not any("0000.md" in f.path for f in findings)

    # CLI lint reports the extra files too.
    capsys.readouterr()
    rc = cli.main(["lint", str(vault), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert any(r["code"] == "DUPLICATE_CANONICAL_PAGE" and "extra.md" in r["path"] for r in payload["findings"])
    assert any(r["code"] == "ALIAS_COLLISION" and "extra.md" in r["path"] for r in payload["findings"])

    # apply._introduces_severe_lint catches a newly staged wiki page colliding with extra.md too.
    clash_wiki = (
        '---\ntitle: "Existing Notes"\ntype: note\nlang: en\nrole: note\nlayer: wiki\n'
        'source_of_truth: canonical\nsummary: "Clash"\n---\nBody\n'
    )
    assert apply_mod._introduces_severe_lint(vault, {"wiki/Existing Notes.md": clash_wiki}) is True


def test_h6_unreadable_or_missing_bindings_stays_visible_and_reads_once_per_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, private = _setup_vault(tmp_path, monkeypatch)
    m1, _, _ = _activate_doc(vault, private, placement="docs/a.docx", part_specs=[("part-0", "body a")])
    m2, _, _ = _activate_doc(vault, private, placement="docs/b.docx", part_specs=[("part-0", "body b")])

    # Verify bindings.json is read at most once per revision across apply._introduces_severe_lint
    # (both before & after), and .octopus-kb/active is never re-read after the single load_view.
    bindings_reads: list[str] = []
    orig_read_text = Path.read_text

    def _counting_read_text(self: Path, *args, **kwargs):
        if self.name == "bindings.json":
            bindings_reads.append(self.parent.name)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _counting_read_text)
    ok_wiki = (
        '---\ntitle: "Fresh"\ntype: note\nlang: en\nrole: note\nlayer: wiki\n'
        'summary: "Clean"\n---\nBody\n'
    )
    assert apply_mod._introduces_severe_lint(vault, {"wiki/Fresh.md": ok_wiki}) is False
    assert sorted(bindings_reads) == sorted([m1["revision_id"], m2["revision_id"]])

    # Now make rev1's bindings.json unreadable -> part-0 duplicate MUST stay visible.
    monkeypatch.setattr(Path, "read_text", orig_read_text)
    b1 = vault / ".octopus-kb" / "revisions" / m1["revision_id"] / "bindings.json"
    prev_mode = stat.S_IMODE(b1.stat().st_mode)
    b1.chmod(0)
    try:
        view = ObsidianStore(vault).view()
        findings = lint.lint_pages(view.pages, vault_root=vault, provenance_by_path=view.provenance)
    finally:
        b1.chmod(prev_mode)

    assert any(f.code == "DUPLICATE_CANONICAL_PAGE" and "0000.md" in f.path for f in findings)
    assert any(f.code == "ALIAS_COLLISION" and "0000.md" in f.path for f in findings)


# --- Small follow-up: eval/drift.py refuses linked audit dir and linked audit file ---


def test_drift_skips_linked_audit_file_with_warning_and_keeps_regular_audits(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    audit_dir = vault / ".octopus-kb" / "audit"
    audit_dir.mkdir(parents=True)
    (vault / "note.md").write_text("new", encoding="utf-8")

    external = tmp_path / "outside.json"
    external.write_text(
        json.dumps(
            {
                "status": "applied",
                "source": {"path": "note.md", "sha256": "0" * 64},
                "applied_pages": ["wiki/external.md"],
            }
        ),
        encoding="utf-8",
    )
    (audit_dir / "01-linked.json").symlink_to(external)
    (audit_dir / "02-regular.json").write_text(
        json.dumps(
            {
                "status": "applied",
                "source": {"path": "note.md", "sha256": "1" * 64},
                "applied_pages": ["wiki/real.md"],
            }
        ),
        encoding="utf-8",
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        stale = compute_stale_pages(vault)

    assert stale == ["wiki/real.md"]
    assert any("01-linked.json" in str(w.message) for w in caught)


def test_drift_skips_linked_audit_directory_with_warning(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / "note.md").write_text("new", encoding="utf-8")

    outside_audit = tmp_path / "outside_audit"
    outside_audit.mkdir()
    (outside_audit / "a.json").write_text(
        json.dumps(
            {
                "status": "applied",
                "source": {"path": "note.md", "sha256": "0" * 64},
                "applied_pages": ["wiki/external.md"],
            }
        ),
        encoding="utf-8",
    )
    (vault / ".octopus-kb" / "audit").symlink_to(outside_audit, target_is_directory=True)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        stale = compute_stale_pages(vault)

    assert stale == []
    assert any("audit" in str(w.message) for w in caught)
