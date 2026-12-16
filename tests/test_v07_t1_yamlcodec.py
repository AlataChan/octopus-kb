"""T1 RED-first tests: unified PyYAML frontmatter codec (C3/R4, R14.5, V dispute d)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from octopus_kb_compound.adapters.obsidian.codec import (
    canonical_page_to_markdown,
    page_record_to_canonical,
)
from octopus_kb_compound.adapters.obsidian.store import (
    FrontmatterNotRoundTrippableError,
    ObsidianStore,
    safe_add_alias_render,
)
from octopus_kb_compound.apply import apply_proposal, validate_proposal_file
from octopus_kb_compound.frontmatter import FrontmatterError, parse_document, render_frontmatter
from octopus_kb_compound.models import PageRecord
from octopus_kb_compound.page_types import make_concept_meta
from octopus_kb_compound.profile import load_vault_profile
from octopus_kb_compound.schema import validate_frontmatter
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


def test_yamlcodec_loader_dates_yaml11_booleans_bom_and_duplicate_keys():
    from octopus_kb_compound.yamlcodec import dump_frontmatter, load_frontmatter

    raw_yaml = (
        "\ufeff"
        "published: 2026-04-18\n"
        "fetched_at: 2026-04-18T15:30:00+08:00\n"
        "utc_ts: 2026-04-18T00:00:00Z\n"
        "lang: no\n"
        "v_yes: yes\n"
        "v_Yes: Yes\n"
        "v_YES: YES\n"
        "v_no: no\n"
        "v_No: No\n"
        "v_NO: NO\n"
        "v_on: on\n"
        "v_On: On\n"
        "v_ON: ON\n"
        "v_off: off\n"
        "v_Off: Off\n"
        "v_OFF: OFF\n"
        "v_y: y\n"
        "v_Y: Y\n"
        "v_n: n\n"
        "v_N: N\n"
        "b_true: true\n"
        "b_True: True\n"
        "b_TRUE: TRUE\n"
        "b_false: false\n"
        "b_False: False\n"
        "b_FALSE: FALSE\n"
    )
    loaded = load_frontmatter(raw_yaml)

    # Dates stay strings
    assert loaded["published"] == "2026-04-18" and type(loaded["published"]) is str
    assert loaded["fetched_at"] == "2026-04-18T15:30:00+08:00" and type(loaded["fetched_at"]) is str
    assert loaded["utc_ts"] == "2026-04-18T00:00:00Z" and type(loaded["utc_ts"]) is str

    # YAML-1.1 yes/no/on/off/y/n stay strings
    for key, expected in [
        ("lang", "no"),
        ("v_yes", "yes"),
        ("v_Yes", "Yes"),
        ("v_YES", "YES"),
        ("v_no", "no"),
        ("v_No", "No"),
        ("v_NO", "NO"),
        ("v_on", "on"),
        ("v_On", "On"),
        ("v_ON", "ON"),
        ("v_off", "off"),
        ("v_Off", "Off"),
        ("v_OFF", "OFF"),
        ("v_y", "y"),
        ("v_Y", "Y"),
        ("v_n", "n"),
        ("v_N", "N"),
    ]:
        assert loaded[key] == expected and type(loaded[key]) is str, key

    # true/false stay booleans
    for key in ("b_true", "b_True", "b_TRUE"):
        assert loaded[key] is True, key
    for key in ("b_false", "b_False", "b_FALSE"):
        assert loaded[key] is False, key

    # V dispute d probe: published + lang: no validate cleanly against PageMeta schema
    meta_dict = {
        "title": "Page",
        "type": "concept",
        "role": "concept",
        "layer": "wiki",
        "summary": "Valid summary",
        "tags": [],
        **load_frontmatter("published: 2026-04-18\nlang: no\n"),
    }
    assert validate_frontmatter(meta_dict) == []

    # Round-trip preserves types and key order
    dumped = dump_frontmatter(loaded)
    reloaded = load_frontmatter(dumped)
    assert reloaded == loaded
    assert list(reloaded.keys()) == list(loaded.keys())
    for key in loaded:
        assert type(reloaded[key]) is type(loaded[key]), key

    # Duplicate keys rejected
    with pytest.raises(yaml.YAMLError):
        load_frontmatter("title: First\ntitle: Second\n")

    # Unhashable keys rejected
    with pytest.raises(yaml.YAMLError):
        load_frontmatter("? [one, two]\n: val\n")

    # Global yaml.SafeLoader must not have been mutated
    assert any(
        tag == "tag:yaml.org,2002:timestamp"
        for tag, _ in yaml.SafeLoader.yaml_implicit_resolvers["2"]
    )


def test_yamlcodec_round_trip_all_required_shapes():
    from octopus_kb_compound.yamlcodec import dump_frontmatter, load_frontmatter

    long_summary = "x" * 72 + "Z" * 58
    raw = (
        'title: "RAG: 检索增强"\n'
        "type: concept\n"
        "lang: no\n"
        "published: 2026-04-18\n"
        "word_yes: yes\n"
        "word_on: on\n"
        "word_off: off\n"
        "flag_true: true\n"
        "flag_false: false\n"
        "aliases: [检索增强生成, 'Retrieval-Augmented: Generation', \"O'Reilly\", 'say \"hi\"']\n"
        "unindented:\n"
        "- First\n"
        "- Second\n"
        "four_space:\n"
        "    - alpha\n"
        "    - beta\n"
        "folded: >\n"
        "  Folded line one\n"
        "  folded line two\n"
        "literal: |\n"
        "  Literal para one.\n"
        "\n"
        "  Literal para two.\n"
        "literal_strip: |-\n"
        "  No trailing newline\n"
        f"long_summary: {long_summary}\n"
        'colon_val: "Vector: Store — http://example.com:8080/a:b"\n'
        'backslash_val: "C:\\\\Users\\\\demo"\n'
        "custom_unknown: {nested_key: '值: 1', items: [1, true, 'no']}\n"
    )
    loaded = load_frontmatter(raw)
    dumped = dump_frontmatter(loaded)
    reloaded = load_frontmatter(dumped)

    assert reloaded == loaded
    assert list(reloaded.keys()) == list(loaded.keys())
    assert reloaded["aliases"] == [
        "检索增强生成",
        "Retrieval-Augmented: Generation",
        "O'Reilly",
        'say "hi"',
    ]
    assert reloaded["unindented"] == ["First", "Second"]
    assert reloaded["four_space"] == ["alpha", "beta"]
    assert reloaded["folded"] == "Folded line one folded line two"
    assert reloaded["literal"] == "Literal para one.\n\nLiteral para two."
    assert reloaded["literal_strip"] == "No trailing newline"
    assert reloaded["long_summary"] == long_summary
    assert reloaded["custom_unknown"] == {"nested_key": "值: 1", "items": [1, True, "no"]}


def test_parse_document_handles_bom_and_full_yaml_constructs():
    raw = (
        "\ufeff---\n"
        "title: 知识库\n"
        "lang: no\n"
        "published: 2026-04-18\n"
        "aliases: [KB, 知识库系统]\n"
        "tags:\n"
        "- ai\n"
        "- rag\n"
        "summary: >\n"
        "  First line\n"
        "  second line\n"
        "---\n"
        "# Body\n"
    )
    fm, body = parse_document(raw, strict=True)
    assert fm["title"] == "知识库"
    assert fm["lang"] == "no" and type(fm["lang"]) is str
    assert fm["published"] == "2026-04-18" and type(fm["published"]) is str
    assert fm["aliases"] == ["KB", "知识库系统"]
    assert fm["tags"] == ["ai", "rag"]
    assert fm["summary"] == "First line second line"
    assert body == "# Body"

    with pytest.raises(FrontmatterError):
        parse_document("---\ntitle: A\ntitle: B\n---\nbody\n", strict=True)


def test_r14_5_profile_reads_quoted_inline_and_unindented_exclude_globs(tmp_path: Path):
    vault = tmp_path / "profile-vault"
    (vault / "docs").mkdir(parents=True)
    (vault / "docs" / "one.md").write_text("Only content\n", encoding="utf-8")
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "keep.md").write_text("---\ntitle: Keep\n---\nBody\n", encoding="utf-8")

    for label, excl in [
        ("quoted-block", '\n  - "docs/**"'),
        ("single-quoted-block", "\n  - 'docs/**'"),
        ("inline-list", ' ["docs/**"]'),
        ("unindented-block", "\n- docs/**"),
        ("plain-block", "\n  - docs/**"),
    ]:
        (vault / ".octopus-kb.yml").write_text(
            f"\ufeff# profile comment\nschema: start.md\nindex: home.md\nexclude_globs:{excl}\n",
            encoding="utf-8",
        )
        profile = load_vault_profile(vault)
        assert profile.exclude_globs == ["docs/**"], label
        visible = [p.path for p in ObsidianStore(vault).list_page_records()]
        assert "docs/one.md" not in visible, label
        assert "wiki/keep.md" in visible, label


def test_c3_r4_f6_add_alias_succeeds_losslessly_and_comments_still_refuse(tmp_path: Path):
    vault = _seed_with_raw(tmp_path, "c3-full")

    # C3 inline lists: keeps both aliases and tags remains a list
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
    p_inline = vault / "wiki" / "inline.md"
    p_inline.write_text(inline_page, encoding="utf-8")
    res = validate_proposal_file(_alias_prop(vault, "wiki/inline.md", "RAG Ops", "p-c3-inline"), vault, apply=True)
    assert res.status == "applied"
    fm, body = parse_document(p_inline.read_text(encoding="utf-8"))
    assert fm["aliases"] == ["检索增强生成", "Retrieval-Augmented Generation", "RAG Ops"]
    assert fm["tags"] == ["ai", "rag"] and isinstance(fm["tags"], list)
    assert body == "text"

    # C3 unindented block list
    zero_page = (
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
    p_zero = vault / "wiki" / "zero.md"
    p_zero.write_text(zero_page, encoding="utf-8")
    res = validate_proposal_file(_alias_prop(vault, "wiki/zero.md", "Third", "p-c3-zero"), vault, apply=True)
    assert res.status == "applied"
    fm, _ = parse_document(p_zero.read_text(encoding="utf-8"))
    assert fm["aliases"] == ["First", "Second", "Third"]

    # F6 shapes: 4-space list, blank line in literal block, folded block, wrapped scalar, flow map, BOM, dates, bools
    rich_shapes = {
        "four-space": (
            "---\n"
            "title: FourSpace\n"
            "type: concept\n"
            "lang: no\n"
            "role: concept\n"
            "layer: wiki\n"
            "published: 2026-04-18\n"
            "enabled: true\n"
            "disabled: false\n"
            "mode: on\n"
            "summary: S\n"
            "tags:\n"
            "    - ai\n"
            "    - rag\n"
            "---\n"
            "body\n"
        ),
        "blank-in-literal": (
            "---\n"
            "title: BlankLiteral\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: |\n"
            "  First paragraph.\n"
            "\n"
            "  Second paragraph.\n"
            "---\n"
            "body\n"
        ),
        "folded-block": (
            "---\n"
            "title: FoldedBlock\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: >\n"
            "  First folded\n"
            "  second folded\n"
            "---\n"
            "body\n"
        ),
        "wrapped-plain": (
            "---\n"
            "title: WrappedPlain\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: First line of summary\n"
            "  second wrapped line\n"
            "---\n"
            "body\n"
        ),
        "flow-map": (
            "---\n"
            "title: FlowMap\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: S\n"
            "extra: {a: 1, b: 2}\n"
            "---\n"
            "body\n"
        ),
        "bom-page": (
            "\ufeff---\n"
            "title: BomPage\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            "summary: S\n"
            "---\n"
            "body\n"
        ),
        "hash-in-value": (
            "---\n"
            "title: C#\n"
            "type: concept\n"
            "lang: en\n"
            "role: concept\n"
            "layer: wiki\n"
            'tags: ["Foo # bar"]\n'
            "summary: |\n"
            "  # Not a YAML comment\n"
            "---\n"
            "body\n"
        ),
    }
    for idx, (name, content) in enumerate(rich_shapes.items()):
        page = vault / "wiki" / f"{name}.md"
        page.write_text(content, encoding="utf-8")
        before_fm, before_body = parse_document(content)
        res = validate_proposal_file(
            _alias_prop(vault, f"wiki/{name}.md", f"Alias-{idx}", f"p-rich-{name}"),
            vault,
            apply=True,
        )
        assert res.status == "applied", f"{name}: {res}"
        after_text = page.read_text(encoding="utf-8")
        if content.startswith("\ufeff"):
            assert after_text.startswith("\ufeff")
        after_fm, after_body = parse_document(after_text)
        assert after_fm["aliases"] == [f"Alias-{idx}"]
        assert {k: v for k, v in after_fm.items() if k != "aliases"} == {
            k: v for k, v in before_fm.items() if k != "aliases"
        }
        for k, v in before_fm.items():
            if k != "aliases":
                assert type(after_fm[k]) is type(v), (name, k)
        assert after_body == before_body

    # Comments MUST still refuse rewrites (PyYAML drops comments)
    for cname, content in [
        (
            "full-comment",
            "---\n# keep me\ntitle: Commented\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\nsummary: S\n---\ntext\n",
        ),
        (
            "trailing-comment",
            "---\ntitle: Commented2 # trailing\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\nsummary: S\n---\ntext\n",
        ),
        (
            "quoted-trailing-comment",
            '---\ntitle: "Commented3" # keep\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\nsummary: S\n---\ntext\n',
        ),
    ]:
        page = vault / "wiki" / f"{cname}.md"
        page.write_text(content, encoding="utf-8")
        before_bytes = page.read_bytes()
        with pytest.raises(FrontmatterNotRoundTrippableError):
            safe_add_alias_render(content, "NewAlias")
        res = apply_proposal(vault, json.loads(_alias_prop(vault, f"wiki/{cname}.md", "NewAlias", f"p-{cname}").read_text()))
        assert res.status == "deferred"
        assert res.message == "frontmatter_not_round_trippable"
        assert page.read_bytes() == before_bytes


def test_r4_long_summary_survives_two_alias_edits_via_render_frontmatter(tmp_path: Path):
    vault = _seed_with_raw(tmp_path, "r4-long")
    summary_text = "x" * 72 + "Z" * 58
    page = vault / "wiki" / "long.md"
    page.write_text(render_frontmatter(make_concept_meta("Long", summary=summary_text)) + "\ntext\n", encoding="utf-8")
    before_fm, _ = parse_document(page.read_text(encoding="utf-8"))
    for n in range(2):
        res = validate_proposal_file(
            _alias_prop(vault, "wiki/long.md", f"RAG Ops{n}", f"p-r4-{n}"),
            vault,
            apply=True,
        )
        assert res.status == "applied"
    after_fm, _ = parse_document(page.read_text(encoding="utf-8"))
    assert after_fm["summary"] == before_fm["summary"]
    assert "Z" * 58 in after_fm["summary"]
    assert after_fm["aliases"] == ["RAG Ops0", "RAG Ops1"]


def test_create_page_codec_byte_identical_for_ordinary_frontmatter():
    record = PageRecord(
        path="wiki/concepts/Late Chunking.md",
        title="Late Chunking",
        body="# Late Chunking\n",
        frontmatter={
            "title": "Late Chunking",
            "type": "concept",
            "lang": "en",
            "role": "concept",
            "layer": "wiki",
            "aliases": ["LC"],
            "tags": [],
            "summary": "Chunking after token context.",
        },
    )
    rendered = canonical_page_to_markdown(page_record_to_canonical(record))
    expected = (
        "---\n"
        'title: "Late Chunking"\n'
        'type: "concept"\n'
        'lang: "en"\n'
        'role: "concept"\n'
        'layer: "wiki"\n'
        "aliases:\n"
        '  - "LC"\n'
        "tags: []\n"
        'summary: "Chunking after token context."\n'
        "---\n"
        "# Late Chunking\n"
    )
    assert rendered == expected


def test_clip_block_scalar_matches_v06_semantics_and_keep_strip_quoted_untouched(tmp_path: Path):
    import textwrap
    from octopus_kb_compound.models import PageMeta
    from octopus_kb_compound.yamlcodec import load_frontmatter

    # 1. render_frontmatter -> parse_document round-trip for short, 100-char wrapped, and CJK summaries
    short_summary = "short summary"
    wrapped_input = " ".join(["word"] * 20) + "."
    assert len(wrapped_input) == 100
    wrapped_expected_v06 = "\n".join(textwrap.wrap(wrapped_input, width=72))
    assert "\n" in wrapped_expected_v06
    cjk_summary = "这是一个关于知识库架构与文档预处理的中文摘要示例。"

    for original, expected in [
        (short_summary, short_summary),
        (wrapped_input, wrapped_expected_v06),
        (cjk_summary, cjk_summary),
    ]:
        meta = PageMeta(
            title="Test",
            page_type="concept",
            lang="zh",
            role="concept",
            layer="wiki",
            summary=original,
        )
        rendered = render_frontmatter(meta)
        parsed, _ = parse_document(rendered + "\n# Body\n")
        assert parsed["summary"] == expected
        assert not parsed["summary"].endswith("\n")

    # 2. Multi-line clip literal `|` matches v0.6 ('a\nb', no trailing newline)
    fm_multi, _ = parse_document("---\ntitle: M\nsummary: |\n  a\n  b\n---\nbody\n")
    assert fm_multi["summary"] == "a\nb"

    # 3. Keep (`|+`, `>+`), strip (`|-`, `>-`), indent indicators, anchors, and plain/quoted scalars
    sample = (
        "clip_lit: |\n  clip line\n"
        "clip_fold: >\n  fold a\n  fold b\n"
        "keep_lit: |+\n  keep one\n"
        "keep_lit_two: |+\n  keep two\n\n"
        "keep_fold: >+\n  keep fold\n\n"
        "strip_lit: |-\n  strip line\n"
        "strip_fold: >-\n  strip a\n  strip b\n"
        "indent_clip: |2\n  indented\n"
        "indent_keep: |2+\n  indented keep\n"
        "anchor_clip: &ac |\n  anchored\n"
        "anchor_clip_ref: *ac\n"
        "anchor_keep: &ak |+\n  anchored keep\n"
        "anchor_keep_ref: *ak\n"
        'quoted_nl: "quoted\\n"\n'
        "plain_val: plain value\n"
    )
    loaded = load_frontmatter(sample)
    assert loaded["clip_lit"] == "clip line"
    assert loaded["clip_fold"] == "fold a fold b"
    assert loaded["keep_lit"] == "keep one\n"
    assert loaded["keep_lit_two"] == "keep two\n\n"
    assert loaded["keep_fold"] == "keep fold\n\n"
    assert loaded["strip_lit"] == "strip line"
    assert loaded["strip_fold"] == "strip a strip b"
    assert loaded["indent_clip"] == "indented"
    assert loaded["indent_keep"] == "indented keep\n"
    assert loaded["anchor_clip"] == "anchored"
    assert loaded["anchor_clip_ref"] == "anchored"
    assert loaded["anchor_keep"] == "anchored keep\n"
    assert loaded["anchor_keep_ref"] == "anchored keep\n"
    assert loaded["quoted_nl"] == "quoted\n"
    assert loaded["plain_val"] == "plain value"

    # 4. add_alias on a page with `summary: |` leaves parsed summary unchanged (and survives repeated edits)
    vault = _seed_with_raw(tmp_path, "clip-alias")
    page = vault / "wiki" / "clip_summary.md"
    page.write_text(
        render_frontmatter(make_concept_meta("ClipTest", summary=short_summary)) + "\n# Body\n",
        encoding="utf-8",
    )
    before_fm, _ = parse_document(page.read_text(encoding="utf-8"))
    assert before_fm["summary"] == short_summary

    res = validate_proposal_file(
        _alias_prop(vault, "wiki/clip_summary.md", "ClipAlias", "p-clip-alias"),
        vault,
        apply=True,
    )
    assert res.status == "applied"
    after_fm, _ = parse_document(page.read_text(encoding="utf-8"))
    assert after_fm["summary"] == short_summary
    assert after_fm["aliases"] == ["ClipAlias"]

    # 5. add_alias on a page mixing clip `|` and keep `|+` preserves both semantics
    mixed = vault / "wiki" / "mixed_chomp.md"
    mixed.write_text(
        "---\n"
        "title: MixedChomp\n"
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        "summary: |\n"
        "  a\n"
        "  b\n"
        "keep_note: |+\n"
        "  keep newline\n"
        "---\n"
        "# Body\n",
        encoding="utf-8",
    )
    res_mixed = validate_proposal_file(
        _alias_prop(vault, "wiki/mixed_chomp.md", "MixedAlias", "p-mixed-chomp"),
        vault,
        apply=True,
    )
    assert res_mixed.status == "applied"
    mixed_fm, _ = parse_document(mixed.read_text(encoding="utf-8"))
    assert mixed_fm["summary"] == "a\nb"
    assert mixed_fm["keep_note"] == "keep newline\n"
    assert mixed_fm["aliases"] == ["MixedAlias"]

    # 6. Profile loader (.octopus-kb.yml) also applies clip chomping v0.6 semantics
    prof_vault = tmp_path / "profile-clip"
    prof_vault.mkdir()
    (prof_vault / ".octopus-kb.yml").write_text(
        "schema: |\n  wiki/LLM_wiki.md\nindex: >\n  wiki/index.md\n",
        encoding="utf-8",
    )
    prof = load_vault_profile(prof_vault)
    assert prof.schema == "wiki/LLM_wiki.md"
    assert prof.index == "wiki/index.md"


