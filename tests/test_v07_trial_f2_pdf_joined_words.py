"""Trial F2 RED-first tests: PDF joined-word detection and pdfminer plain-text fallback."""

from __future__ import annotations

import builtins
import hashlib
from pathlib import Path
import sys
import types

import pytest

from octopus_kb_compound import cli, ingest
from octopus_kb_compound.frontmatter import parse_document


def _seed_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw").mkdir(parents=True)
    return vault


def _install_fake_markitdown(monkeypatch: pytest.MonkeyPatch, text: str) -> list[bytes]:
    seen: list[bytes] = []
    fake_mod = types.ModuleType("markitdown")

    class FakeStreamInfo:
        def __init__(self, *, extension=None, filename=None, **_kw):
            self.extension = extension
            self.filename = filename

    class FakeMarkItDown:
        def convert_stream(self, stream, *, stream_info=None, **kwargs):
            seen.append(stream.read())
            return types.SimpleNamespace(text_content=text)

    fake_mod.MarkItDown = FakeMarkItDown
    fake_mod.StreamInfo = FakeStreamInfo
    monkeypatch.setitem(sys.modules, "markitdown", fake_mod)
    return seen


def _install_fake_pdfminer(monkeypatch: pytest.MonkeyPatch, fn) -> list[bytes]:
    calls: list[bytes] = []
    pkg = types.ModuleType("pdfminer")
    high_level = types.ModuleType("pdfminer.high_level")

    def extract_text(stream, *args, **kwargs):
        data = stream.read() if hasattr(stream, "read") else b""
        calls.append(data)
        return fn(data)

    high_level.extract_text = extract_text
    pkg.high_level = high_level
    monkeypatch.setitem(sys.modules, "pdfminer", pkg)
    monkeypatch.setitem(sys.modules, "pdfminer.high_level", high_level)
    return calls


def _joined_runs(count: int, length: int = 26) -> str:
    return " ".join(f"{'a' * (length - 2)}xy" for _ in range(count))


