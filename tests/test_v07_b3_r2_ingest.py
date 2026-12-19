"""RED-first regression tests for v0.7 batch 3 fix round 2: R7 wrapped images with hard breaks."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_v07_b3_s3_f3_f4 import _PNG_68_B64, _run_extract


@pytest.mark.parametrize(
    "sep,tail",
    [
        ("  \n", ")"),
        ("\t\n", ")"),
        ("  \r\n", ")"),
        ("  \n", ' "Title")'),
        (" \t\n", " 'Title\nline')"),
        ("  \n", " (Caption))"),
    ],
)
def test_r7_wrapped_base64_with_hard_break_is_dropped_once_and_preserves_tail(
    tmp_path: Path, sep: str, tail: str
) -> None:
    s = _PNG_68_B64
    body = f"Before ![alt](data:image/png;base64,{s[:76]}{sep}{s[76:]}{tail} After"
    rewritten, assets, dropped, unsupported, warnings = _run_extract(tmp_path, body)
    assert assets == {}
    assert dropped == 1
    assert unsupported == 0
    assert len(warnings) == 1
    assert rewritten == f"Before ![alt](#image-unavailable{tail} After"


def test_r7_multiline_hard_breaks_dropped_once(tmp_path: Path) -> None:
    s = _PNG_68_B64
    body = f"![pic](data:image/png;base64,{s[:32]}  \n{s[32:64]}\t\r\n{s[64:]})"
    rewritten, assets, dropped, unsupported, warnings = _run_extract(tmp_path, body)
    assert assets == {}
    assert dropped == 1
    assert unsupported == 0
    assert len(warnings) == 1
    assert rewritten == "![pic](#image-unavailable)"


@pytest.mark.parametrize(
    "tail",
    [
        "  \n)",
        '  \n"Title")',
        "  \n'Multi\nline')",
        "\t\r\n(Caption))",
    ],
)
def test_r7_complete_payload_followed_by_hard_break_and_title_or_close_still_saved(
    tmp_path: Path, tail: str
) -> None:
    body = f"![a](data:image/png;base64,{_PNG_68_B64}{tail}"
    rewritten, assets, dropped, unsupported, _warnings = _run_extract(tmp_path, body)
    assert list(map(len, assets.values())) == [68]
    assert dropped == 0
    assert unsupported == 0
    assert rewritten.endswith(tail)


def test_r7_bare_prose_and_code_unchanged(tmp_path: Path) -> None:
    s = _PNG_68_B64
    bare = f"data:image/png;base64,{s[:76]}  \n{s[76:]}"
    rewritten_bare, assets_bare, dropped_bare, _, _ = _run_extract(tmp_path, bare)
    assert list(map(len, assets_bare.values())) == [57]
    assert dropped_bare == 0
    assert rewritten_bare.endswith(f"  \n{s[76:]}")

    code = f"`![a](data:image/png;base64,{s[:76]}  \n{s[76:]})`"
    rewritten_code, assets_code, dropped_code, _, _ = _run_extract(tmp_path, code)
    assert assets_code == {}
    assert dropped_code == 0
    assert rewritten_code == code
