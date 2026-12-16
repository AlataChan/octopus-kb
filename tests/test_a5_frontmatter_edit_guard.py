"""A5 regression tests: frontmatter edit guard with PyYAML BaseLoader oracle (C3, R4.1, F6)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml

from octopus_kb_compound.apply import apply_proposal, validate_proposal_file
from octopus_kb_compound.frontmatter import render_frontmatter
from octopus_kb_compound.page_types import make_concept_meta
from tests.test_apply import _append_log_proposal, _seed


def _seed_with_raw(tmp_path: Path, name: str = "vault") -> Path:
    vault = _seed(tmp_path / name)
    (vault / "raw").mkdir(exist_ok=True)
    (vault / "raw" / "x.md").write_text("actual source\n", encoding="utf-8")
    return vault


def _alias_prop(vault: Path, target_page: str, alias: str = "RAG Ops", proposal_id: str = "p-alias") -> Path:
    proposal = _append_log_proposal(proposal_id)
    proposal["source"]["sha256"] = hashlib.sha256((vault / "raw" / "x.md").read_bytes()).hexdigest()
    proposal["operations"] = [
        {
            "op": "add_alias",
            "target_page": target_page,
            "alias": alias,
            "rationale": "evidence",
            "confidence": 0.95,
        }
    ]
    dest = vault / ".octopus-kb" / "proposals" / f"{proposal_id}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(proposal), encoding="utf-8")
    return dest


def _extract_fm_baseloader(text: str) -> dict:
    parts = text.split("---\n", 2)
    assert len(parts) == 3
    fm_text = parts[1].rsplit("\n---", 1)[0] if "\n---" in parts[1] else parts[1]
    return yaml.load(fm_text, Loader=yaml.BaseLoader)


def _assert_deferred_and_unchanged(vault: Path, page_rel: str, content: str, case_id: str) -> None:
    page = vault / page_rel
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(content, encoding="utf-8")
    before = page.read_bytes()

    p_path = _alias_prop(vault, page_rel, "RAG Ops", f"p-{case_id}")
    dry = validate_proposal_file(p_path, vault, apply=False)
    assert dry.status == "deferred", f"{case_id}: expected deferred on dry validate, got {dry}"
    assert dry.message == "frontmatter_not_round_trippable"
    assert page.read_bytes() == before

    applied = validate_proposal_file(p_path, vault, apply=True)
    assert applied.status == "deferred", f"{case_id}: expected deferred on apply, got {applied}"
    assert applied.message == "frontmatter_not_round_trippable"
    assert page.read_bytes() == before

    direct = apply_proposal(vault, json.loads(p_path.read_text(encoding="utf-8")))
    assert direct.status == "deferred", f"{case_id}: expected deferred on direct apply, got {direct}"
    assert direct.message == "frontmatter_not_round_trippable"
    assert page.read_bytes() == before


def _assert_applied_losslessly(
    vault: Path,
    page_rel: str,
    content: str,
    case_id: str,
    *,
    alias: str = "RAG Ops",
    expected_aliases: list[str],
    check_tags: list[str] | None = None,
) -> None:
    page = vault / page_rel
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(content, encoding="utf-8")
    had_bom = content.startswith("\ufeff")
    before_fm = _extract_fm_baseloader(content[1:] if had_bom else content)
    before_body = (content[1:] if had_bom else content).split("---\n", 2)[2]

    p_path = _alias_prop(vault, page_rel, alias, f"p-{case_id}")
    dry = validate_proposal_file(p_path, vault, apply=False)
    assert dry.status == "pass", f"{case_id}: expected pass on dry validate, got {dry}"

    applied = validate_proposal_file(p_path, vault, apply=True)
    assert applied.status == "applied", f"{case_id}: expected applied, got {applied}"

    after_text = page.read_text(encoding="utf-8")
    assert after_text.startswith("\ufeff") == had_bom
    after_fm = _extract_fm_baseloader(after_text[1:] if had_bom else after_text)
    after_body = (after_text[1:] if had_bom else after_text).split("---\n", 2)[2]

    assert after_fm["aliases"] == expected_aliases
    assert {k: v for k, v in after_fm.items() if k != "aliases"} == {
        k: v for k, v in before_fm.items() if k != "aliases"
    }
    if check_tags is not None:
        assert after_fm["tags"] == check_tags and isinstance(after_fm["tags"], list)
    assert after_body == before_body


def test_v_probe_c3_inline_aliases_tags_and_unindented_list_apply_losslessly(tmp_path):
    vault = _seed_with_raw(tmp_path, "c3")
    inline_page = (
        "---\n"
        "title: RAG\n"
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        "summary: RAG\n"
        "aliases: [检索增强生成, Retrieval-Augmented Generation]\n"
        "tags: [ai, rag]\n"
        "---\n"
        "text\n"
    )
    _assert_applied_losslessly(
        vault,
        "wiki/inline.md",
        inline_page,
        "c3-inline",
        expected_aliases=["检索增强生成", "Retrieval-Augmented Generation", "RAG Ops"],
        check_tags=["ai", "rag"],
    )

    zero_indent_page = (
        "---\n"
        "title: Zero\n"
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        "summary: Zero\n"
        "aliases:\n"
        "- First\n"
        "- Second\n"
        "---\n"
        "text\n"
    )
    _assert_applied_losslessly(
        vault,
        "wiki/zero.md",
        zero_indent_page,
        "c3-zero",
        alias="Zero Ops",
        expected_aliases=["First", "Second", "Zero Ops"],
    )


def test_f6_round_trippable_constructs_apply_and_comments_remain_deferred(tmp_path):
    vault = _seed_with_raw(tmp_path, "f6")
    round_trippable = {
        "four-space-list": (
            "---\n"
            "title: FourSpace\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "tags:\n"
            "    - ai\n"
            "    - rag\n"
            "---\n"
            "text\n"
        ),
        "blank-line-in-block": (
            "---\n"
            "title: BlankBlock\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: |\n"
            "  First paragraph.\n"
            "\n"
            "  Second paragraph.\n"
            "---\n"
            "text\n"
        ),
        "wrapped-plain-scalar": (
            "---\n"
            "title: WrappedPlain\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: First line of summary\n"
            "  second wrapped line\n"
            "---\n"
            "text\n"
        ),
        "flow-map": (
            "---\n"
            "title: FlowMap\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "extra: {a: 1, b: 2}\n"
            "---\n"
            "text\n"
        ),
    }
    for name, content in round_trippable.items():
        alias = f"Alias-{name}"
        _assert_applied_losslessly(
            vault,
            f"wiki/{name}.md",
            content,
            name,
            alias=alias,
            expected_aliases=[alias],
        )

    commented_outside_aliases = {
        "trailing-comment": (
            "---\n"
            "title: RAG # trailing comment\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "---\n"
            "text\n",
            "# trailing comment",
        ),
        "quoted-trailing-comment": (
            "---\n"
            'title: "RAG" # keep comment\n'
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "---\n"
            "text\n",
            "# keep comment",
        ),
    }
    for name, (content, expected_comment) in commented_outside_aliases.items():
        alias = f"Alias-{name}"
        _assert_applied_losslessly(
            vault,
            f"wiki/{name}.md",
            content,
            name,
            alias=alias,
            expected_aliases=[alias],
        )
        assert expected_comment in (vault / f"wiki/{name}.md").read_text(encoding="utf-8")

    commented_inside_aliases = {
        "alias-inline-comment": (
            "---\n"
            "title: RAG\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "aliases:\n"
            "  - Existing # comment inside aliases\n"
            "---\n"
            "text\n"
        ),
        "alias-flow-comment": (
            "---\n"
            "title: RAG\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "aliases: [\n"
            "  Existing, # keep\n"
            "  Second\n"
            "]\n"
            "---\n"
            "text\n"
        ),
    }
    for name, content in commented_inside_aliases.items():
        _assert_deferred_and_unchanged(vault, f"wiki/{name}.md", content, name)


def test_bom_applies_losslessly_while_full_line_comment_and_invalid_yaml_defer(tmp_path):
    vault = _seed_with_raw(tmp_path, "bom_comments")
    bom_page = (
        "\ufeff---\n"
        "title: BomPage\n"
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        "summary: RAG\n"
        "---\n"
        "text\n"
    )
    _assert_applied_losslessly(
        vault,
        "wiki/bom.md",
        bom_page,
        "bom",
        expected_aliases=["RAG Ops"],
    )

    full_line_comment_page = (
        "---\n"
        "# top-level comment\n"
        "title: RAG\n"
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        "summary: RAG\n"
        "---\n"
        "text\n"
    )
    _assert_applied_losslessly(
        vault,
        "wiki/full-line-comment.md",
        full_line_comment_page,
        "full-line-comment",
        alias="RAG Ops Comment",
        expected_aliases=["RAG Ops Comment"],
    )
    assert "# top-level comment" in (vault / "wiki/full-line-comment.md").read_text(encoding="utf-8")

    cases = {
        "comment-between-aliases": (
            "---\n"
            "title: RAG\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "aliases:\n"
            "  - First\n"
            "  # comment inside aliases\n"
            "  - Second\n"
            "---\n"
            "text\n"
        ),
        "invalid-yaml": (
            "---\n"
            "title: [unclosed\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: RAG\n"
            "---\n"
            "text\n"
        ),
    }
    for name, content in cases.items():
        _assert_deferred_and_unchanged(vault, f"wiki/{name}.md", content, name)


def test_r4_1_wrapped_130_char_summary_survives_two_alias_edits_under_baseloader(tmp_path):
    vault = _seed_with_raw(tmp_path, "r4_1")
    summary_text = "x" * 72 + "Z" * 58
    original_text = render_frontmatter(make_concept_meta("RAG", summary=summary_text)) + "\ntext\n"
    page = vault / "wiki" / "k.md"
    page.write_text(original_text, encoding="utf-8")

    orig_fm = _extract_fm_baseloader(original_text)
    orig_body = original_text.split("---\n", 2)[2]

    for num in range(2):
        p_path = _alias_prop(vault, "wiki/k.md", f"RAG Ops{num}", f"change-{num}")
        res = validate_proposal_file(p_path, vault, apply=True)
        assert res.status == "applied"

    final_text = page.read_text(encoding="utf-8")
    final_fm = _extract_fm_baseloader(final_text)
    final_body = final_text.split("---\n", 2)[2]

    assert {k: v for k, v in final_fm.items() if k != "aliases"} == {
        k: v for k, v in orig_fm.items() if k != "aliases"
    }
    assert final_fm["aliases"] == ["RAG Ops0", "RAG Ops1"]
    assert "Z" * 58 in final_fm["summary"]
    assert final_body == orig_body

    # Also verify unquoted date and YAML-1.1 boolean-like strings (lang: no) survive under BaseLoader
    special_page = vault / "wiki" / "special.md"
    special_orig = (
        "---\n"
        "title: Special\n"
        "type: concept\n"
        "lang: no\n"
        "role: concept\n"
        "layer: wiki\n"
        "published: 2026-04-18\n"
        "tags: []\n"
        "summary: |\n"
        "  Short block summary\n"
        "---\n"
        "body line\n"
    )
    special_page.write_text(special_orig, encoding="utf-8")
    p_sp = _alias_prop(vault, "wiki/special.md", "Alias1", "p-special")
    assert validate_proposal_file(p_sp, vault, apply=True).status == "applied"
    sp_before = _extract_fm_baseloader(special_orig)
    sp_after = _extract_fm_baseloader(special_page.read_text(encoding="utf-8"))
    assert {k: v for k, v in sp_after.items() if k != "aliases"} == {
        k: v for k, v in sp_before.items() if k != "aliases"
    }
    assert sp_after["aliases"] == ["Alias1"]
