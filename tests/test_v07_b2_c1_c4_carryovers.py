"""v0.7 batch 2 (C1-C4): batch 1 review carry-overs (findings 2-5)."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path
from time import perf_counter

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import cli, txn
from octopus_kb_compound.links import suggest_links
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.lookup import lookup_term
from octopus_kb_compound.models import PageRecord
from octopus_kb_compound.neighbors import compute_neighbors
from octopus_kb_compound.vault import scan_markdown_files
from tests.test_v07_t2_links import _page_text
from tests.test_v07_t4_recovery_carryovers import _seed_legacy_pending_a1


def _pg(path: str, title: str, aliases: list[str] | None = None) -> PageRecord:
    return PageRecord(
        path=path,
        title=title,
        body="",
        frontmatter={"title": title, "aliases": aliases or []},
    )


# --- C1: O(n log n) or better suggest_links overlap suppression (scaling check, not fixed wall-clock) ---


def _subquadratic_ratio(
    t_small: float,
    t_large: float,
    *,
    min_denominator: float = 1e-4,
) -> float:
    return t_large / max(t_small, min_denominator)


def test_c1_suggest_links_repeated_mentions_scale_subquadratic_and_no_spurious_submatch():
    pages = [_pg(f"wiki/{name}.md", name) for name in ("C", "C#", "C++")]

    # Exact submatch suppression check on 8000 repeated mentions (also warms regex caches).
    hits = suggest_links("C++ " * 8000, pages)
    assert [h.target_title for h in hits] == ["C++"]

    # Machine-speed-independent scaling check across a 4x input jump (4000 -> 16000 mentions):
    # - Linear O(n):        4.00x
    # - O(n log n):         4 * log2(16000) / log2(4000) ~= 4.67x (~4.62x on 2n candidates)
    # - Quadratic O(n^2):  16.00x
    # A cap of 8.0x leaves wide headroom above O(n log n) for noisy CI runners while cleanly
    # rejecting any regression back to O(n^2) overlap suppression.
    n_small, n_large = 4000, 16000
    max_ratio = 8.0
    nlogn_ratio = (n_large * math.log2(n_large)) / (n_small * math.log2(n_small))
    quadratic_ratio = (n_large / n_small) ** 2
    assert nlogn_ratio < max_ratio < quadratic_ratio
    assert _subquadratic_ratio(0.01, 0.01 * nlogn_ratio) < max_ratio
    assert _subquadratic_ratio(0.01, 0.01 * quadratic_ratio) > max_ratio

    body_small = "C++ " * n_small
    body_large = "C++ " * n_large
    small_times: list[float] = []
    large_times: list[float] = []
    for _ in range(5):
        t0 = perf_counter()
        hits_small = suggest_links(body_small, pages)
        small_times.append(perf_counter() - t0)
        assert [h.target_title for h in hits_small] == ["C++"]

        t0 = perf_counter()
        hits_large = suggest_links(body_large, pages)
        large_times.append(perf_counter() - t0)
        assert [h.target_title for h in hits_large] == ["C++"]

    t_small = min(small_times)
    t_large = min(large_times)
    ratio = _subquadratic_ratio(t_small, t_large)

    assert ratio < max_ratio, (
        f"suggest_links scaling regressed: t({n_small})={t_small:.4f}s, "
        f"t({n_large})={t_large:.4f}s, ratio={ratio:.2f}x (expected < {max_ratio:.1f}x)"
    )
    assert t_large < 2.0, (
        f"suggest_links({n_large}) took {t_large:.4f}s (sanity ceiling < 2.0s)"
    )


def test_c1_overlap_suppression_matches_naive_longest_first_on_random_overlapping_tokens():
    rng = random.Random(20261217)
    vocab = ["a", "ab", "bc", "abc", "bcd", "abcd", "c", "c+", "c++", "c#"]
    pages = [_pg(f"wiki/{idx}-{tok}.md", tok) for idx, tok in enumerate(vocab)]

    for _ in range(25):
        body = " ".join(rng.choices(vocab, k=60))
        hits = suggest_links(body, pages, max_suggestions=20)
        # Re-run naive O(n^2) reference on the exact same candidate structure
        import re
        from octopus_kb_compound.links import (
            _is_ascii_word,
            _page_aliases,
            build_page_link_index,
            normalize_page_name,
        )

        page_index = build_page_link_index(pages)
        searchable = body.casefold()
        candidates = []
        for page_idx, page in enumerate(pages):
            for alias_idx, alias in enumerate(_page_aliases(page)):
                alias_cf = alias.casefold()
                if not alias_cf or not normalize_page_name(alias):
                    continue
                resolved = page_index.resolve_target(alias)
                if resolved is None or resolved.path != page.path:
                    continue
                prefix = r"(?<![A-Za-z0-9_])" if _is_ascii_word(alias_cf[0]) else ""
                suffix = r"(?![A-Za-z0-9_])" if _is_ascii_word(alias_cf[-1]) else ""
                for m in re.finditer(f"{prefix}{re.escape(alias_cf)}{suffix}", searchable):
                    candidates.append((m.start(), m.end(), page_idx, alias_idx, page, alias))
        candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2], item[3]))
        occupied: list[tuple[int, int]] = []
        surviving = []
        for start, end, _pi, _ai, page, alias in candidates:
            if any(start < oe and end > os for os, oe in occupied):
                continue
            occupied.append((start, end))
            surviving.append((start, page, alias))
        surviving.sort(key=lambda item: item[0])
        seen: set[str] = set()
        expected = []
        for _start, page, alias in surviving:
            if page.path in seen:
                continue
            seen.add(page.path)
            expected.append((page.title, alias))
            if len(expected) >= 20:
                break

        assert [(h.target_title, h.anchor_text) for h in hits] == expected


# --- C2: lint prose/apostrophe heuristic applies only to non-explicit targets ---


@pytest.mark.parametrize("name", ["O'Brien", "Case", "Résumé"])
@pytest.mark.parametrize("prefix", ["", "./", "/"])
@pytest.mark.parametrize("wrong_case", [True, False])
def test_c2_inverted_case_observation_explicit_apostrophe_paths_linted(
    tmp_path: Path, name: str, prefix: str, wrong_case: bool
):
    vault = tmp_path
    (vault / "wiki").mkdir()
    rel = f"wiki/{name}.md"
    (vault / rel).write_text(_page_text("Topic"), encoding="utf-8")

    target = prefix + (rel.lower() if wrong_case else rel)
    (vault / "wiki" / "Root.md").write_text(
        _page_text("Root", body=f"[[{target}]]"),
        encoding="utf-8",
    )

    pages = scan_markdown_files(vault)
    broken = [f for f in lint_pages(pages, vault_root=vault) if f.code == "BROKEN_LINK"]
    lookup = lookup_term(target, vault).canonical
    outbound = [n["path"] for n in compute_neighbors("wiki/Root.md", vault).outbound]

    assert bool(lookup) == (not wrong_case)
    assert (rel in outbound) == (not wrong_case)
    # Inverted: wrong-case explicit targets report BROKEN_LINK even when they contain an apostrophe
    assert bool(broken) == wrong_case


def test_c2_non_explicit_prose_and_folderish_pseudo_links_still_ignored(tmp_path: Path):
    pages = [
        PageRecord(
            path="wiki/Note.md",
            title="Note",
            body="Prose [[don't]] and [[\"quoted\"]] and [[output/reports/]] and [[a, b]].\n",
            frontmatter={
                "title": "Note",
                "type": "note",
                "lang": "en",
                "role": "note",
                "layer": "wiki",
                "summary": "Note.",
            },
        )
    ]
    broken = [f for f in lint_pages(pages, vault_root=tmp_path) if f.code == "BROKEN_LINK"]
    assert broken == []


# --- C3: torn apply-log at recovery boundary appends (see docs/recovery.md) ---


@pytest.mark.parametrize("legacy", [True, False])
def test_c3_inverted_torn_hint_observation_includes_recovery_guide(
    tmp_path: Path, capsys, legacy: bool
):
    vault, k, audit_path, _before, _after = _seed_legacy_pending_a1(tmp_path / f"leg-{legacy}")
    if not legacy:
        (k / "txn" / "p1").rename(k / "txn" / "p1.a1")
        data = json.loads(audit_path.read_text(encoding="utf-8"))
        data["staging_path"] = ".octopus-kb/txn/p1.a1"
        audit_path.write_text(json.dumps(data), encoding="utf-8")

    (k / "apply-log.jsonl").write_bytes(b"{")

    with pytest.raises(a.ValidateRuntimeError) as exc_info:
        a.recover_proposal("p1", vault)
    msg = str(exc_info.value)
    assert msg.startswith("apply_log_torn")
    assert " (see docs/recovery.md)" in msg

    rc = cli.main(["recover", "--vault", str(vault), "--", "p1"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "apply_log_torn (see docs/recovery.md)" in err


# --- C4: test-only _apply_log_has_record helper removed ---


def test_c4_test_only_apply_log_has_record_removed():
    assert not hasattr(txn, "_apply_log_has_record")