def test_f2_joined_pdf_switches_to_pdfminer_when_runs_drop_to_at_most_quarter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    vault = _seed_vault(tmp_path)
    pdf_path = tmp_path / "joined.pdf"
    pdf_bytes = b"%PDF-1.4 synthetic joined pdf\n"
    pdf_path.write_bytes(pdf_bytes)

    # 12 runs of 26+ Latin letters -> quarter threshold is 3 runs. Text retention exceeds 80%.
    markitdown_text = "# Joined Paper\n\n" + _joined_runs(12, length=30) + "\n"
    pdfminer_text = (
        "Clean Paper\n\nNormal spaced words "
        + _spaced_words_exact_non_ws(280)
        + " with only "
        + _joined_runs(3, length=26)
        + " left.\n"
    )
    _install_fake_markitdown(monkeypatch, markitdown_text)
    pdfminer_calls = _install_fake_pdfminer(monkeypatch, lambda _data: pdfminer_text)

    rc = cli.main(["ingest-file", str(pdf_path), "--vault", str(vault)])
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    assert len(pdfminer_calls) == 1
    assert pdfminer_calls[0] == pdf_bytes
    assert "images_dropped: unknown" in captured.out
    assert "images_dropped: unknown" in captured.err
    joined_warnings = [
        line for line in captured.err.splitlines()
        if "joined" in line.lower() and "pdfminer" in line.lower()
    ]
    assert len(joined_warnings) == 1, captured.err
    assert "table layout" in joined_warnings[0].lower()

    out_md = Path(captured.out.splitlines()[0].strip())
    fm, body = parse_document(out_md.read_text(encoding="utf-8"), strict=True)
    assert fm["ingest_method"] == "pdfminer"
    assert fm["original_format"] == "pdf"
    assert fm["images_dropped"] == "unknown"
    assert fm["source_sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
    assert "Normal spaced words" in body


def test_f2_joined_pdf_keeps_markitdown_and_warns_when_pdfminer_not_better(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    vault = _seed_vault(tmp_path)
    pdf_path = tmp_path / "still-joined.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 still joined\n")

    # 10 runs -> at most a quarter is 2; 3 runs is NOT at most a quarter (3 * 4 = 12 > 10).
    markitdown_text = "# Converter Paper\n\n" + _joined_runs(10, length=28) + "\n"
    pdfminer_text = "Still noisy " + _joined_runs(3, length=28) + " " + _spaced_words_exact_non_ws(210) + "\n"
    assert sum(map(str.isalnum, pdfminer_text)) >= sum(map(str.isalnum, markitdown_text))
    _install_fake_markitdown(monkeypatch, markitdown_text)
    pdfminer_calls = _install_fake_pdfminer(monkeypatch, lambda _data: pdfminer_text)

    rc = cli.main(["ingest-file", str(pdf_path), "--vault", str(vault)])
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    assert len(pdfminer_calls) == 1
    assert "joined" in captured.err.lower()
    assert "table layout" not in captured.err.lower()
    assert "images_dropped: unknown" in captured.err

    out_md = Path(captured.out.splitlines()[0].strip())
    fm, body = parse_document(out_md.read_text(encoding="utf-8"), strict=True)
    assert fm["ingest_method"] == "markitdown"
    assert fm["images_dropped"] == "unknown"
    assert "Converter Paper" in body

    # Whitespace-only fallback must not replace non-empty converter text.
    vault2 = _seed_vault(tmp_path / "empty_fb")
    _install_fake_pdfminer(monkeypatch, lambda _data: "\x0c\n")
    res_empty = ingest.ingest_file(pdf_path, vault2)
    assert any("joined" in w.lower() for w in res_empty.warnings)
    fm2, body2 = parse_document(res_empty.path.read_text(encoding="utf-8"), strict=True)
    assert fm2["ingest_method"] == "markitdown"
    assert "Converter Paper" in body2


def test_f2_joined_pdf_keeps_markitdown_and_warns_when_pdfminer_raises_or_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    vault = _seed_vault(tmp_path)
    pdf_path = tmp_path / "broken-fallback.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 broken fallback\n")

    markitdown_text = "# Fallback Fail\n\n" + _joined_runs(15, length=27) + "\n"
    _install_fake_markitdown(monkeypatch, markitdown_text)

    def boom(_data: bytes) -> str:
        raise RuntimeError("pdfminer crashed")

    pdfminer_calls = _install_fake_pdfminer(monkeypatch, boom)
    rc = cli.main(["ingest-file", str(pdf_path), "--vault", str(vault)])
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    assert len(pdfminer_calls) == 1
    assert "joined" in captured.err.lower()
    assert "table layout" not in captured.err.lower()

    out_md = Path(captured.out.splitlines()[0].strip())
    fm, body = parse_document(out_md.read_text(encoding="utf-8"), strict=True)
    assert fm["ingest_method"] == "markitdown"
    assert "Fallback Fail" in body

    # Also handle ImportError when pdfminer is absent.
    vault2 = _seed_vault(tmp_path / "v2")
    monkeypatch.delitem(sys.modules, "pdfminer", raising=False)
    monkeypatch.delitem(sys.modules, "pdfminer.high_level", raising=False)
    real_import = builtins.__import__

    def block_pdfminer(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "pdfminer" or name.startswith("pdfminer."):
            raise ImportError("No module named 'pdfminer'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", block_pdfminer)
    res = ingest.ingest_file(pdf_path, vault2)
    assert any("joined" in w.lower() for w in res.warnings)
    fm2, _ = parse_document(res.path.read_text(encoding="utf-8"), strict=True)
    assert fm2["ingest_method"] == "markitdown"


def test_f2_clean_pdf_does_no_second_extraction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    vault = _seed_vault(tmp_path)
    pdf_path = tmp_path / "clean.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 clean\n")

    # 9 runs (< 10) plus 25-letter words must NOT trigger pdfminer.
    clean_text = "# Clean Paper\n\n" + _joined_runs(9, length=26) + " " + _joined_runs(20, length=25) + "\n"
    _install_fake_markitdown(monkeypatch, clean_text)
    pdfminer_calls = _install_fake_pdfminer(monkeypatch, lambda _data: pytest.fail("pdfminer must not run"))

    rc = cli.main(["ingest-file", str(pdf_path), "--vault", str(vault)])
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    assert pdfminer_calls == []
    assert "joined" not in captured.err.lower()
    out_md = Path(captured.out.splitlines()[0].strip())
    fm, _ = parse_document(out_md.read_text(encoding="utf-8"), strict=True)
    assert fm["ingest_method"] == "markitdown"


