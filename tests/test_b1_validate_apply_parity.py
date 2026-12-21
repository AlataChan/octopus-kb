"""B1 regression tests: shared preflight parity (R9.1, R12.1-3/5/6, R12.8, D7, F12)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from octopus_kb_compound.active import load_view
from octopus_kb_compound.apply import (
    ValidateInputError,
    apply_proposal,
    validate_proposal_file,
)
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.inbox import accept_inbox, review_inbox
from octopus_kb_compound.lineage import write_lineage
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.propose import propose_from_raw
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _RAW_SOURCE_SHA, _append_log_proposal, _seed, _write_proposal
from tests.test_phase1c_controls import _install_transport
from tests.test_phase2a_lineage import NOW, _activate_partial, _seed_wiki, world  # noqa: F401


REPO_ROOT = Path(__file__).resolve().parents[1]


def _snapshot_tree(root: Path) -> dict[str, tuple[str, bytes | str | None]]:
    """Snapshot every path under root: directories, regular file bytes, and symlink targets."""
    snap: dict[str, tuple[str, bytes | str | None]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            snap[rel] = ("symlink", path.readlink().as_posix())
        elif path.is_dir():
            snap[rel] = ("dir", None)
        else:
            snap[rel] = ("file", path.read_bytes())
    return snap


def _make_proposal(
    vault: Path,
    proposal_id: str,
    operations: list[dict],
    *,
    source_path: str = "raw/x.md",
    source_sha: str | None = None,
) -> tuple[dict, Path]:
    if source_sha is None:
        raw = vault / source_path
        source_sha = hashlib.sha256(raw.read_bytes()).hexdigest() if raw.is_file() else _RAW_SOURCE_SHA
    proposal = {
        "id": proposal_id,
        "created_at": "2026-04-18T00:00:00+00:00",
        "source": {"kind": "raw_file", "path": source_path, "sha256": source_sha},
        "produced_by": {"provider_profile": "p", "model": "m", "prompt_version": "p@x"},
        "operations": operations,
        "status": "pending",
    }
    path = _write_proposal(vault, proposal)
    return proposal, path


def _add_alias_op(target: str, alias: str = "Extra", confidence: float = 0.95) -> dict:
    return {
        "op": "add_alias",
        "target_page": target,
        "alias": alias,
        "rationale": "r",
        "confidence": confidence,
    }


def _seed_concept(vault: Path, rel: str = "wiki/concepts/Topic.md", title: str = "Topic") -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'---\ntitle: "{title}"\ntype: concept\nlang: en\nrole: concept\n'
        f'layer: wiki\nsource_of_truth: canonical\ntags: []\nsummary: "Summary for {title}."\n---\n'
        f"# {title}\n",
        encoding="utf-8",
    )
    return path


# --- R9.1: .octopus-kb/rules.yaml loaded in validate, apply, review_inbox, accept_inbox ---


def test_r9_user_rules_yaml_enforced_in_validate_apply_and_inbox(tmp_path):
    vault = _seed(tmp_path)
    rules_path = vault / ".octopus-kb" / "rules.yaml"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text(
        "version: 1\n"
        "rules:\n"
        "  - id: local.stop\n"
        "    applies_to: [append_log]\n"
        "    check:\n"
        "      op_count:\n"
        "        gt: 0\n"
        "    verdict: reject\n"
        '    reason_template: "local rejection"\n',
        encoding="utf-8",
    )
    p = _append_log_proposal("p-user-rule")
    p_path = _write_proposal(vault, p)

    dry = validate_proposal_file(p_path, vault, apply=False)
    assert dry.status == "rejected"
    assert dry.verdict == "reject"
    assert any(r["rule_id"] == "local.stop" for r in dry.rule_results)

    applied = validate_proposal_file(p_path, vault, apply=True)
    assert applied.status == "rejected"
    assert applied.verdict == "reject"
    assert any(r["rule_id"] == "local.stop" for r in applied.rule_results)

    direct = apply_proposal(vault, _append_log_proposal("p-user-rule-direct"))
    assert direct.status == "rejected"
    assert any(r["rule_id"] == "local.stop" for r in direct.rule_results)

    # Inbox review and accept also enforce .octopus-kb/rules.yaml
    inbox_dir = vault / ".octopus-kb" / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    q = _append_log_proposal("p-user-rule-inbox")
    q["operations"][0]["confidence"] = 0.5
    (inbox_dir / "p-user-rule-inbox.json").write_text(json.dumps(q), encoding="utf-8")

    reviewed = review_inbox(vault, "p-user-rule-inbox")
    assert reviewed["current_verdict"] == "reject"
    assert any(r["rule_id"] == "local.stop" for r in reviewed["rule_results"])

    accepted = accept_inbox(vault, "p-user-rule-inbox")
    assert accepted.status == "rejected"
    assert accepted.verdict == "reject"
    assert any(r["rule_id"] == "local.stop" for r in accepted.rule_results)


def test_r9_invalid_user_rules_yaml_exits_2(tmp_path):
    vault = _seed(tmp_path)
    rules_path = vault / ".octopus-kb" / "rules.yaml"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text(
        "version: 1\n"
        "rules:\n"
        "  - id: bad.prim\n"
        "    applies_to: [append_log]\n"
        "    check:\n"
        "      not_a_real_primitive: true\n"
        "    verdict: reject\n"
        '    reason_template: "bad"\n',
        encoding="utf-8",
    )
    p_path = _write_proposal(vault, _append_log_proposal("p-bad-rules"))

    with pytest.raises(ValidateInputError):
        validate_proposal_file(p_path, vault, apply=False)
    assert cli_main(["validate", str(p_path), "--vault", str(vault)]) == 2


def test_r9_symlinked_user_rules_yaml_rejected(tmp_path):
    vault = _seed(tmp_path)
    outside = tmp_path / "outside-rules.yaml"
    outside.write_text("version: 1\nrules: []\n", encoding="utf-8")
    meta = vault / ".octopus-kb"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "rules.yaml").symlink_to(outside)
    p_path = _write_proposal(vault, _append_log_proposal("p-sym-rules"))

    with pytest.raises(ValidateInputError, match="control_dir_symlink"):
        validate_proposal_file(p_path, vault, apply=False)


# --- R12.1: Target existence for add_alias and append_log ---


def test_r12_1_missing_target_for_add_alias_and_append_log_rejected_in_dry_and_apply(tmp_path):
    vault = _seed(tmp_path)

    _, alias_path = _make_proposal(vault, "p-miss-alias", [_add_alias_op("wiki/missing.md")])
    dry_alias = validate_proposal_file(alias_path, vault, apply=False)
    app_alias = validate_proposal_file(alias_path, vault, apply=True)
    assert dry_alias.status == "rejected"
    assert app_alias.status == "rejected"
    assert dry_alias.message == app_alias.message
    assert "wiki/missing.md" in (dry_alias.message or "")
    assert not (vault / ".octopus-kb" / "txn" / "p-miss-alias").exists()

    append_op = {
        "op": "append_log",
        "path": "wiki/missing-log.md",
        "entry": "2026-04-18: entry",
        "rationale": "r",
        "confidence": 1.0,
    }
    _, append_path = _make_proposal(vault, "p-miss-append", [append_op])
    dry_append = validate_proposal_file(append_path, vault, apply=False)
    app_append = validate_proposal_file(append_path, vault, apply=True)
    assert dry_append.status == "rejected"
    assert app_append.status == "rejected"
    assert dry_append.message == app_append.message
    assert "wiki/missing-log.md" in (dry_append.message or "")
    assert not (vault / "wiki" / "missing-log.md").exists()


def test_r12_1_create_then_alias_or_append_same_proposal_succeeds(tmp_path):
    vault = _seed(tmp_path)
    ops = [
        _create_op("wiki/concepts/Fresh.md", title="Fresh"),
        _add_alias_op("wiki/concepts/Fresh.md", alias="FreshAlias"),
    ]
    _, path = _make_proposal(vault, "p-create-then-alias", ops)
    assert validate_proposal_file(path, vault, apply=False).status == "pass"
    assert validate_proposal_file(path, vault, apply=True).status == "applied"
    assert "FreshAlias" in (vault / "wiki" / "concepts" / "Fresh.md").read_text(encoding="utf-8")


def test_r12_whitespace_alias_rejected_in_dry_and_apply(tmp_path):
    vault = _seed(tmp_path)
    _seed_concept(vault)
    _, path = _make_proposal(vault, "p-ws-alias", [_add_alias_op("wiki/concepts/Topic.md", alias="   ")])
    dry = validate_proposal_file(path, vault, apply=False)
    app = validate_proposal_file(path, vault, apply=True)
    assert dry.status == "rejected"
    assert app.status == "rejected"
    assert dry.message == app.message


# --- R12.2 & R12.3: Span bounds and span source existence ---


@pytest.mark.parametrize(
    "case,span",
    [
        ("inverted", {"path": "raw/x.md", "start_line": 2, "end_line": 1}),
        ("missing_file", {"path": "raw/absent.md", "start_line": 1, "end_line": 1}),
        ("out_of_bounds", {"path": "raw/x.md", "start_line": 80, "end_line": 90}),
        ("escaping_path", {"path": "../outside.md", "start_line": 1, "end_line": 1}),
    ],
)
def test_r12_2_and_r12_3_span_validation_parity(tmp_path, case, span):
    vault = _seed(tmp_path)
    (tmp_path / "outside.md").write_text("line1\nline2\n", encoding="utf-8")
    op = _create_op(f"wiki/concepts/Span{case}.md", title=f"Span {case}")
    op["source_span"] = dict(span)
    _, path = _make_proposal(vault, f"p-span-{case}", [op])

    dry = validate_proposal_file(path, vault, apply=False)
    app = validate_proposal_file(path, vault, apply=True)
    assert dry.status == "rejected", (case, dry)
    assert app.status == "rejected", (case, app)
    assert dry.message == app.message
    assert not (vault / f"wiki/concepts/Span{case}.md").exists()


def test_unledgered_source_missing_or_changed_rejected_in_dry_validate(tmp_path):
    vault = _seed(tmp_path)
    p = _append_log_proposal("p-src-changed")
    p_path = _write_proposal(vault, p)
    (vault / "raw" / "x.md").write_bytes(b"tampered\n")

    dry = validate_proposal_file(p_path, vault, apply=False)
    app = validate_proposal_file(p_path, vault, apply=True)
    assert dry.status == "rejected" and dry.message == "source_changed"
    assert app.status == "rejected" and app.message == "source_changed"

    (vault / "raw" / "x.md").unlink()
    dry2 = validate_proposal_file(p_path, vault, apply=False)
    app2 = validate_proposal_file(p_path, vault, apply=True)
    assert dry2.status == "rejected" and dry2.message == "source_missing"
    assert app2.status == "rejected" and app2.message == "source_missing"


# --- R12.5: Lineage parity ---


def test_r12_5_managed_lineage_and_approval_parity(world):  # noqa: F811
    vault, reviewer, _ = world
    _seed_wiki(vault)
    built, _, page = _activate_partial(vault, reviewer)
    p = _append_log_proposal("p-managed")
    p["source"] = {
        "kind": "raw_file",
        "path": page,
        "sha256": hashlib.sha256((vault / page).read_bytes()).hexdigest(),
    }
    p_path = _write_proposal(vault, p)

    # Without lineage file: both dry and apply report lineage_missing
    dry_missing = validate_proposal_file(p_path, vault, apply=False, now=NOW)
    app_missing = validate_proposal_file(p_path, vault, apply=True, now=NOW)
    assert dry_missing.status == "rejected" and dry_missing.message == "lineage_missing"
    assert app_missing.status == "rejected" and app_missing.message == "lineage_missing"

    # With lineage file, without approval: both dry and apply report approval_required
    assert write_lineage(vault, p) is not None
    dry_unapproved = validate_proposal_file(p_path, vault, apply=False, now=NOW)
    app_unapproved = validate_proposal_file(p_path, vault, apply=True, now=NOW)
    assert dry_unapproved.status == "rejected" and dry_unapproved.message == "approval_required"
    assert app_unapproved.status == "rejected" and app_unapproved.message == "approval_required"

    # With valid approval: dry passes, apply succeeds
    dry_ok = validate_proposal_file(p_path, vault, apply=False, approval=built["approval"], now=NOW)
    assert dry_ok.status == "pass"
    app_ok = validate_proposal_file(p_path, vault, apply=True, approval=built["approval"], now=NOW)
    assert app_ok.status == "applied"


# --- R12.6: In-memory overlay lint parity ---


def test_r12_6_overlay_lint_parity_broken_link_and_duplicate_canonical(tmp_path):
    vault = _seed(tmp_path)

    # Broken link in new page
    broken_op = _create_op("wiki/concepts/BrokenLink.md", title="Broken Link")
    broken_op["body"] = "# Broken Link\n\nSee [[DoesNotExist]].\n"
    _, broken_path = _make_proposal(vault, "p-broken-link", [broken_op])
    dry_b = validate_proposal_file(broken_path, vault, apply=False)
    app_b = validate_proposal_file(broken_path, vault, apply=True)
    assert dry_b.status == "rejected_post_lint"
    assert app_b.status == "rejected_post_lint"
    assert not (vault / "wiki" / "concepts" / "BrokenLink.md").exists()

    # Duplicate canonical title across two new pages in one proposal
    dup1 = _create_op("wiki/concepts/SameA.md", title="Same Concept")
    dup2 = _create_op("wiki/concepts/SameB.md", title="Same Concept")
    _, dup_path = _make_proposal(vault, "p-dup-canon", [dup1, dup2])
    dry_d = validate_proposal_file(dup_path, vault, apply=False)
    app_d = validate_proposal_file(dup_path, vault, apply=True)
    assert dry_d.status == "rejected_post_lint"
    assert app_d.status == "rejected_post_lint"

    # Alias collision introduced by add_alias
    _seed_concept(vault, "wiki/concepts/Alpha.md", title="Alpha")
    _seed_concept(vault, "wiki/concepts/Beta.md", title="Beta")
    _, col_path = _make_proposal(vault, "p-alias-col", [_add_alias_op("wiki/concepts/Beta.md", alias="Alpha")])
    dry_c = validate_proposal_file(col_path, vault, apply=False)
    app_c = validate_proposal_file(col_path, vault, apply=True)
    assert dry_c.status == "rejected_post_lint"
    assert app_c.status == "rejected_post_lint"


@pytest.mark.parametrize(
    ("extra_link", "broken"),
    [("", None), (" See [[C# Basics]].", "[[C]]"), (r" See [[Foo\Bar]].", r"[[Foo\Bar]]")],
    ids=["linked", "broken-title", "backslash-title"],
)
def test_proposed_wikilinks_preflight(tmp_path, monkeypatch, extra_link, broken):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault = _seed(tmp_path)
    _seed_concept(vault, "wiki/concepts/guide.md", "Language Guide")
    ops = [
        _create_op("wiki/concepts/types.md", "Data Types", "See [[Classes]] and [[Language Guide]]." + extra_link),
        _create_op("wiki/concepts/classes.md", "Classes", "Classes define [[Objects]]."),
        _create_op("wiki/concepts/objects.md", "Objects", "See [[Data Types]]."),
        _create_op("wiki/concepts/csharp.md", "C# Basics", "C# supports [[Classes]]."),
        _create_op("wiki/concepts/foo.md", r"Foo\Bar", "See [[Classes]]."),
    ]
    broken_links = []

    def capture_lint(*args, **kwargs):
        findings = lint_pages(*args, **kwargs)
        broken_links.extend(f.message for f in findings if f.code == "BROKEN_LINK")
        return findings

    monkeypatch.setattr("octopus_kb_compound.apply.lint_pages", capture_lint)
    calls = _install_transport(monkeypatch, [json.dumps({"operations": ops}).encode()])
    result = propose_from_raw(vault / "raw/x.md", vault)
    prompt = calls[0]["messages"][0]["content"]
    assert "Language Guide" in prompt
    path = vault / result.path
    before = _snapshot_tree(vault)
    dry = validate_proposal_file(path, vault)
    assert _snapshot_tree(vault) == before
    applied = validate_proposal_file(path, vault, apply=True)

    if extra_link:
        assert f"Broken wikilink: {broken}" in broken_links
        assert dry.status == applied.status == "rejected_post_lint"
        # A refused apply records the decision without changing any vault content.
        after = _snapshot_tree(vault)
        rejection = after.pop(f".octopus-kb/rejections/{result.proposal_id}.json")
        assert json.loads(rejection[1])["decision_status"] == "rejected_post_lint"
        assert after == before | {".octopus-kb/rejections": ("dir", None)}
        return

    assert dry.status == "pass"
    assert applied.status == "applied"
    pages = load_view(vault).pages
    titles = {page.path: page.title for page in pages}
    for op in ops:
        assert titles[op["path"]] == op["frontmatter"]["title"]
    findings = lint_pages(pages, vault_root=vault)
    assert not any(f.code == "BROKEN_LINK" for f in findings)
    assert {f.path for f in findings if f.code == "ORPHAN_PAGE"} == {"wiki/concepts/csharp.md", "wiki/concepts/foo.md"}
    assert r".md suffix in any letter case, or contains `/`, `\`, `#`, `|`, `[` or `]`" in prompt


# --- D7 / R12.8: Dry validate performs ZERO writes (whole-vault tree snapshot) ---


def test_d7_dry_validate_performs_no_writes_for_all_outcomes(tmp_path):
    vault = _seed(tmp_path)
    _seed_concept(vault, "wiki/concepts/Topic.md", title="Topic")
    # Also create a non-round-trippable page (comment inside the replaced aliases span)
    lossy = vault / "wiki" / "concepts" / "Lossy.md"
    lossy.write_text(
        '---\ntitle: "Lossy"\ntype: concept\nlang: en\nrole: concept\n'
        'layer: wiki\nsource_of_truth: canonical\naliases: [A, # comment\n  B]\ntags: []\nsummary: "s"\n---\n# Lossy\n',
        encoding="utf-8",
    )

    # Prepare proposal files BEFORE snapshotting so we check zero new files/changes after dry validate
    cases: list[tuple[str, Path, str | type[Exception]]] = []

    # 1. pass
    _, p_pass = _make_proposal(vault, "d7-pass", _append_log_proposal("d7-pass")["operations"])
    cases.append(("pass", p_pass, "pass"))

    # 2. rule defer (confidence 0.5)
    defer_ops = _append_log_proposal("d7-defer")["operations"]
    defer_ops[0]["confidence"] = 0.5
    _, p_defer = _make_proposal(vault, "d7-defer", defer_ops)
    cases.append(("defer", p_defer, "deferred"))

    # 3. frontmatter_not_round_trippable defer
    _, p_lossy = _make_proposal(vault, "d7-lossy", [_add_alias_op("wiki/concepts/Lossy.md", alias="C")])
    cases.append(("lossy", p_lossy, "deferred"))

    # 4. rule hard reject (path escape)
    esc_ops = _append_log_proposal("d7-esc")["operations"]
    esc_ops[0]["path"] = "../outside.md"
    _, p_esc = _make_proposal(vault, "d7-esc", esc_ops)
    cases.append(("hard_reject", p_esc, "rejected"))

    # 5. missing target
    _, p_miss = _make_proposal(vault, "d7-miss", [_add_alias_op("wiki/missing.md")])
    cases.append(("missing_target", p_miss, "rejected"))

    # 6. bad span
    bad_span_op = _create_op("wiki/concepts/BadSpan.md", title="Bad Span")
    bad_span_op["source_span"] = {"path": "raw/x.md", "start_line": 5, "end_line": 2}
    _, p_span = _make_proposal(vault, "d7-span", [bad_span_op])
    cases.append(("bad_span", p_span, "rejected"))

    # 7. overlay lint reject
    broken_op = _create_op("wiki/concepts/BrokenD7.md", title="Broken D7")
    broken_op["body"] = "[[BrokenTarget]]\n"
    _, p_lint = _make_proposal(vault, "d7-lint", [broken_op])
    cases.append(("overlay_lint", p_lint, "rejected_post_lint"))

    # 8. invalid proposal ID
    bad_id_path = vault / "bad-id.json"
    bad_id_payload = _append_log_proposal("placeholder")
    bad_id_payload["id"] = "../../escape"
    bad_id_path.write_text(json.dumps(bad_id_payload), encoding="utf-8")
    cases.append(("invalid_id", bad_id_path, ValidateInputError))

    before = _snapshot_tree(vault)

    for label, prop_path, expected in cases:
        if isinstance(expected, type) and issubclass(expected, Exception):
            with pytest.raises(expected):
                validate_proposal_file(prop_path, vault, apply=False)
        else:
            res = validate_proposal_file(prop_path, vault, apply=False)
            assert res.status == expected, (label, res)

        after = _snapshot_tree(vault)
        assert after == before, f"dry validate mutated vault on case {label!r}: diff={set(after) ^ set(before)}"

    assert not (vault / ".octopus-kb" / "inbox").exists()
    assert not (vault / ".octopus-kb" / "rejections").exists()
    assert not (vault / ".octopus-kb" / "audit").exists()
    assert not (vault / ".octopus-kb" / "locks").exists()
    assert not (vault / ".octopus-kb" / "apply-log.jsonl").exists()


# --- F12: docs reflect pure dry validate ---


def test_f12_docs_updated_for_pure_dry_validate():
    skill_text = (REPO_ROOT / "skills" / "kb-maintain" / "SKILL.md").read_text(encoding="utf-8")
    assert "not a pure dry run" not in skill_text

    gs_text = (REPO_ROOT / "docs" / "getting-started.md").read_text(encoding="utf-8")
    assert "它不是完全只读的预览" not in gs_text
