"""Tier B round 1 regression tests for F5 (rules.yaml), F6 (preflight errors), F7 (append snapshot), and F8 (verdict/review parity)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from octopus_kb_compound import apply as apply_mod
from octopus_kb_compound import cli, inbox
from octopus_kb_compound.validators.declarative import RuleSchemaError, load_rules
from octopus_kb_mcp import tools as mcp_tools
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed, _write_proposal
from tests.test_b1_validate_apply_parity import _add_alias_op


_VALID_LOCAL_RULE = (
    b"version: 1\n"
    b"rules:\n"
    b"  - id: local.stop\n"
    b"    applies_to: [append_log]\n"
    b"    check: {op_count: {gt: 0}}\n"
    b"    verdict: reject\n"
    b'    reason_template: "blocked"\n'
)


def _snapshot(vault: Path) -> dict[str, tuple[int, bytes | None]]:
    out: dict[str, tuple[int, bytes | None]] = {}
    for p in sorted(vault.rglob("*")):
        rel = p.relative_to(vault).as_posix()
        st = p.lstat()
        out[rel] = (st.st_mode, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
    return out


# --- F5: rules.yaml loading (duplicate keys, strict UTF-8, template validation, reported input error) ---


@pytest.mark.parametrize(
    "variant,content",
    [
        ("syntax", b"rules: ["),
        ("bad_utf8", b"\xff"),
        ("template", _VALID_LOCAL_RULE.replace(b"blocked", b"{op_count.unknown}")),
        (
            "duplicate",
            _VALID_LOCAL_RULE.replace(b"verdict: reject", b"verdict: reject\n    verdict: pass"),
        ),
    ],
)
def test_f5_malformed_rules_yaml_rejected_as_input_error_across_all_entries(tmp_path, capsys, variant, content):
    vault = _seed(tmp_path)
    proposal = _append_log_proposal("p1")
    prop_path = _write_proposal(vault, proposal)
    meta = vault / ".octopus-kb"
    inbox_file = meta / "inbox" / "p1.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_bytes(prop_path.read_bytes())
    (meta / "rules.yaml").write_bytes(content)

    # Direct loader raises RuleSchemaError
    with pytest.raises(RuleSchemaError):
        load_rules(apply_mod._builtins_rules_path(), meta / "rules.yaml")

    before = _snapshot(vault)
    for call in (
        lambda: apply_mod.validate_proposal_file(prop_path, vault, apply=False),
        lambda: mcp_tools.validate(vault, str(prop_path)),
        lambda: inbox.review_inbox(vault, "p1"),
    ):
        with pytest.raises(apply_mod.ValidateInputError):
            call()
        assert _snapshot(vault) == before

    for call in (
        lambda: apply_mod.validate_proposal_file(prop_path, vault, apply=True),
        lambda: mcp_tools.validate(vault, str(prop_path), apply=True),
        lambda: inbox.accept_inbox(vault, "p1"),
    ):
        with pytest.raises(apply_mod.ValidateInputError):
            call()

    # CLI never produces a traceback and exits non-zero with error on stderr
    for argv in (
        ["validate", str(prop_path), "--vault", str(vault)],
        ["validate", str(prop_path), "--vault", str(vault), "--apply"],
        ["inbox", "--vault", str(vault), "--review", "p1"],
        ["inbox", "--vault", str(vault), "--review", "p1", "--accept"],
    ):
        rc = cli.main(argv)
        assert rc != 0
        assert capsys.readouterr().err.strip()

    assert (vault / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_f5_valid_local_rule_still_rejects_cleanly(tmp_path):
    vault = _seed(tmp_path)
    proposal = _append_log_proposal("p1")
    prop_path = _write_proposal(vault, proposal)
    meta = vault / ".octopus-kb"
    inbox_file = meta / "inbox" / "p1.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_bytes(prop_path.read_bytes())
    (meta / "rules.yaml").write_bytes(_VALID_LOCAL_RULE)

    before = _snapshot(vault)
    dry = apply_mod.validate_proposal_file(prop_path, vault, apply=False)
    assert _snapshot(vault) == before
    assert dry.status == "rejected"
    assert dry.verdict == "reject"

    rev = inbox.review_inbox(vault, "p1")
    assert rev["current_verdict"] == "reject"
    acc = inbox.accept_inbox(vault, "p1")
    assert acc.status == "rejected"
    assert acc.verdict == "reject"
    assert (vault / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


# --- F6: preflight read & decode error translation ---


def test_f6_read_error_in_preflight_translates_to_runtime_error_and_exit_1(tmp_path, capsys):
    vault = _seed(tmp_path)
    prop_path = _write_proposal(vault, _append_log_proposal("p1"))

    with patch.object(apply_mod.ObsidianStore, "prepare_ops", side_effect=OSError(5, "test input read error")):
        for apply_flag in (False, True):
            with pytest.raises(apply_mod.ValidateRuntimeError, match="test input read error"):
                apply_mod.validate_proposal_file(prop_path, vault, apply=apply_flag)
        for suffix in ([], ["--apply"]):
            rc = cli.main(["validate", str(prop_path), "--vault", str(vault), *suffix])
            assert rc == 1
            assert "test input read error" in capsys.readouterr().err

    assert (vault / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_f6_non_utf8_append_target_translates_to_runtime_error_and_exit_1(tmp_path, capsys):
    vault = _seed(tmp_path)
    (vault / "wiki" / "LOG.md").write_bytes(b"\xff")
    prop_path = _write_proposal(vault, _append_log_proposal("p1"))

    for apply_flag in (False, True):
        with pytest.raises(apply_mod.ValidateRuntimeError):
            apply_mod.validate_proposal_file(prop_path, vault, apply=apply_flag)
    for suffix in ([], ["--apply"]):
        rc = cli.main(["validate", str(prop_path), "--vault", str(vault), *suffix])
        assert rc == 1
        assert capsys.readouterr().err.strip()

    assert (vault / "wiki" / "LOG.md").read_bytes() == b"\xff"


# --- F7: append snapshot must exist unless earlier create supplied it ---


def test_f7_disappearing_append_target_rejects_target_missing_never_creates(tmp_path):
    vault = _seed(tmp_path)
    proposal = _append_log_proposal("p1")
    target = vault / "wiki" / "LOG.md"
    # Supply valid frontmatter in entry so overlay lint would pass if append fell back to create
    proposal["operations"][0]["entry"] = (
        "---\n"
        'title: "Log"\n'
        "type: log\n"
        "lang: en\n"
        "role: log\n"
        "layer: wiki\n"
        "tags: []\n"
        'summary: "Vault log."\n'
        "---\n"
        "# Log\n\n- second entry"
    )

    real_check = apply_mod._target_existence_error

    def rename_after_check(root, working):
        res = real_check(root, working)
        assert res is None
        target.rename(vault / "wiki" / "Archived.md")
        return res

    with patch.object(apply_mod, "_target_existence_error", rename_after_check):
        result = apply_mod.apply_proposal(vault, proposal)

    assert result.status == "rejected"
    assert result.verdict == "reject"
    assert result.message == "target_missing:wiki/LOG.md"
    assert not target.exists(), "disappeared append target must never be recreated"
    assert (vault / "wiki" / "Archived.md").is_file()
    assert not (vault / ".octopus-kb" / "audit" / "p1.a1.json").exists()


def test_f7_create_then_append_same_proposal_succeeds(tmp_path):
    vault = _seed(tmp_path)
    proposal = _append_log_proposal("p-create-append")
    proposal["operations"] = [
        _create_op("wiki/concepts/FreshLog.md", title="Fresh Log"),
        {
            "op": "append_log",
            "path": "wiki/concepts/FreshLog.md",
            "entry": "- appended after create",
            "rationale": "r",
            "confidence": 0.95,
        },
    ]
    prop_path = _write_proposal(vault, proposal)
    dry = apply_mod.validate_proposal_file(prop_path, vault, apply=False)
    assert dry.status == "pass"
    assert dry.verdict == "pass"

    applied = apply_mod.validate_proposal_file(prop_path, vault, apply=True)
    assert applied.status == "applied"
    assert "- appended after create" in (vault / "wiki" / "concepts" / "FreshLog.md").read_text(encoding="utf-8")


# --- F8: verdict and outcome agreement + inbox review full preflight parity ---


def test_f8_rejected_preflight_outcomes_never_carry_verdict_pass(tmp_path):
    vault = _seed(tmp_path)

    # Missing append target (test_preflight[append])
    p_append = _append_log_proposal("p-miss-append")
    p_append["operations"][0]["path"] = "wiki/missing.md"
    f_append = _write_proposal(vault, p_append)
    dry_append = apply_mod.validate_proposal_file(f_append, vault, apply=False)
    app_append = apply_mod.validate_proposal_file(f_append, vault, apply=True)
    assert dry_append.status == "rejected" and dry_append.verdict == "reject"
    assert app_append.status == "rejected" and app_append.verdict == "reject"

    # Missing alias target
    p_alias = _append_log_proposal("p-miss-alias")
    p_alias["operations"] = [_add_alias_op("wiki/missing.md")]
    f_alias = _write_proposal(vault, p_alias)
    dry_alias = apply_mod.validate_proposal_file(f_alias, vault, apply=False)
    app_alias = apply_mod.validate_proposal_file(f_alias, vault, apply=True)
    assert dry_alias.status == "rejected" and dry_alias.verdict == "reject"
    assert app_alias.status == "rejected" and app_alias.verdict == "reject"

    # Overlay post-lint rejection
    p_lint = _append_log_proposal("p-lint-rej")
    p_lint["operations"] = [_create_op("wiki/Page.md", body="[[broken-missing]]")]
    f_lint = _write_proposal(vault, p_lint)
    dry_lint = apply_mod.validate_proposal_file(f_lint, vault, apply=False)
    app_lint = apply_mod.validate_proposal_file(f_lint, vault, apply=True)
    assert dry_lint.status == "rejected_post_lint" and dry_lint.verdict == "reject"
    assert app_lint.status == "rejected_post_lint" and app_lint.verdict == "reject"

    # Source changed rejection
    (vault / "raw" / "x.md").write_bytes(b"changed")
    p_src = _append_log_proposal("p-src-rej")
    f_src = _write_proposal(vault, p_src)
    dry_src = apply_mod.validate_proposal_file(f_src, vault, apply=False)
    app_src = apply_mod.validate_proposal_file(f_src, vault, apply=True)
    assert dry_src.status == "rejected" and dry_src.verdict == "reject"
    assert app_src.status == "rejected" and app_src.verdict == "reject"


def test_f8_inbox_review_matches_accept_preflight_for_missing_alias_target(tmp_path):
    vault = _seed(tmp_path)
    proposal = _append_log_proposal("p1")
    proposal["operations"] = [_add_alias_op("wiki/not-here.md")]
    inbox_path = vault / ".octopus-kb" / "inbox" / "p1.json"
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    inbox_path.write_text(json.dumps(proposal), encoding="utf-8")

    before = _snapshot(vault)
    reviewed = inbox.review_inbox(vault, "p1")
    assert _snapshot(vault) == before, "inbox review must remain read-only"
    assert reviewed["current_verdict"] == "reject"
    assert reviewed["status"] == "rejected"
    assert "target_missing:wiki/not-here.md" in (reviewed.get("message") or "")

    accepted = inbox.accept_inbox(vault, "p1")
    assert accepted.status == "rejected"
    assert accepted.verdict == "reject"
    assert accepted.message == reviewed["message"]
    assert inbox_path.exists()
