"""RED-first regression tests for v0.7 batch 3 fix round 1: H4 (wrapped captions), H8 & catalog follow-ups."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from octopus_kb_compound import catalog as cat, frontmatter, propose as p
from tests.test_v07_b3_s1_t1_proposals import (
    _allow_default_endpoint,
    _install_transport,
    _ops_only_append,
    _vault,
    _wrap_chat,
)
from tests.test_v07_b3_s3_f3_f4 import _PNG_68_B64, _PNG_68_BYTES, _run_extract


# --- H4: Wrapped base64 images with multi-line quoted or parenthesized captions ---


@pytest.mark.parametrize(
    ("case_id", "title"),
    [
        ("parenthesized_same_line", " (Caption)"),
        ("parenthesized_next_line", "\n(Caption)"),
        ("double_quoted_multiline_same_line", ' "Title\ncontinued"'),
        ("single_quoted_multiline_same_line", " 'Title\ncontinued'"),
        ("double_quoted_multiline_next_line", '\n"Title\ncontinued"'),
        ("single_quoted_multiline_next_line", "\n'Title\ncontinued'"),
    ],
)
def test_h4_wrapped_base64_with_multiline_or_parenthesized_caption_is_dropped_preserving_caption(
    tmp_path: Path, case_id: str, title: str
) -> None:
    body = f"lead ![my alt](data:image/png;base64,{_PNG_68_B64[:76]}\n{_PNG_68_B64[76:]}{title}) tail"
    rewritten, assets, dropped, unsupported, warns = _run_extract(tmp_path, body)
    assert rewritten == f"lead ![my alt](#image-unavailable{title}) tail", case_id
    assert assets == {}, case_id
    assert dropped == 1, case_id
    assert unsupported == 0, case_id
    assert len(warns) == 1, (case_id, warns)


def test_h4_complete_payloads_and_bare_prose_keep_existing_behaviour(tmp_path: Path) -> None:
    # Complete payload followed by newline + ')' or newline + title still saves full 68 bytes.
    for suffix in ("\n)", '\n"Title"', "\n'Title'", "\n(Caption)"):
        body = f"![ok](data:image/png;base64,{_PNG_68_B64}{suffix})"
        rewritten, assets, dropped, _, warns = _run_extract(tmp_path, body)
        assert list(map(len, assets.values())) == [len(_PNG_68_BYTES)]
        assert dropped == 0
        assert warns == []
        fname = next(iter(assets))
        assert rewritten == f"![ok](assets/doc/{fname}{suffix})"

    # Bare prose URI keeps standalone-scan behavior.
    bare = f"Prose data:image/png;base64,{_PNG_68_B64}\nZGVm"
    rew_bare, assets_bare, dropped_bare, _, _ = _run_extract(tmp_path, bare)
    assert len(assets_bare) == 1 and dropped_bare == 0 and rew_bare.endswith("\nZGVm")


# --- H8: Catalog metadata follows duplicate-key rule & never falls back to body ---


def test_h8_catalog_rejects_duplicate_and_invalid_metadata_without_body_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    dup_text = (
        "---\n"
        "title: Duplicate Title\n"
        "role: concept\n"
        "summary: First summary\n"
        "summary: Last value from rejected metadata\n"
        "---\n"
        "Secret body prose that must never appear.\n"
    )
    (vault / "wiki" / "dup.md").write_text(dup_text, encoding="utf-8")
    assert frontmatter.parse_document(dup_text)[0] == {}

    nested_dup = (
        "---\n"
        "title: Nested Dup\n"
        "extra:\n"
        "  a: 1\n"
        "  a: 2\n"
        "summary: Should be ignored too\n"
        "---\n"
        "Nested body prose.\n"
    )
    (vault / "wiki" / "nested.md").write_text(nested_dup, encoding="utf-8")

    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
    p.propose_from_raw(raw, vault)
    sent_msg = calls[0]["messages"][0]["content"]

    assert "Last value from rejected metadata" not in sent_msg
    assert "First summary" not in sent_msg
    assert "Duplicate Title" not in sent_msg
    assert "Secret body prose" not in sent_msg
    assert "Should be ignored too" not in sent_msg
    assert "Nested Dup" not in sent_msg
    assert "Nested body prose" not in sent_msg


# --- Catalog small follow-up 1: incremental byte delimiter scan & decode once ---


def test_catalog_incremental_delimiter_scan_handles_chunk_boundary_splits_and_1mib_unclosed(
    tmp_path: Path,
) -> None:
    # 1. Closing delimiter split across every byte offset around the 8 KiB chunk boundary.
    chunk = cat._FRONTMATTER_CHUNK_BYTES
    for pad_len in range(chunk - 24, chunk + 16):
        comment = "#" + ("a" * pad_len)
        for nl_label, nl in (("lf", "\n"), ("crlf", "\r\n")):
            path = tmp_path / f"split_{pad_len}_{nl_label}.md"
            content = f"---{nl}{comment}{nl}title: Boundary OK{nl}---{nl}Body text.{nl}".encode("utf-8")
            path.write_bytes(content)
            fm = cat._read_frontmatter_only(path)
            assert fm == {"title": "Boundary OK"}, (pad_len, nl, fm)

    # Also test closing '---' right at EOF with no trailing newline, split across chunk boundary.
    eof_path = tmp_path / "eof_split.md"
    eof_prefix = b"---\ntitle: EOF Split\n#" + (b"z" * (chunk - 24)) + b"\n---"
    eof_path.write_bytes(eof_prefix)
    assert cat._read_frontmatter_only(eof_path) == {"title": "EOF Split"}

    # 2. 1 MiB file with unclosed delimiter scans linearly (no O(N^2) rescan) and returns {}.
    big_half = tmp_path / "unclosed_512k.md"
    big_one = tmp_path / "unclosed_1m.md"
    big_half.write_bytes(b"---\n" + b"x" * (512 * 1024 - 4))
    big_one.write_bytes(b"---\n" + b"x" * (1024 * 1024 - 4))

    t0 = time.perf_counter()
    assert cat._read_frontmatter_only(big_half) == {}
    dt_half = time.perf_counter() - t0

    t0 = time.perf_counter()
    assert cat._read_frontmatter_only(big_one) == {}
    dt_one = time.perf_counter() - t0

    assert dt_one < 0.05, f"1 MiB unclosed scan too slow: {dt_one:.5f}s"
    assert dt_one < max(dt_half, 0.002) * 4.0, f"non-linear: 512k={dt_half:.5f}s 1m={dt_one:.5f}s"
    # Verify legacy quadratic _extract_frontmatter_text rescan loop is gone.
    assert not hasattr(cat, "_extract_frontmatter_text")


# --- Catalog small follow-up 2: compare opened file identity with listed entry ---


def test_catalog_parent_directory_swap_caught_by_opened_identity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    (vault / "private").mkdir()
    (vault / ".octopus-kb.yml").write_text('exclude_globs: ["private/*"]\n', encoding="utf-8")
    folder = vault / "wiki" / "public"
    folder.mkdir()
    (folder / "note.md").write_text("---\ntitle: public\n---\n", encoding="utf-8")
    (vault / "private" / "note.md").write_text(
        "---\ntitle: excluded synthetic name\n---\n", encoding="utf-8"
    )

    saved = cat._read_frontmatter_only

    def _swap_parent(path: Path, *args, **kwargs):
        if path == folder / "note.md":
            folder.rename(vault / "old")
            folder.symlink_to(vault / "private", target_is_directory=True)
        return saved(path, *args, **kwargs)

    monkeypatch.setattr(cat, "_read_frontmatter_only", _swap_parent)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
    p.propose_from_raw(raw, vault)
    assert "excluded synthetic name" not in calls[0]["messages"][0]["content"]