def test_f2_chinese_text_and_long_urls_do_not_trigger_pdfminer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault = _seed_vault(tmp_path)

    # Continuous Chinese text (hundreds of characters, zero 26+ Latin runs).
    zh_pdf = tmp_path / "chinese.pdf"
    zh_pdf.write_bytes(b"%PDF-1.4 zh\n")
    zh_text = "# 中文论文\n\n" + ("这是一段连续的中文技术文档内容没有空格但是不应该触发英文粘连词检测。" * 30) + "\n"
    _install_fake_markitdown(monkeypatch, zh_text)
    pdfminer_calls = _install_fake_pdfminer(monkeypatch, lambda _data: pytest.fail("pdfminer must not run"))

    res_zh = ingest.ingest_file(zh_pdf, vault)
    assert pdfminer_calls == []
    assert not any("joined" in w.lower() for w in res_zh.warnings)
    fm_zh, _ = parse_document(res_zh.path.read_text(encoding="utf-8"), strict=True)
    assert fm_zh["ingest_method"] == "markitdown"

    # Many long URLs (bare, Markdown links, angle-bracketed, www., Wikipedia-style parens).
    url_pdf = tmp_path / "urls.pdf"
    url_pdf.write_bytes(b"%PDF-1.4 urls\n")
    url_lines: list[str] = ["# References\n"]
    for i in range(6):
        url_lines.append(
            f"See https://example.com/supercalifragilisticexpialidocious/segment{i}abcdefghijklmnopqrstuvwxyz"
        )
        url_lines.append(
            "Ref [paper](https://en.wikipedia.org/wiki/Something_(abcdefghijklmnopqrstuvwxyzabcdef))"
        )
        url_lines.append(
            "Link <http://abcdefghijklmnopqrstuvwxyzabcdef.example.net/abcdefghijklmnopqrstuvwxyzabcdef>"
        )
        url_lines.append(
            "Site www.abcdefghijklmnopqrstuvwxyzabcdef.com/abcdefghijklmnopqrstuvwxyzabcdef"
        )
    _install_fake_markitdown(monkeypatch, "\n".join(url_lines) + "\n")

    res_url = ingest.ingest_file(url_pdf, vault)
    assert pdfminer_calls == []
    assert not any("joined" in w.lower() for w in res_url.warnings)
    fm_url, _ = parse_document(res_url.path.read_text(encoding="utf-8"), strict=True)
    assert fm_url["ingest_method"] == "markitdown"


def test_f2_non_pdf_formats_never_trigger_pdfminer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vault = _seed_vault(tmp_path)
    html_path = tmp_path / "long-tokens.html"
    html_path.write_text("<p>stub</p>", encoding="utf-8")

    _install_fake_markitdown(monkeypatch, "# HTML\n\n" + _joined_runs(25, length=30) + "\n")
    pdfminer_calls = _install_fake_pdfminer(monkeypatch, lambda _data: pytest.fail("pdfminer must not run for HTML"))

    res = ingest.ingest_file(html_path, vault)
    assert pdfminer_calls == []
    assert not any("joined" in w.lower() for w in res.warnings)
    fm, _ = parse_document(res.path.read_text(encoding="utf-8"), strict=True)
    assert fm["ingest_method"] == "markitdown"


