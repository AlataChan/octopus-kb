"""v0.7 batch 3 S2 (T4) tests: cross-revision part suppression, multi-path provenance, overlay view."""

from __future__ import annotations

import importlib.resources as resources
import json
from pathlib import Path

import jsonschema

from octopus_kb_compound import active, apply as apply_mod, cli, lint, lookup
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.approvals import (
    manifest_digest,
    part_digest,
    parse_private_key,
    public_key_b64,
)
from octopus_kb_compound.envelope import ingest_envelope, revision_page_text
from octopus_kb_compound.models import PageRecord
from tests.test_phase1c_envelope import FIXTURE, LABEL, NOW, TENANT, VAULT_ID, _bundle, _sign

REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup_vault(tmp_path: Path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw").mkdir(parents=True)
    (vault / "AGENTS.md").write_text(
        '---\ntitle: "AGENTS"\ntype: meta\nlang: en\nrole: schema\nlayer: wiki\nsummary: "Schema."\n---\n# Schema\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "INDEX.md").write_text(
        '---\ntitle: "INDEX"\ntype: note\nlang: en\nrole: index\nlayer: wiki\nsummary: "Index."\n---\n# Index\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "LOG.md").write_text(
        '---\ntitle: "LOG"\ntype: log\nlang: en\nrole: log\nlayer: wiki\nsummary: "Log."\n---\n# Log\n',
        encoding="utf-8",
    )
    private = parse_private_key(FIXTURE["private_key_pem"])
    monkeypatch.setenv("OCTOPUS_KB_TENANT", TENANT)
    monkeypatch.setenv(
        "OCTOPUS_KB_APPROVAL_KEYS",
        json.dumps({FIXTURE["key_id"]: public_key_b64(private)}),
    )
    monkeypatch.setenv(
        "OCTOPUS_KB_VAULTS",
        json.dumps({VAULT_ID: {"root": str(vault), "allowed_access_labels": [LABEL]}}),
    )
    return vault, private


def _activate_doc(
    vault: Path,
    private,
    *,
    placement: str,
    part_specs: list[tuple[str, str]],
) -> tuple[dict, list[dict], list[str]]:
    bodies = [body for _pid, body in part_specs]
    built = _bundle(vault, private, bodies, placement=placement)
    parts = built["parts"]
    manifest = built["manifest"]
    for idx, (pid, _body) in enumerate(part_specs):
        parts[idx]["part_id"] = pid
        parts[idx]["part_digest"] = part_digest(parts[idx])
        manifest["parts"][idx]["part_id"] = pid
        manifest["parts"][idx]["part_digest"] = parts[idx]["part_digest"]
    manifest["revision_id"] = manifest_digest(manifest)
    approval = _sign(manifest, private, "full")
    res = ingest_envelope(VAULT_ID, manifest, parts, approval, now=NOW)
    assert res["status"] == "activated"
    pages = [
        f".octopus-kb/revisions/{manifest['revision_id']}/{idx:04d}.md"
        for idx in range(len(parts))
    ]
    return manifest, parts, pages


def _validate_against_lint_schema(payload: dict) -> None:
    repo_schema = json.loads((REPO_ROOT / "schemas" / "cli" / "lint.json").read_text(encoding="utf-8"))
    pkg_schema = json.loads(
        resources.files("octopus_kb_compound")
        .joinpath("_schemas", "cli", "lint.json")
        .read_text(encoding="utf-8")
    )
    assert repo_schema == pkg_schema
    for label, schema in (("repo", repo_schema), ("packaged", pkg_schema)):
        errors = list(jsonschema.Draft202012Validator(schema).iter_errors(payload))
        assert not errors, (label, [e.message for e in errors])


def test_two_documents_with_part_0_give_none_of_the_four_findings_and_lookup_stays_ambiguous(
    tmp_path, monkeypatch, capsys
):
    vault, private = _setup_vault(tmp_path, monkeypatch)
    _m1, parts1, pages1 = _activate_doc(
        vault, private, placement="docs/doc-a.docx", part_specs=[("part-0", "Doc A body")]
    )
    _m2, parts2, pages2 = _activate_doc(
        vault, private, placement="docs/doc-b.docx", part_specs=[("part-0", "Doc B body")]
    )

    # Stored revision bytes remain untouched (exact revision_page_text output).
    assert (vault / pages1[0]).read_text(encoding="utf-8") == revision_page_text(parts1[0])
    assert (vault / pages2[0]).read_text(encoding="utf-8") == revision_page_text(parts2[0])

    capsys.readouterr()
    rc = cli.main(["lint", str(vault), "--json"])
    payload = json.loads(capsys.readouterr().out)
    _validate_against_lint_schema(payload)
    assert rc == 0, payload
    assert payload["findings"] == []

    # lookup is unchanged and still reports "part-0" as ambiguous.
    looked = lookup.lookup_term("part-0", vault)
    assert looked.ambiguous is True
    assert len(looked.collisions) == 2


def test_same_document_part_0_and_part_underscore_0_still_reported_with_shared_provenance(
    tmp_path, monkeypatch, capsys
):
    vault, private = _setup_vault(tmp_path, monkeypatch)
    manifest, _parts, pages = _activate_doc(
        vault,
        private,
        placement="docs/same-doc.docx",
        part_specs=[("Part-0", "First part"), ("Part_0", "Second part")],
    )

    capsys.readouterr()
    rc = cli.main(["lint", str(vault), "--json"])
    payload = json.loads(capsys.readouterr().out)
    _validate_against_lint_schema(payload)
    assert rc == 1

    codes = {f["code"] for f in payload["findings"]}
    assert "DUPLICATE_CANONICAL_PAGE" in codes
    assert "ALIAS_COLLISION" in codes

    for row in payload["findings"]:
        if row["code"] in {"DUPLICATE_CANONICAL_PAGE", "ALIAS_COLLISION"}:
            assert row["path"] == ",".join(sorted(pages))
            # Complete provenance of all pages is equal (same revision & authority) -> reported directly!
            assert row["provenance"]["revision_id"] == manifest["revision_id"]
            assert row["provenance"]["ledger_status"] == "consistent_unverified"
            assert "authority" in row["provenance"]
            assert "provenance_by_path" not in row


def test_wiki_page_sharing_name_with_revision_parts_still_reported_with_provenance_by_path(
    tmp_path, monkeypatch, capsys
):
    vault, private = _setup_vault(tmp_path, monkeypatch)
    m1, _p1, pages1 = _activate_doc(
        vault, private, placement="docs/doc-a.docx", part_specs=[("part-0", "Doc A body")]
    )
    m2, _p2, pages2 = _activate_doc(
        vault, private, placement="docs/doc-b.docx", part_specs=[("part-0", "Doc B body")]
    )
    (vault / "wiki" / "part-0.md").write_text(
        '---\ntitle: "part-0"\ntype: note\nlang: en\nrole: note\nlayer: wiki\n'
        'source_of_truth: canonical\nsummary: "Wiki page sharing part-0."\n---\n# part-0\n',
        encoding="utf-8",
    )

    capsys.readouterr()
    rc = cli.main(["lint", str(vault), "--json"])
    payload = json.loads(capsys.readouterr().out)
    _validate_against_lint_schema(payload)
    assert rc == 1

    dup = next(r for r in payload["findings"] if r["code"] == "DUPLICATE_CANONICAL_PAGE")
    expected_paths = sorted([pages1[0], pages2[0], "wiki/part-0.md"])
    assert dup["path"] == ",".join(expected_paths)
    # Mixed provenances -> row keeps UNLEDGERED and adds provenance_by_path.
    assert dup["provenance"] == active.UNLEDGERED
    assert set(dup["provenance_by_path"]) == set(expected_paths)
    assert dup["provenance_by_path"]["wiki/part-0.md"] == active.UNLEDGERED
    assert dup["provenance_by_path"][pages1[0]]["revision_id"] == m1["revision_id"]
    assert dup["provenance_by_path"][pages2[0]]["revision_id"] == m2["revision_id"]


def test_paths_containing_commas_work_without_comma_splitting(tmp_path, monkeypatch, capsys):
    vault, private = _setup_vault(tmp_path, monkeypatch)
    m1, _p1, pages1 = _activate_doc(
        vault, private, placement="docs/comma.docx", part_specs=[("Alpha, Beta", "Revision body")]
    )
    comma_wiki = "wiki/Alpha, Beta.md"
    (vault / comma_wiki).write_text(
        '---\ntitle: "Alpha, Beta"\ntype: note\nlang: en\nrole: note\nlayer: wiki\n'
        'source_of_truth: canonical\nsummary: "Wiki page with comma in path."\n---\nBody.\n',
        encoding="utf-8",
    )

    # Direct lint_pages populates LintFinding.paths with exact unsplit paths.
    store = ObsidianStore(vault)
    view = store.view()
    findings = lint.lint_pages(view.pages, vault_root=vault, provenance_by_path=view.provenance)
    dup_finding = next(f for f in findings if f.code == "DUPLICATE_CANONICAL_PAGE")
    assert dup_finding.paths == tuple(sorted([pages1[0], comma_wiki]))
    assert comma_wiki in dup_finding.paths

    # CLI JSON preserves exact comma-containing keys in provenance_by_path and validates against lint.json.
    capsys.readouterr()
    rc = cli.main(["lint", str(vault), "--json"])
    payload = json.loads(capsys.readouterr().out)
    _validate_against_lint_schema(payload)
    assert rc == 1
    dup_row = next(r for r in payload["findings"] if r["code"] == "DUPLICATE_CANONICAL_PAGE")
    assert dup_row["provenance"] == active.UNLEDGERED
    assert set(dup_row["provenance_by_path"]) == {pages1[0], comma_wiki}
    assert dup_row["provenance_by_path"][comma_wiki] == active.UNLEDGERED
    assert dup_row["provenance_by_path"][pages1[0]]["revision_id"] == m1["revision_id"]


def test_unknown_provenance_pages_are_never_suppressed_by_path_pattern():
    # Even when paths look like .octopus-kb/revisions/<rev>/0000.md, without view provenance
    # they have unknown origin and MUST NOT be suppressed.
    p1 = PageRecord(
        path=".octopus-kb/revisions/rev-a/0000.md",
        title="part-0",
        body="a",
        frontmatter={
            "title": "part-0",
            "type": "raw_source",
            "lang": "en",
            "role": "raw_source",
            "layer": "source",
            "source_of_truth": "canonical",
            "summary": "part-0",
        },
    )
    p2 = PageRecord(
        path=".octopus-kb/revisions/rev-b/0000.md",
        title="part-0",
        body="b",
        frontmatter=dict(p1.frontmatter),
    )
    findings = lint.lint_pages([p1, p2])
    codes = {f.code for f in findings}
    assert "DUPLICATE_CANONICAL_PAGE" in codes
    assert "ALIAS_COLLISION" in codes


def test_apply_overlay_uses_one_pinned_view_and_catches_new_overlay_collision(tmp_path, monkeypatch):
    vault, private = _setup_vault(tmp_path, monkeypatch)
    _activate_doc(vault, private, placement="docs/doc-a.docx", part_specs=[("part-0", "Doc A")])
    _activate_doc(vault, private, placement="docs/doc-b.docx", part_specs=[("part-0", "Doc B")])

    view_calls = 0
    orig_load_view = active.load_view

    def counting_load_view(*args, **kwargs):
        nonlocal view_calls
        view_calls += 1
        return orig_load_view(*args, **kwargs)

    import octopus_kb_compound.adapters.obsidian.store as store_mod

    monkeypatch.setattr(store_mod, "load_view", counting_load_view)

    # 1. Creating an unrelated wiki page introduces no severe lint and calls load_view ONCE.
    ok_content = (
        '---\ntitle: "Unrelated"\ntype: note\nlang: en\nrole: note\nlayer: wiki\n'
        'summary: "Clean note."\n---\n# Unrelated\n'
    )
    assert apply_mod._introduces_severe_lint(vault, {"wiki/Unrelated.md": ok_content}) is False
    assert view_calls == 1

    # 2. Creating a new overlay page named part-0 has unknown provenance -> MUST be caught!
    clash_content = (
        '---\ntitle: "part-0"\ntype: note\nlang: en\nrole: note\nlayer: wiki\n'
        'source_of_truth: canonical\nsummary: "Clashing page."\n---\n# part-0\n'
    )
    view_calls = 0
    assert apply_mod._introduces_severe_lint(vault, {"wiki/part-0.md": clash_content}) is True
    assert view_calls == 1
