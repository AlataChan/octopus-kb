"""T2 RED-first tests: unified wikilink parser, path-first resolution (R11), embeds, C++/C#/C, and CJK suggest-links."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.cli import main
from octopus_kb_compound.export import export_graph_artifacts
from octopus_kb_compound.frontmatter import render_frontmatter
from octopus_kb_compound.impact import find_impacted_pages
from octopus_kb_compound.links import (
    build_alias_index,
    find_alias_collisions,
    normalize_page_name,
    suggest_links,
)
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.lookup import lookup_term
from octopus_kb_compound.models import PageRecord
from octopus_kb_compound.neighbors import compute_neighbors
from octopus_kb_compound.page_types import make_concept_meta
from octopus_kb_compound.retrieve import build_retrieval_bundle
from octopus_kb_mcp.tools import export_graph


def _put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _page_text(title: str, *, role: str = "concept", aliases: list[str] | None = None, body: str = "") -> str:
    alias_block = ""
    if aliases:
        alias_block = "aliases:\n" + "".join(f'  - "{a}"\n' for a in aliases)
    page_type = "meta" if role in ("index", "schema") else role
    return (
        "---\n"
        f'title: "{title}"\n'
        f"type: {page_type}\n"
        "lang: en\n"
        f"role: {role}\n"
        "layer: wiki\n"
        f"{alias_block}"
        "tags: []\n"
        'summary: "Summary."\n'
        "---\n"
        f"{body}\n"
    )


def test_parse_wikilinks_variants_spans_and_code_stripping():
    from octopus_kb_compound.links import WikiLink, parse_wikilinks

    text = (
        "Plain [[Target]] and aliased [[Target|Alias Text]].\n"
        "Heading [[Guide#Install]] and heading+alias [[Guide#Install|Setup]].\n"
        "Block [[Notes#^blk-1]] and same-page [[#Overview]] and [[#^top]].\n"
        "Embed asset ![[diagram.png]] and sized ![[assets/arch.png|400]].\n"
        "Embed page ![[OtherPage#Sec]].\n"
        "Langs [[C]], [[C++]], [[C#]], [[C#|C Sharp]], [[C##Generics]], [[wiki/C#.md#Intro]].\n"
        "Inline code `[[InInline]]` and double ``[[InDoubleInline]]``.\n"
        "```python\n"
        "x = [[InBacktickFence]]\n"
        "![[in_fence.png]]\n"
        "```\n"
        "~~~markdown\n"
        "[[InTildeFence]]\n"
        "~~~\n"
        "After fences [[Final]].\n"
    )

    links = parse_wikilinks(text)
    assert all(isinstance(link, WikiLink) for link in links)

    # Spans must slice the exact original text
    for link in links:
        start, end = link.span
        sliced = text[start:end]
        assert sliced.startswith("![[") if link.is_embed else sliced.startswith("[[")
        assert sliced.endswith("]]")

    summary = [
        (link.target, link.heading, link.block, link.alias, link.is_embed)
        for link in links
    ]
    assert summary == [
        ("Target", None, None, None, False),
        ("Target", None, None, "Alias Text", False),
        ("Guide", "Install", None, None, False),
        ("Guide", "Install", None, "Setup", False),
        ("Notes", None, "blk-1", None, False),
        ("", "Overview", None, None, False),
        ("", None, "top", None, False),
        ("diagram.png", None, None, None, True),
        ("assets/arch.png", None, None, "400", True),
        ("OtherPage", "Sec", None, None, True),
        ("C", None, None, None, False),
        ("C++", None, None, None, False),
        ("C#", None, None, None, False),
        ("C#", None, None, "C Sharp", False),
        ("C#", "Generics", None, None, False),
        ("wiki/C#.md", "Intro", None, None, False),
        ("Final", None, None, None, False),
    ]


def test_code_stripped_across_all_consumers_and_headings_resolve(tmp_path: Path):
    vault = tmp_path / "vault"
    _put(
        vault / "wiki" / "INDEX.md",
        _page_text("INDEX", role="index", body="See [[RAG#Eval]] and [[Vector Store#^b1]] and [[#Local]]."),
    )
    _put(
        vault / "wiki" / "concepts" / "RAG.md",
        _page_text(
            "RAG",
            role="concept",
            body=(
                "Links to [[Vector Store#Index]] and `[[FakeInline]]`.\n"
                "```\n[[FakeBacktick]]\n```\n"
                "~~~\n[[FakeTilde]]\n~~~\n"
            ),
        ),
    )
    _put(
        vault / "wiki" / "entities" / "Vector Store.md",
        _page_text("Vector Store", role="entity", body="Body."),
    )
    _put(
        vault / "wiki" / "entities" / "FakeInline.md",
        _page_text("FakeInline", role="entity", body="Should not be linked from code."),
    )
    _put(
        vault / "wiki" / "entities" / "FakeBacktick.md",
        _page_text("FakeBacktick", role="entity", body="Should not be linked from code."),
    )
    _put(
        vault / "wiki" / "entities" / "FakeTilde.md",
        _page_text("FakeTilde", role="entity", body="Should not be linked from code."),
    )

    pages = ObsidianStore(vault).list_page_records()
    # No BROKEN_LINK, and RAG is NOT orphan because [[RAG#Eval]] points to it
    assert lint_pages(pages, vault_root=vault) == []

    # Neighbors: only Vector Store outbound from RAG; code links excluded
    rag_neighbors = compute_neighbors("wiki/concepts/RAG.md", vault)
    assert rag_neighbors.outbound == [{"path": "wiki/entities/Vector Store.md", "via": "wikilink"}]
    assert rag_neighbors.inbound == [{"path": "wiki/INDEX.md", "via": "wikilink", "count": 1}]

    # Impact: Fake* pages not impacted by RAG
    impacted = find_impacted_pages("wiki/concepts/RAG.md", vault)
    assert "wiki/entities/Vector Store.md" in impacted
    assert "wiki/INDEX.md" in impacted
    assert "wiki/entities/FakeInline.md" not in impacted
    assert "wiki/entities/FakeBacktick.md" not in impacted
    assert "wiki/entities/FakeTilde.md" not in impacted

    # Retrieve: only Vector Store in entities
    bundle = build_retrieval_bundle(vault, "RAG")
    assert bundle.entities == ["wiki/entities/Vector Store.md"]

    # Export: edges ignore code links and resolve #heading
    graph = export_graph(vault)
    rag_edges = [e["target"] for e in graph["edges"] if e["source"] == "page:wiki/concepts/RAG.md"]
    assert rag_edges == ["page:wiki/entities/Vector Store.md"]


def test_asset_embeds_checked_by_relative_path_and_unique_basename(tmp_path: Path, capsys):
    vault = tmp_path / "embed-vault"
    (vault / "raw" / "assets").mkdir(parents=True)
    (vault / "raw" / "assets" / "unique.png").write_bytes(b"png")
    (vault / "assets").mkdir(parents=True)
    (vault / "assets" / "rel.svg").write_bytes(b"svg")
    (vault / "dir1").mkdir(parents=True)
    (vault / "dir2").mkdir(parents=True)
    (vault / "dir1" / "dup.png").write_bytes(b"1")
    (vault / "dir2" / "dup.png").write_bytes(b"2")

    _put(
        vault / "wiki" / "INDEX.md",
        _page_text(
            "INDEX",
            role="index",
            body=(
                "[[Guide]]\n"
                "![[assets/rel.svg]]\n"
                "![[unique.png]]\n"
                "![[dir1/dup.png]]\n"
            ),
        ),
    )
    _put(
        vault / "wiki" / "concepts" / "Guide.md",
        _page_text("Guide", role="concept", body="![[INDEX]]\n"),
    )

    rc = main(["lint", str(vault), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["findings"] == []

    # Missing embed and ambiguous basename embed must report BROKEN_LINK saying missing embed
    _put(
        vault / "wiki" / "concepts" / "Guide.md",
        _page_text(
            "Guide",
            role="concept",
            body="![[missing.png]]\n![[dup.png]]\n",
        ),
    )
    rc = main(["lint", str(vault), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    broken = [f for f in out["findings"] if f["code"] == "BROKEN_LINK"]
    assert len(broken) == 2
    assert all("missing embed" in f["message"].lower() for f in broken)
    assert any("missing.png" in f["message"] for f in broken)
    assert any("dup.png" in f["message"] for f in broken)


def test_r11_probes_path_first_resolution_and_duplicate_title_collisions(tmp_path: Path):
    vault = tmp_path / "r11-vault"
    a, b, c = "wiki/a/overview.md", "wiki/b/overview.md", "wiki/root.md"
    for rel in (a, b):
        _put(vault / rel, _page_text("Overview", role="entity", body="text"))
    _put(vault / c, render_frontmatter(make_concept_meta("Root", summary="root")) + "\n[[wiki/a/overview]]\n")

    pages = ObsidianStore(vault).list_page_records()

    # R11.1: duplicate title detected in collisions, omitted from unambiguous alias index
    collisions = find_alias_collisions(pages)
    assert "overview" in collisions
    assert "overview" not in build_alias_index(pages)

    # Lookup: ambiguous for bare "Overview", unambiguous for explicit path
    amb = lookup_term("Overview", vault)
    assert amb.ambiguous is True
    assert amb.collisions == [a, b]
    exact = lookup_term("wiki/a/overview", vault)
    assert exact.ambiguous is False
    assert exact.canonical is not None and exact.canonical["path"] == a

    # R11.2: neighbors and impact resolve [[wiki/a/overview]] to a, NOT b
    assert compute_neighbors(c, vault).outbound == [{"path": a, "via": "wikilink"}]
    assert compute_neighbors(a, vault).inbound == [{"path": c, "via": "wikilink", "count": 1}]
    assert compute_neighbors(b, vault).inbound == []
    assert a in find_impacted_pages(c, vault)
    assert b not in find_impacted_pages(c, vault)
    assert c in find_impacted_pages(a, vault)
    assert c not in find_impacted_pages(b, vault)

    # R11.3: retrieve and export resolve [[wiki/a/overview]] to a, NOT b
    assert build_retrieval_bundle(vault, "Root").entities == [a]
    graph = export_graph(vault)
    assert {"source": f"page:{c}", "target": f"page:{a}", "relation_type": "wikilink"} in graph["edges"]
    assert {"source": f"page:{c}", "target": f"page:{b}", "relation_type": "wikilink"} not in graph["edges"]
    export_dir = tmp_path / "export"
    export_graph_artifacts(vault, export_dir)
    exported_edges = json.loads((export_dir / "edges.json").read_text(encoding="utf-8"))
    assert {"source": f"page:{c}", "target": f"page:{a}", "relation_type": "wikilink"} in exported_edges
    assert {"source": f"page:{c}", "target": f"page:{b}", "relation_type": "wikilink"} not in exported_edges

    # Store.resolve_alias resolves explicit path cleanly and returns None for ambiguous bare title
    store = ObsidianStore(vault)
    assert store.resolve_alias("Overview") is None
    assert store.resolve_alias("wiki/a/overview") is not None

    # R11.4: adding a 3rd page with alias Overview reports all 3 paths in ALIAS_COLLISION
    _put(
        vault / "wiki" / "third.md",
        render_frontmatter(make_concept_meta("Third", summary="other", aliases=["Overview"])) + "\n",
    )
    alias_findings = [
        f for f in lint_pages(ObsidianStore(vault).list_page_records(), vault_root=vault)
        if f.code == "ALIAS_COLLISION" and "`overview`" in f.message
    ]
    assert len(alias_findings) == 1
    assert alias_findings[0].path == "wiki/a/overview.md,wiki/b/overview.md,wiki/third.md"


def test_cpp_csharp_and_c_are_distinct_with_no_collision(tmp_path: Path):
    assert len({normalize_page_name("C"), normalize_page_name("C++"), normalize_page_name("C#")}) == 3
    assert normalize_page_name("+++") == ""
    assert normalize_page_name("###") == ""

    vault = tmp_path / "langs"
    _put(vault / "wiki" / "INDEX.md", _page_text("INDEX", role="index", body="[[C]], [[C++]], [[C#]]"))
    _put(vault / "wiki" / "concepts" / "C.md", _page_text("C", role="concept", body="Systems language."))
    _put(vault / "wiki" / "concepts" / "C++.md", _page_text("C++", role="concept", body="Extends [[C]]."))
    _put(vault / "wiki" / "concepts" / "C#.md", _page_text("C#", role="concept", body="Managed language."))

    pages = ObsidianStore(vault).list_page_records()
    assert lint_pages(pages, vault_root=vault) == []

    assert lookup_term("C", vault).canonical["path"] == "wiki/concepts/C.md"
    assert lookup_term("C++", vault).canonical["path"] == "wiki/concepts/C++.md"
    assert lookup_term("C#", vault).canonical["path"] == "wiki/concepts/C#.md"

    idx_out = [row["path"] for row in compute_neighbors("wiki/INDEX.md", vault).outbound]
    assert idx_out == ["wiki/concepts/C#.md", "wiki/concepts/C++.md", "wiki/concepts/C.md"]


def test_cjk_suggest_links_and_ascii_word_boundaries():
    pages = [
        PageRecord(
            path="wiki/concepts/LLM.md",
            title="大语言模型",
            body="",
            frontmatter={"aliases": ["大模型"]},
        ),
        PageRecord(
            path="wiki/concepts/RAG.md",
            title="检索增强生成",
            body="",
            frontmatter={"aliases": ["RAG"]},
        ),
        PageRecord(
            path="wiki/concepts/Agent.md",
            title="Agent设计模式",
            body="",
            frontmatter={},
        ),
    ]

    # Finds Chinese alias inside running Chinese text AND ASCII alias inside Chinese text
    body = "我们在项目中使用了大模型和RAG技术，并结合Agent设计模式落地。`大模型`"
    suggestions = suggest_links(body, pages)
    assert [s.target_title for s in suggestions] == ["大语言模型", "检索增强生成", "Agent设计模式"]
    assert [s.anchor_text for s in suggestions] == ["大模型", "RAG", "Agent设计模式"]

    # ASCII word boundary still blocks substring inside English word
    assert suggest_links("This page discusses storage and myAgent设计模式.", pages) == []

    # Code blocks (``` and ~~~) and inline code are excluded from suggestions
    code_only = "```text\n大模型 RAG\n```\n~~~\n大模型\n~~~\n`RAG`\n"
    assert suggest_links(code_only, pages) == []

    # Already-linked page (even via #heading) is not re-suggested
    already = "参考[[大模型#训练]]，本文继续讨论大模型。"
    assert suggest_links(already, pages) == []


def test_s6_explicit_path_resolves_by_exact_path_only_and_beats_extensionless(tmp_path: Path):
    from octopus_kb_compound.links import build_page_link_index

    def _pg(path: str, title: str, body: str = "") -> PageRecord:
        return PageRecord(
            path=path,
            title=title,
            body=body,
            frontmatter={
                "title": title,
                "role": "entity",
                "summary": "summary",
                "type": "entity",
                "layer": "wiki",
                "lang": "en",
            },
        )

    # Explicit path with '/' never falls back to title or separator-stripped path aliases
    for path, title in [("wiki/other.md", "Wiki A B"), ("wiki/ab.md", "Unrelated")]:
        page = _pg(path, title)
        source = _pg("wiki/Source.md", "Source", "[[wiki/a/b]]")
        assert build_page_link_index([page, source]).resolve_target("wiki/a/b") is None
        broken = [f for f in lint_pages([page, source]) if f.code == "BROKEN_LINK"]
        assert len(broken) == 1

    # Explicit path ending in '.md' resolves by exact vault-relative path only
    sub = _pg("wiki/sub/Note.md", "Note")
    assert build_page_link_index([sub]).resolve_target("Note.md") is None
    assert build_page_link_index([sub]).resolve_target("wiki/sub/Note.md") == sub
    assert build_page_link_index([sub]).resolve_target("wiki/sub/Note") == sub

    # Exact filename always beats extensionless form regardless of page order
    a, b = _pg("wiki/a.md", "Alpha"), _pg("wiki/a.md.md", "Beta")
    assert build_page_link_index([a, b]).resolve_target("wiki/a.md") == a
    assert build_page_link_index([b, a]).resolve_target("wiki/a.md") == a
    assert build_page_link_index([a, b]).resolve_target("wiki/a") == a
    assert build_page_link_index([a, b]).resolve_target("wiki/a.md.md") == b

    # lookup_term on missing explicit path never falls through to alias/title normalization
    vault = tmp_path / "explicit-lookup"
    _put(vault / "wiki" / "other.md", _page_text("Wiki A B", role="entity"))
    _put(vault / "wiki" / "ab.md", _page_text("Unrelated", role="entity"))
    res = lookup_term("wiki/a/b", vault)
    assert res.canonical is None and res.ambiguous is False


def test_s8_embeds_checked_with_any_characters_and_fragments_use_original_offsets(tmp_path: Path):
    from octopus_kb_compound.links import parse_wikilinks

    # Embeds with apostrophes or quotes are still checked (never silently ignored)
    for embed_name in ("O'Brien.png", '5" screen.png', "ordinary.png"):
        page = PageRecord(
            path="wiki/Source.md",
            title="Source",
            body=f"![[{embed_name}]]",
            frontmatter={
                "title": "Source",
                "role": "entity",
                "summary": "summary",
                "type": "entity",
                "layer": "wiki",
                "lang": "en",
            },
        )
        broken = [f for f in lint_pages([page], vault_root=tmp_path) if f.code == "BROKEN_LINK"]
        assert len(broken) == 1, embed_name

    # Existing apostrophe asset resolves cleanly
    (tmp_path / "O'Brien.png").write_bytes(b"png")
    page_ok = PageRecord(
        path="wiki/Source.md",
        title="Source",
        body="![[O'Brien.png]]",
        frontmatter={
            "title": "Source",
            "role": "entity",
            "summary": "summary",
            "type": "entity",
            "layer": "wiki",
            "lang": "en",
        },
    )
    assert [f for f in lint_pages([page_ok], vault_root=tmp_path) if f.code == "BROKEN_LINK"] == []

    # Missing page embed with apostrophe also reports BROKEN_LINK
    page_embed = PageRecord(
        path="wiki/Source.md",
        title="Source",
        body="![[O'Brien]]",
        frontmatter={
            "title": "Source",
            "role": "entity",
            "summary": "summary",
            "type": "entity",
            "layer": "wiki",
            "lang": "en",
        },
    )
    assert len([f for f in lint_pages([page_embed], vault_root=tmp_path) if f.code == "BROKEN_LINK"]) == 1

    # Fragment offsets computed on the original string (ß and İ expand under casefold)
    link_sz = parse_wikilinks("[[Straße.md#Intro]]")[0]
    assert link_sz.target == "Straße.md" and link_sz.heading == "Intro" and link_sz.block is None

    link_blk = parse_wikilinks("[[Straße.MD#^blk-1]]")[0]
    assert link_blk.target == "Straße.MD" and link_blk.heading is None and link_blk.block == "blk-1"

    link_tr = parse_wikilinks("[[İstanbul.md#Overview]]")[0]
    assert link_tr.target == "İstanbul.md" and link_tr.heading == "Overview" and link_tr.block is None


def test_nit_suggest_links_prefers_longest_overlapping_match_and_strips_quoted_fences():
    from octopus_kb_compound.links import parse_wikilinks

    def _pg(path: str, title: str) -> PageRecord:
        return PageRecord(
            path=path,
            title=title,
            body="",
            frontmatter={
                "title": title,
                "role": "entity",
                "summary": "summary",
                "type": "entity",
                "layer": "wiki",
                "lang": "en",
            },
        )

    pages = [_pg(f"wiki/{t}.md", t) for t in ("南京", "C", "C++", "C#")]

    # C++ and C# suppress overlapping shorter C match
    cpp_hits = suggest_links("C++", pages)
    assert [h.target_title for h in cpp_hits] == ["C++"]

    cs_hits = suggest_links("C#", pages)
    assert [h.target_title for h in cs_hits] == ["C#"]

    # Non-overlapping C alongside C++ and C# still suggests all three in document order
    mixed_hits = suggest_links("Compare C++ with C and C#.", pages)
    assert [h.target_title for h in mixed_hits] == ["C++", "C", "C#"]

    # Advisory CJK match retains ASCII-edge rule
    cjk_hits = suggest_links("南京市", pages)
    assert [h.target_title for h in cjk_hits] == ["南京"]

    # Tilde and backtick fences inside blockquotes are stripped
    assert parse_wikilinks("> ~~~\n> [[Example]]\n> ~~~\n") == []
    assert parse_wikilinks("> ```python\n> [[Example]]\n> ```\n") == []
    assert parse_wikilinks("> > ~~~\n> > [[Nested]]\n> > ~~~\n") == []
    # Leaving a blockquote closes an unclosed quoted fence
    after = parse_wikilinks("> ~~~\n> [[Inside]]\n\n[[Outside]]\n")
    assert [link.target for link in after] == ["Outside"]


def test_q1_explicit_classification_exact_case_sensitive_and_revision_part_exception(tmp_path: Path):
    """Q1 (inverted test_missing_explicit & test_lookup_explicit_alias + narrow revision part-ID rule)."""
    from octopus_kb_compound.links import build_page_link_index, is_explicit_path_target

    def _pg(path: str, title: str, aliases: list[str] | None = None) -> PageRecord:
        return PageRecord(
            path=path,
            title=title,
            body="",
            frontmatter={
                "title": title,
                "role": "entity",
                "summary": "summary",
                "type": "entity",
                "layer": "wiki",
                "lang": "en",
                "aliases": aliases or [],
            },
        )

    # 1. Classification happens BEFORE stripping any leading './' or '/'
    for raw in ("./Topic", "/Topic", "wiki/strasse.md", "wiki/STRASSE", "Note.md", "./Note.md"):
        assert is_explicit_path_target(raw) is True, raw
    for raw in ("Topic", "C++", "C#", "大模型"):
        assert is_explicit_path_target(raw) is False, raw

    # 2. Inverted test_missing_explicit: no title, alias, double-prefix, or case-fold fallback
    strasse = _pg("wiki/Straße.md", "Topic", aliases=["./Topic", "/Topic", "wiki/strasse.md"])
    idx = build_page_link_index([strasse])
    for missing in (
        "./Topic",
        "/Topic",
        "wiki/strasse.md",
        "wiki/STRASSE",
        "Straße.md",
        "./wiki/strasse.md",
        "././wiki/Straße.md",
        "//wiki/Straße.md",
    ):
        assert idx.resolve_target(missing) is None, missing

    # Exact case-sensitive path with at most one leading './' or '/' resolves cleanly
    for exact in (
        "wiki/Straße.md",
        "wiki/Straße",
        "./wiki/Straße.md",
        "./wiki/Straße",
        "/wiki/Straße.md",
        "/wiki/Straße",
    ):
        assert idx.resolve_target(exact) == strasse, exact

    # Root-level page resolves via single './' or '/' exact path, still case-sensitive
    root_topic = _pg("Topic.md", "Root Topic")
    root_idx = build_page_link_index([root_topic, strasse])
    for exact in ("./Topic", "/Topic", "./Topic.md", "/Topic.md", "Topic.md"):
        assert root_idx.resolve_target(exact) == root_topic, exact
    for wrong_case in ("./topic", "/topic", "topic.md", "././Topic"):
        assert root_idx.resolve_target(wrong_case) is None, wrong_case

    # 3. Inverted test_lookup_explicit_alias: lookup shares the exact same explicit resolver
    vault = tmp_path / "explicit-lookup"
    _put(
        vault / "wiki" / "Other.md",
        _page_text("Other", role="entity", aliases=["wiki/Missing.md", "./Topic", "manuals/guide.docx:0:intro"]),
    )
    _put(
        vault / "wiki" / "SlashTitle.md",
        _page_text("manuals/guide.docx:0:body", role="entity"),
    )
    _put(
        vault / "wiki" / "Straße.md",
        _page_text("Topic", role="entity"),
    )
    for target in (
        "wiki/Missing.md",
        "./Topic",
        "/Topic",
        "wiki/strasse.md",
        "wiki/STRASSE",
        "manuals/guide.docx:0:intro",
        "manuals/guide.docx:0:body",
    ):
        res = lookup_term(target, vault)
        assert res.canonical is None and res.ambiguous is False, (target, res)
    exact_lookup = lookup_term("./wiki/Straße", vault)
    assert exact_lookup.canonical is not None and exact_lookup.canonical["path"] == "wiki/Straße.md"

    # 4. Narrow revision part-ID exception: applies ONLY to .octopus-kb/revisions/<rev>/<part>.md titles
    rev_page = PageRecord(
        path=".octopus-kb/revisions/rev_abc/0000.md",
        title="manuals/pin.docx:0:pinned alpha",
        body="pinned alpha",
        frontmatter={
            "title": "manuals/pin.docx:0:pinned alpha",
            "role": "raw_source",
            "layer": "source",
            "type": "raw_source",
            "lang": "en",
            "summary": "manuals/pin.docx:0:pinned alpha",
            "aliases": ["wiki/RevAlias.md", "manuals/alias:0:nope"],
        },
    )
    rev_idx = build_page_link_index([rev_page, strasse])
    assert rev_idx.resolve_target("manuals/pin.docx:0:pinned alpha") == rev_page
    # Prefixed, .md-suffixed, case-mismatched, or alias targets never trigger the revision exception
    for blocked in (
        "./manuals/pin.docx:0:pinned alpha",
        "/manuals/pin.docx:0:pinned alpha",
        "manuals/PIN.docx:0:pinned alpha",
        "wiki/RevAlias.md",
        "manuals/alias:0:nope",
    ):
        assert rev_idx.resolve_target(blocked) is None, blocked

    # Ambiguous revision part IDs across two active revisions resolve to None in index and ambiguous in lookup
    rev_page_2 = PageRecord(
        path=".octopus-kb/revisions/rev_def/0000.md",
        title="manuals/pin.docx:0:pinned alpha",
        body="duplicate",
        frontmatter=dict(rev_page.frontmatter),
    )
    dup_idx = build_page_link_index([rev_page, rev_page_2])
    assert dup_idx.resolve_target("manuals/pin.docx:0:pinned alpha") is None
    assert [p.path for p in dup_idx.resolve_explicit_matches("manuals/pin.docx:0:pinned alpha")] == [
        ".octopus-kb/revisions/rev_abc/0000.md",
        ".octopus-kb/revisions/rev_def/0000.md",
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("C++ C++", ["C++"]),
        ("C# C#", ["C#"]),
        ("[[C++]] C++", []),
        ("[[C#]] C# and C++ C++", ["C++"]),
        ("[[C++]] C++ and plain C", ["C"]),
    ],
)
def test_nit_inverted_repeat_and_existing_link_overlap_suppression(body: str, expected: list[str]):
    """Inverted test_repeat: suggest_links suppresses ALL overlapping occurrences before deduplicating pages."""
    pages = [
        PageRecord(
            path=f"wiki/{name}.md",
            title=name,
            body="",
            frontmatter={
                "title": name,
                "role": "entity",
                "summary": "summary",
                "type": "entity",
                "layer": "wiki",
                "lang": "en",
            },
        )
        for name in ("C", "C#", "C++")
    ]
    hits = [h.target_title for h in suggest_links(body, pages)]
    assert hits == expected

    # Self-page mention of C++ also suppresses overlapping shorter C
    self_hits = [h.target_title for h in suggest_links("C++ extends systems code.", pages, current_path="wiki/C++.md")]
    assert self_hits == []