def _spaced_words_exact_non_ws(non_ws_chars: int) -> str:
    """Build space-separated short words (<26 letters) with exact ``non_ws_chars`` non-whitespace chars."""
    chunk = "word"  # 4 chars
    full, rem = divmod(non_ws_chars, len(chunk))
    parts = [chunk] * full
    if rem:
        parts.append("x" * rem)
    return " ".join(parts)


def test_a2_pdf_fallback_rejected_when_nearly_all_text_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    vault = _seed_vault(tmp_path)
    pdf_path = tmp_path / "lossy.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 lossy fallback\n")

    # 12,600 non-whitespace chars from markitdown (420 joined 30-letter runs), only "Page 1" from pdfminer.
    markitdown_text = _joined_runs(420, length=30) + "\n"
    assert len("".join(markitdown_text.split())) == 12_600
    _install_fake_markitdown(monkeypatch, markitdown_text)
    pdfminer_calls = _install_fake_pdfminer(monkeypatch, lambda _data: "Page 1\n")

    rc = cli.main(["ingest-file", str(pdf_path), "--vault", str(vault)])
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    assert len(pdfminer_calls) == 1
    assert "may have joined words" in captured.err.lower()
    assert "table layout" not in captured.err.lower()
    out_md = Path(captured.out.splitlines()[0].strip())
    fm, body = parse_document(out_md.read_text(encoding="utf-8"), strict=True)
    assert fm["ingest_method"] == "markitdown"
    assert len("".join(body.split())) == 12_600


def test_a2_pdf_fallback_80_percent_alphanumeric_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    pdf_path = tmp_path / "boundary.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 boundary\n")

    # Exact 1,000 non-whitespace chars: 20 joined 30-letter runs (600) + 400 spaced short words.
    markitdown_text = _joined_runs(20, length=30) + " " + _spaced_words_exact_non_ws(400) + "\n"
    assert len("".join(markitdown_text.split())) == 1000
    _install_fake_markitdown(monkeypatch, markitdown_text)

    # Just below limit: 799 / 1000 non-whitespace chars (79.9%) -> rejected, keep markitdown + warn.
    vault_below = _seed_vault(tmp_path / "below")
    _install_fake_pdfminer(monkeypatch, lambda _data: _spaced_words_exact_non_ws(799) + "\n")
    rc_below = cli.main(["ingest-file", str(pdf_path), "--vault", str(vault_below)])
    cap_below = capsys.readouterr()
    assert rc_below == 0, cap_below.err
    assert "may have joined words" in cap_below.err.lower()
    assert "table layout" not in cap_below.err.lower()
    fm_below, body_below = parse_document(
        Path(cap_below.out.splitlines()[0].strip()).read_text(encoding="utf-8"), strict=True
    )
    assert fm_below["ingest_method"] == "markitdown"
    assert len("".join(body_below.split())) == 1000

    # At the limit: 800 / 1000 non-whitespace chars (exact 80.0%) -> accepted, switch to pdfminer.
    vault_at = _seed_vault(tmp_path / "at")
    _install_fake_pdfminer(monkeypatch, lambda _data: _spaced_words_exact_non_ws(800) + "\n")
    rc_at = cli.main(["ingest-file", str(pdf_path), "--vault", str(vault_at)])
    cap_at = capsys.readouterr()
    assert rc_at == 0, cap_at.err
    assert "pdfminer" in cap_at.err.lower()
    assert "table layout" in cap_at.err.lower()
    fm_at, body_at = parse_document(
        Path(cap_at.out.splitlines()[0].strip()).read_text(encoding="utf-8"), strict=True
    )
    assert fm_at["ingest_method"] == "pdfminer"
    assert len("".join(body_at.split())) == 800


