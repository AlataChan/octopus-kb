"""RED-first regression tests for v0.7 batch 3 S3 items 4 & 5 (T6 F3 wrapped base64, F4 re.ASCII)."""

from __future__ import annotations

import base64
import time
from pathlib import Path

import pytest

from octopus_kb_compound.ingest import _extract_docx_images

# Real 68-byte 1x1 PNG (base64 length = 92 chars: 76-char first line = 57 bytes + 16-char tail = 11 bytes).
_PNG_68_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_PNG_68_BYTES = base64.b64decode(_PNG_68_B64)
assert len(_PNG_68_BYTES) == 68
assert len(_PNG_68_B64) == 92
# 69-byte payload (3-byte aligned, NO '=' padding) so U+212A/U+0130 directly abut [A-Za-z0-9+/]+.
_PNG_69_BYTES = _PNG_68_BYTES + b"\x00"
_PNG_69_B64 = base64.b64encode(_PNG_69_BYTES).decode("ascii")
assert not _PNG_69_B64.endswith("=")


def _run_extract(tmp_path: Path, body: str) -> tuple[str, dict[str, bytes], int, int, list[str]]:
    vault = tmp_path / "vault"
    page_path = vault / "raw" / "doc.md"
    page_path.parent.mkdir(parents=True, exist_ok=True)
    return _extract_docx_images(
        body,
        vault_root=vault,
        page_path=page_path,
        doc_slug="doc",
        max_image_bytes=20 * 1024 * 1024,
        max_total_image_bytes=200 * 1024 * 1024,
    )


@pytest.mark.parametrize(
    ("case_id", "body", "expected"),
    [
        (
            "lf_two_lines_57_of_68",
            f"before ![alt text](data:image/png;base64,{_PNG_68_B64[:76]}\n{_PNG_68_B64[76:]}) after",
            "before ![alt text](#image-unavailable) after",
        ),
        (
            "crlf_two_lines",
            f"before ![alt text](data:image/png;base64,{_PNG_68_B64[:76]}\r\n{_PNG_68_B64[76:]}) after",
            "before ![alt text](#image-unavailable) after",
        ),
        (
            "short_final_fragment_ZGVm",
            f"pre ![short](data:image/png;base64,{_PNG_68_B64[:76]}\nZGVm) post",
            "pre ![short](#image-unavailable) post",
        ),
        (
            "three_or_more_lines",
            (
                f"top\n![multi](data:image/png;base64,{_PNG_68_B64[:32]}\n"
                f"{_PNG_68_B64[32:64]}\n{_PNG_68_B64[64:84]}\n{_PNG_68_B64[84:]})\nbottom"
            ),
            "top\n![multi](#image-unavailable)\nbottom",
        ),
        (
            "wrapped_with_same_line_double_quoted_title",
            f'x ![fig](data:image/png;base64,{_PNG_68_B64[:76]}\n{_PNG_68_B64[76:]} "Fig 1) caption") y',
            'x ![fig](#image-unavailable "Fig 1) caption") y',
        ),
        (
            "wrapped_with_next_line_single_quoted_title",
            f"x ![fig](data:image/png;base64,{_PNG_68_B64[:76]}\n{_PNG_68_B64[76:]}\n'Fig 2') y",
            "x ![fig](#image-unavailable\n'Fig 2') y",
        ),
    ],
)
def test_f3_wrapped_base64_destinations_are_dropped_once_preserving_context(
    tmp_path: Path, case_id: str, body: str, expected: str
) -> None:
    rewritten, assets, dropped, unsupported, warns = _run_extract(tmp_path, body)
    assert rewritten == expected, case_id
    assert assets == {}, case_id
    assert dropped == 1, case_id
    assert unsupported == 0, case_id
    assert len(warns) == 1, (case_id, warns)


@pytest.mark.parametrize(
    ("case_id", "body", "suffix"),
    [
        (
            "newline_then_close_paren_lf",
            f"lead ![ok](data:image/png;base64,{_PNG_68_B64}\n) tail",
            "\n) tail",
        ),
        (
            "newline_then_close_paren_crlf",
            f"lead ![ok](data:image/png;base64,{_PNG_68_B64}\r\n) tail",
            "\r\n) tail",
        ),
        (
            "newline_then_double_quoted_title",
            f'lead ![ok](data:image/png;base64,{_PNG_68_B64}\n"Valid Title") tail',
            '\n"Valid Title") tail',
        ),
        (
            "newline_then_single_quoted_title_crlf",
            f"lead ![ok](data:image/png;base64,{_PNG_68_B64}\r\n  'Valid Title') tail",
            "\r\n  'Valid Title') tail",
        ),
    ],
)
def test_f3_complete_payload_with_newline_before_close_or_title_is_saved(
    tmp_path: Path, case_id: str, body: str, suffix: str
) -> None:
    rewritten, assets, dropped, unsupported, warns = _run_extract(tmp_path, body)
    assert len(assets) == 1, case_id
    saved_bytes = next(iter(assets.values()))
    assert saved_bytes == _PNG_68_BYTES, case_id
    assert dropped == 0, case_id
    assert unsupported == 0, case_id
    assert warns == [], case_id
    filename = next(iter(assets))
    assert rewritten == f"lead ![ok](assets/doc/{filename}{suffix}", case_id


