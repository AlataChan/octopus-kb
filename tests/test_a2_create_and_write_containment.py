"""A2 regression tests: create_page never overwrites, D6 wiki/** write area, F5 containment."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.apply import (
    ValidateRuntimeError,
    apply_proposal,
    recover_proposal,
    validate_proposal_file,
)
from octopus_kb_compound.ckr.operations import operations_from_proposal
from octopus_kb_compound.frontmatter import render_frontmatter
from octopus_kb_compound.page_types import make_concept_meta
from octopus_kb_compound.resolver import VaultRootError, contained_leaf
from octopus_kb_compound.validators.declarative import (
    VaultState,
    evaluate_chain,
    load_rules,
)
from tests.test_apply import _append_log_proposal, _seed


def _seed_with_raw(tmp_path: Path, name: str = "vault") -> Path:
    vault = _seed(tmp_path / name)
    (vault / "raw").mkdir(exist_ok=True)
    (vault / "raw" / "x.md").write_text("actual source\n", encoding="utf-8")
    return vault


def _create_op(path: str, title: str = "New Concept", body: str = "Written\n", confidence: float = 0.95) -> dict:
    return {
        "op": "create_page",
        "path": path,
        "frontmatter": {
            "title": title,
            "type": "concept",
            "lang": "en",
            "role": "concept",
            "layer": "wiki",
            "summary": "Summary",
        },
        "body": body,
        "rationale": "evidence",
        "confidence": confidence,
        "source_span": {"path": "raw/x.md", "start_line": 1, "end_line": 1},
    }


def _write_prop(vault: Path, ops: list[dict], proposal_id: str = "p1") -> Path:
    proposal = _append_log_proposal(proposal_id)
    proposal["source"]["sha256"] = hashlib.sha256((vault / "raw" / "x.md").read_bytes()).hexdigest()
    proposal["operations"] = ops
    dest = vault / ".octopus-kb" / "proposals" / f"{proposal_id}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(proposal), encoding="utf-8")
    return dest


def test_v_probe_r1_create_page_refuses_all_four_existing_targets(tmp_path):
    vault = _seed_with_raw(tmp_path, "r1")
    targets = {
        "raw/evidence.md": "---\ntitle: Evidence\ntype: raw_source\nlang: en\nrole: raw_source\nlayer: source\n---\nORIGINAL\n",
        "wiki/existing.md": render_frontmatter(make_concept_meta("Old", summary="Original")) + "\nORIGINAL\n",
    }
    for rel, content in targets.items():
        (vault / rel).write_text(content, encoding="utf-8")

    names = ["raw/evidence.md", "wiki/existing.md", "AGENTS.md", "wiki/INDEX.md"]
    originals = {n: (vault / n).read_bytes() for n in names}

    # Combined proposal (exact V R1 probe)
    combined = _write_prop(vault, [_create_op(n, f"New{i}") for i, n in enumerate(names)], "r1-all")
    assert validate_proposal_file(combined, vault, apply=False).status == "rejected"
    assert validate_proposal_file(combined, vault, apply=True).status == "rejected"
    for n in names:
        assert (vault / n).read_bytes() == originals[n]

    # Each individual target must be hard-rejected (even under human_override)
    rules = load_rules(Path("src/octopus_kb_compound/validators/builtins.yaml"))
    for i, n in enumerate(names):
        p_path = _write_prop(vault, [_create_op(n, f"Solo{i}")], f"r1-solo-{i}")
        dry = validate_proposal_file(p_path, vault, apply=False)
        assert dry.status == "rejected", n
        applied = validate_proposal_file(p_path, vault, apply=True)
        assert applied.status == "rejected", n
        assert (vault / n).read_bytes() == originals[n]

        rule_ids = {r["rule_id"] for r in dry.rule_results}
        if n.startswith("wiki/"):
            assert "safety.create_target_exists" in rule_ids
        else:
            assert "safety.forbidden_area" in rule_ids

        # Human override cannot bypass
        verdict = evaluate_chain(
            json.loads(p_path.read_text(encoding="utf-8")),
            VaultState(canonical_keys=set(), page_titles=set(), vault_root=vault.resolve()),
            rules,
            human_override=True,
        )
        assert verdict.final == "reject"

        # Direct adapter refuses too
        ops = operations_from_proposal(json.loads(p_path.read_text(encoding="utf-8")))
        with pytest.raises((FileExistsError, VaultRootError)):
            ObsidianStore(vault).prepare_ops(ops)
        assert (vault / n).read_bytes() == originals[n]


def test_duplicate_create_targets_in_one_proposal_rejected_nfc_and_casefold(tmp_path):
    vault = _seed_with_raw(tmp_path, "dup_creates")
    cases = [
        ("exact", "wiki/concepts/Dup.md", "wiki/concepts/Dup.md"),
        ("casefold", "wiki/concepts/Topic.md", "wiki/concepts/topic.md"),
        ("nfc_nfd", "wiki/concepts/caf\u00e9.md", "wiki/concepts/cafe\u0301.md"),
    ]
    for idx, (label, path_a, path_b) in enumerate(cases):
        ops = [_create_op(path_a, f"TitleA{idx}"), _create_op(path_b, f"TitleB{idx}")]
        p_path = _write_prop(vault, ops, f"dup-{label}")
        dry = validate_proposal_file(p_path, vault, apply=False)
        assert dry.status == "rejected", label
        assert "safety.create_target_exists" in {r["rule_id"] for r in dry.rule_results}
        applied = validate_proposal_file(p_path, vault, apply=True)
        assert applied.status == "rejected", label

        parsed_ops = operations_from_proposal(json.loads(p_path.read_text(encoding="utf-8")))
        with pytest.raises(FileExistsError):
            ObsidianStore(vault).prepare_ops(parsed_ops)


def test_d6_write_area_rejects_non_wiki_paths_even_when_new(tmp_path):
    vault = _seed_with_raw(tmp_path, "d6")
    for idx, target in enumerate(["raw/brand-new.md", "notes/other.md", "AGENTS-extra.md", "wiki"]):
        p_path = _write_prop(vault, [_create_op(target, f"NewOut{idx}")], f"d6-create-{idx}")
        dry = validate_proposal_file(p_path, vault, apply=False)
        assert dry.status == "rejected", target
        assert "safety.forbidden_area" in {r["rule_id"] for r in dry.rule_results}
        direct = apply_proposal(vault, json.loads(p_path.read_text(encoding="utf-8")))
        assert direct.status == "rejected_write_boundary", target
        assert not (vault / target).is_file()

    # append_log and add_alias targeting raw/ or AGENTS.md are also forbidden
    agents_before = (vault / "AGENTS.md").read_bytes()
    raw_before = (vault / "raw" / "x.md").read_bytes()
    for idx, op in enumerate(
        [
            {"op": "append_log", "path": "AGENTS.md", "entry": "x", "rationale": "r", "confidence": 1.0},
            {"op": "append_log", "path": "raw/x.md", "entry": "x", "rationale": "r", "confidence": 1.0},
            {"op": "add_alias", "target_page": "raw/x.md", "alias": "Bad", "rationale": "r", "confidence": 1.0},
        ]
    ):
        p_path = _write_prop(vault, [op], f"d6-op-{idx}")
        assert validate_proposal_file(p_path, vault, apply=False).status == "rejected"
        assert apply_proposal(vault, json.loads(p_path.read_text(encoding="utf-8"))).status == "rejected_write_boundary"

    assert (vault / "AGENTS.md").read_bytes() == agents_before
    assert (vault / "raw" / "x.md").read_bytes() == raw_before


def test_v_probe_r12_4_and_r12_7_parent_symlink_escape_rejected_everywhere(tmp_path):
    vault = _seed_with_raw(tmp_path, "symlink_escape")
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    canary = sibling / "target.md"
    canary.write_text("before\n", encoding="utf-8")

    # Outside-wiki parent symlink (exact V R12.4/R12.7) AND inside-wiki parent symlink
    (vault / "alias").symlink_to(sibling, target_is_directory=True)
    (vault / "wiki" / "escape").symlink_to(sibling, target_is_directory=True)

    for idx, target in enumerate(["alias/target.md", "wiki/escape/target.md", "wiki/escape/new.md"]):
        p_create = _write_prop(vault, [_create_op(target, f"Esc{idx}")], f"esc-c-{idx}")
        assert validate_proposal_file(p_create, vault, apply=False).status == "rejected", target
        assert validate_proposal_file(p_create, vault, apply=True).status == "rejected", target

        p_append = _write_prop(
            vault,
            [{"op": "append_log", "path": target, "entry": "hello", "rationale": "r", "confidence": 1.0}],
            f"esc-a-{idx}",
        )
        assert validate_proposal_file(p_append, vault, apply=False).status == "rejected", target

        store = ObsidianStore(vault)
        ops = operations_from_proposal(json.loads(p_append.read_text(encoding="utf-8")))
        with pytest.raises(VaultRootError):
            store.prepare_ops(ops)
        with pytest.raises(VaultRootError):
            store.apply_ops(ops)

    assert canary.read_text(encoding="utf-8") == "before\n"
    assert not (sibling / "new.md").exists()


def test_in_vault_symlink_wiki_to_raw_is_rejected(tmp_path):
    from octopus_kb_compound.resolver import contained_destination

    vault = _seed_with_raw(tmp_path, "wiki_to_raw")
    raw_canary = vault / "raw" / "evidence.md"
    raw_canary.write_text("ORIGINAL RAW\n", encoding="utf-8")

    (vault / "wiki" / "x").symlink_to(Path("../raw"), target_is_directory=True)
    (vault / "wiki" / "leaf.md").symlink_to(Path("../raw/evidence.md"))

    for target in ("wiki/x/evidence.md", "wiki/x/new.md", "wiki/x/sub/new.md", "wiki/leaf.md"):
        with pytest.raises(VaultRootError):
            contained_destination(vault, target)

        p_path = _write_prop(vault, [_create_op(target, f"Sym{target}")], f"sym-{abs(hash(target)) % 10000}")
        assert validate_proposal_file(p_path, vault, apply=False).status == "rejected", target
        assert apply_proposal(vault, json.loads(p_path.read_text(encoding="utf-8"))).status == "rejected_write_boundary"

        ops = operations_from_proposal(json.loads(p_path.read_text(encoding="utf-8")))
        with pytest.raises(VaultRootError):
            ObsidianStore(vault).prepare_ops(ops)

    assert raw_canary.read_text(encoding="utf-8") == "ORIGINAL RAW\n"
    assert not (vault / "raw" / "new.md").exists()


def test_f5_contained_destination_allows_new_page_in_new_wiki_subdir(tmp_path):
    from octopus_kb_compound.resolver import contained_destination

    vault = _seed_with_raw(tmp_path, "f5_new_page")
    rel = "wiki/brand-new/nested/Page.md"

    # contained_leaf stays read-only and rejects non-existent in-vault leaves as not_found (R13.5)
    with pytest.raises(VaultRootError, match="not_found"):
        contained_leaf(vault, vault / rel)

    dest = contained_destination(vault, rel)
    assert dest == (vault / rel).resolve()

    p_path = _write_prop(vault, [_create_op(rel, "Brand New Page", body="# Brand New\n")], "f5-new")
    assert validate_proposal_file(p_path, vault, apply=False).status == "pass"
    res = validate_proposal_file(p_path, vault, apply=True)
    assert res.status == "applied"
    assert (vault / rel).is_file()
    assert "# Brand New" in (vault / rel).read_text(encoding="utf-8")


def test_create_page_commit_uses_hardlink_closes_race_and_f1_protects_other_writer(tmp_path):
    vault = _seed_with_raw(tmp_path, "race_create")
    rel = "wiki/concepts/RacePage.md"
    other_writer_bytes = b"---\ntitle: Other\n---\nother writer won the race\n"

    p_path = _write_prop(vault, [_create_op(rel, "RacePage", body="my staged content\n")], "p-race")
    proposal = json.loads(p_path.read_text(encoding="utf-8"))

    # Inject another writer creating the file AFTER prepare_ops, right before apply_ops commits
    real_apply_ops = ObsidianStore.apply_ops

    def racing_apply_ops(self, ops, *, prepared=None, staged_dir=None):
        dest = self.root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(other_writer_bytes)
        return real_apply_ops(self, ops, prepared=prepared, staged_dir=staged_dir)

    with patch.object(ObsidianStore, "apply_ops", racing_apply_ops):
        with pytest.raises(ValidateRuntimeError):
            apply_proposal(vault, proposal)

    # Other writer's bytes survived untouched
    assert (vault / rel).read_bytes() == other_writer_bytes

    # F1/M4 per-path recovery leaves the other writer's file untouched and reports conflict
    rec = recover_proposal("p-race", vault)
    assert rec.status == "rolled_back_with_conflicts"
    assert any(c["path"] == rel for c in rec.conflicts)
    assert (vault / rel).read_bytes() == other_writer_bytes


def test_create_page_hardlink_fallback_uses_o_excl(tmp_path):
    vault = _seed_with_raw(tmp_path, "fallback_o_excl")
    store = ObsidianStore(vault)

    # Normal create with os.link raising ENOTSUP falls back to O_CREAT | O_EXCL
    rel1 = "wiki/concepts/FallbackOk.md"
    ops1 = operations_from_proposal({"operations": [_create_op(rel1, "FallbackOk", body="ok\n")]})
    prep1 = store.prepare_ops(ops1)
    with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "not supported")):
        store.apply_ops(ops1, prepared=prep1)
    assert (vault / rel1).is_file()
    assert "ok" in (vault / rel1).read_text(encoding="utf-8")

    # Racing create under ENOTSUP fallback still refuses to overwrite existing file
    rel2 = "wiki/concepts/FallbackRace.md"
    ops2 = operations_from_proposal({"operations": [_create_op(rel2, "FallbackRace", body="loser\n")]})
    prep2 = store.prepare_ops(ops2)
    (vault / rel2).parent.mkdir(parents=True, exist_ok=True)
    (vault / rel2).write_text("winner\n", encoding="utf-8")
    with patch.object(os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
        with pytest.raises(FileExistsError):
            store.apply_ops(ops2, prepared=prep2)
    assert (vault / rel2).read_text(encoding="utf-8") == "winner\n"