def test_a2_whitespace_differences_alone_never_block_pdf_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pdf_path = tmp_path / "whitespace.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 whitespace\n")

    # Converter text bloated with 5,000 whitespace chars (1,000 non-whitespace chars).
    bloated_markitdown = (
        (" " * 2500)
        + ("\n\t\n".join(f"{'a' * 28}xy" for _ in range(20)))
        + ("\n" * 2500)
        + _spaced_words_exact_non_ws(400)
        + "\n"
    )
    assert len("".join(bloated_markitdown.split())) == 1000
    assert len(bloated_markitdown) > 6000
    _install_fake_markitdown(monkeypatch, bloated_markitdown)

    # Compact pdfminer output has exact 800 non-whitespace chars (~1,000 total chars, <20% of raw length).
    compact_pdfminer = _spaced_words_exact_non_ws(800) + "\n"
    vault_a = _seed_vault(tmp_path / "ws_a")
    _install_fake_pdfminer(monkeypatch, lambda _data: compact_pdfminer)
    res_a = ingest.ingest_file(pdf_path, vault_a)
    fm_a, _ = parse_document(res_a.path.read_text(encoding="utf-8"), strict=True)
    assert fm_a["ingest_method"] == "pdfminer"

    # Opposite direction: tightly joined converter text vs heavily spaced/paged pdfminer text.
    tight_markitdown = _joined_runs(20, length=30) + " " + _spaced_words_exact_non_ws(400) + "\n"
    _install_fake_markitdown(monkeypatch, tight_markitdown)
    spaced_pdfminer = ("\x0c\n   \t").join(_spaced_words_exact_non_ws(1000).split(" ")) + "\n"
    vault_b = _seed_vault(tmp_path / "ws_b")
    _install_fake_pdfminer(monkeypatch, lambda _data: spaced_pdfminer)
    res_b = ingest.ingest_file(pdf_path, vault_b)
    fm_b, _ = parse_document(res_b.path.read_text(encoding="utf-8"), strict=True)
    assert fm_b["ingest_method"] == "pdfminer"


@pytest.mark.parametrize("text,expected_calls", [
    ("https://[2001:db8::1]/abcdefghijklmnopqrstuvwxyz", 0),
    ("https://example.org/a\u00a0abcdefghijklmnopqrstuvwxyz", 1),
    ("https://[::1]:8000/a\u3000abcdefghijklmnopqrstuvwxyz", 1),
])
def test_pdf_url_authority_and_unicode_word_boundary(tmp_path, monkeypatch, text, expected_calls):
    pdf = tmp_path / "urls.pdf"
    pdf.write_bytes(b"%PDF synthetic")
    _install_fake_markitdown(monkeypatch, (text + "\n") * 10)
    calls = _install_fake_pdfminer(monkeypatch, lambda _: "")
    ingest.convert_file_to_markdown(str(pdf))
    assert len(calls) == expected_calls


@pytest.mark.parametrize("original,fallback,expected", [
    pytest.param(_joined_runs(10) + ("\n| 甲 | 2 |" * 40),
                 _spaced_words_exact_non_ws(260) + ("\n甲 2" * 40), "pdfminer", id="table-bars"),
    pytest.param(_joined_runs(10) + ("甲2" * 40), _spaced_words_exact_non_ws(260),
                 "markitdown", id="lost-unicode-letters-and-digits"),
    pytest.param(_joined_runs(10), "(cid:42)" * 100, "markitdown", id="unreadable-placeholders"),
    pytest.param(_joined_runs(10) + "(cid:42)" * 100, _spaced_words_exact_non_ws(260),
                 "pdfminer", id="ignore-original-placeholders"),
    pytest.param(_joined_runs(10), "a" * 261, "markitdown", id="more-joined-letters"),
    pytest.param(_joined_runs(10), "a" * 260, "pdfminer", id="equal-joined-letters"),
])
def test_pdf_fallback_text_retention_and_joined_coverage(tmp_path, monkeypatch, original, fallback, expected):
    pdf = tmp_path / "coverage.pdf"
    pdf.write_bytes(b"%PDF synthetic")
    _install_fake_markitdown(monkeypatch, original)
    calls = _install_fake_pdfminer(monkeypatch, lambda _: fallback)
    body, meta = ingest.convert_file_to_markdown(str(pdf))
    assert len(calls) == 1
    assert meta["ingest_method"] == expected
    assert body == (fallback if expected == "pdfminer" else original)