def test_f3_bare_uri_in_prose_and_code_blocks_keep_existing_behaviour(tmp_path: Path) -> None:
    # 1. Bare URI in prose keeps standalone-scan behavior (line 1 decoded, line 2 left untouched).
    bare_body = f"Prose data:image/png;base64,{_PNG_68_B64}\nZGVm trailing"
    rewritten, assets, dropped, _, warns = _run_extract(tmp_path, bare_body)
    assert len(assets) == 1
    assert next(iter(assets.values())) == _PNG_68_BYTES
    assert dropped == 0
    assert warns == []
    filename = next(iter(assets))
    assert rewritten == f"Prose assets/doc/{filename}\nZGVm trailing"

    # 2. Wrapped URIs inside fenced and inline code stay byte-identical.
    code_body = (
        f"```markdown\n![fenced](data:image/png;base64,{_PNG_68_B64[:76]}\n{_PNG_68_B64[76:]})\n```\n"
        f"Inline `![inline](data:image/png;base64,{_PNG_68_B64[:76]}\n{_PNG_68_B64[76:]})` end."
    )
    rewritten2, assets2, dropped2, _, warns2 = _run_extract(tmp_path, code_body)
    assert rewritten2 == code_body
    assert assets2 == {}
    assert dropped2 == 0
    assert warns2 == []


@pytest.mark.parametrize("marker", ["\u212a", "\u0130"])
def test_f4_unicode_casefold_chars_after_uri_stay_byte_identical(
    tmp_path: Path, marker: str
) -> None:
    # U+212A (Kelvin sign) and U+0130 (Latin capital I with dot above) directly after a non-padded URI.
    body = f"Before data:image/png;base64,{_PNG_69_B64}{marker}tail after"
    rewritten, assets, dropped, _, warns = _run_extract(tmp_path, body)
    assert len(assets) == 1
    assert next(iter(assets.values())) == _PNG_69_BYTES
    assert dropped == 0
    assert warns == []
    filename = next(iter(assets))
    assert rewritten == f"Before assets/doc/{filename}{marker}tail after"


def test_f3_linear_scaling_on_many_wrapped_images_and_long_malformed_destination(
    tmp_path: Path,
) -> None:
    # 1. Many wrapped images in one page at two sizes (n and 2n).
    one_wrapped = f"![w](data:image/png;base64,{_PNG_68_B64[:76]}\n{_PNG_68_B64[76:]})\n"
    n_small, n_large = 500, 1000
    t0 = time.perf_counter()
    rewritten_s, assets_s, dropped_s, _, _ = _run_extract(tmp_path, one_wrapped * n_small)
    dt_small = time.perf_counter() - t0
    assert assets_s == {} and dropped_s == n_small and rewritten_s.count("#image-unavailable") == n_small

    t0 = time.perf_counter()
    rewritten_l, assets_l, dropped_l, _, _ = _run_extract(tmp_path, one_wrapped * n_large)
    dt_large = time.perf_counter() - t0
    assert assets_l == {} and dropped_l == n_large and rewritten_l.count("#image-unavailable") == n_large
    assert dt_large < 0.5, f"many wrapped images too slow: {dt_large:.4f}s"
    assert dt_large < max(dt_small, 0.005) * 4.0, (
        f"non-linear growth on wrapped images: n={n_small} {dt_small:.4f}s, n={n_large} {dt_large:.4f}s"
    )

    # 2. Long malformed wrapped-looking destination (unclosed lines) at two sizes (m and 2m).
    m_small, m_large = 1000, 2000
    mal_small = "![bad](data:image/png;base64," + ("AAAA\n" * m_small) + "not_closed"
    mal_large = "![bad](data:image/png;base64," + ("AAAA\n" * m_large) + "not_closed"

    t0 = time.perf_counter()
    _run_extract(tmp_path, mal_small)
    dm_small = time.perf_counter() - t0

    t0 = time.perf_counter()
    _run_extract(tmp_path, mal_large)
    dm_large = time.perf_counter() - t0
    assert dm_large < 0.5, f"long malformed destination too slow: {dm_large:.4f}s"
    assert dm_large < max(dm_small, 0.005) * 4.0, (
        f"non-linear growth on malformed destination: m={m_small} {dm_small:.4f}s, m={m_large} {dm_large:.4f}s"
    )
